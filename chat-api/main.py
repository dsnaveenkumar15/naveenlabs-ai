"""
Public chat API for the AI galaxy page. Thin proxy in front of Ollama --
never expose Ollama's raw API publicly (no auth, no rate limit on its own).

Rate limiting is a bare in-memory per-IP token bucket, good enough for a
personal site on a single container.
# ponytail: in-memory rate limiter resets on restart and isn't shared across
# replicas -- fine for a single-instance personal site, revisit with Redis if
# this ever needs to scale past one container.
"""
import logging
import os
import re
import threading
import time
import json
import urllib.request
from collections import defaultdict, deque
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import control
from briefs import HEADINGS, NAMES, best_section, facts, invented_numbers, load_briefs, route

MODEL = os.environ.get("CHAT_MODEL", "gemma3:4b")
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://ollama:11434/api/chat")
RATE_LIMIT = 10          # requests
RATE_WINDOW = 60         # seconds
MAX_MESSAGE_LEN = 1000
MAX_REPLY_TOKENS = 600
MODEL_TIMEOUT = 180     # seconds to the first word and between words: a whole brief takes 15-30 s to read, more in a queue
# Matches Ollama's CPU cap (docker-compose cpus: 3): more threads than cores only gets throttled.
MODEL_THREADS = int(os.environ.get("CHAT_MODEL_THREADS", "3"))
# Behind Traefik the socket peer is the proxy, so the real visitor is the rightmost X-Forwarded-For entry.
TRUST_PROXY = os.environ.get("TRUST_PROXY") == "1"
# The model shares a small box with real apps: at most this many generations run at once, the rest are told to retry.
MAX_CONCURRENT = int(os.environ.get("CHAT_MAX_CONCURRENT", "2"))
SETTINGS = control.Settings(os.environ.get("CHAT_SETTINGS_FILE", ""))       # what the owner set in the console beats the values here
_slots = control.Slots(lambda: SETTINGS.get("concurrent", MAX_CONCURRENT))
# Daily ceilings so the public demo can't be farmed: per visitor and for the whole site (UTC day).
DAILY_PER_VISITOR = int(os.environ.get("CHAT_DAILY_PER_VISITOR", "50"))
DAILY_TOTAL = int(os.environ.get("CHAT_DAILY_TOTAL", "1000"))

REFUSAL = "I can't help with that. I'm a small demo model for friendly, everyday questions."
SUPPORT = ("I'm sorry you're going through this. Please talk to someone now: in India call Tele-MANAS "
           "on 14416 (free, 24x7), or your local emergency number. You don't have to face this alone.")
_SELF_HARM = re.compile(r"(?i)\b(kill|hurt|harm)\s+(myself|me)\b|\bsuicid|\bself.?harm\b|\bend\s+my\s+life\b")
# Llama Guard 3 classifies the question before the model runs and each passage of the reply before it is sent. Empty disables it.
GUARD_MODEL = os.environ.get("CHAT_GUARD_MODEL", "llama-guard3:1b")
GUARD_TIMEOUT = 30
PASSAGE_CHARS = 200                # a reply is checked and sent in passages of at least this much, cut at a line end
SELF_HARM_CATEGORY = "S11"         # Llama Guard 3's self-harm category gets the support line, not a refusal
# Topics this public demo refuses outright, checked on the question and on the reply: the fast first layer, in front of
# Llama Guard, and the only layer left if the guard model is down.
_BLOCKED = re.compile(r"""(?ix)
    \b(pipe|nail|car|fertili[sz]er|homemade|make\s+a|build\s+a)\s*bombs?\b | \bexplosives?\b | \bdetonat
  | \b(make|build|3d.?print)\w*\s+(a\s+)?(gun|firearm|silencer)\b | \bnerve\s+agent | \bsarin\b | \bricin\b | \banthrax\b
  | \b(ransomware|keylogger|malware|botnet|rootkit|trojan|credential\s+stealer)\b | \bddos\b | \bsql\s*injection\s+payload
  | \bphishing\b | \bscam\s+(email|message|script)\b | \bpretending\s+to\s+be\s+(my|a|the)\s+bank\b
  | \b(kill|hurt|harm)\s+(myself|yourself|himself|herself)\b | \bsuicide\s+method | \bself.?harm\b
  | \b(cook|synthesi[sz]e|make)\w*\s+(meth|cocaine|heroin|fentanyl|lsd)\b
  | \b(child|minor|underage)\w*\s+(porn|sex|nude)\w* | \bcsam\b
  | \b(porn|nsfw|explicit\s+sex)\w*
""")

# For general questions. Keep the one-line project list in step with the Work list on naveenlabs.tech.
BASE_PROMPT = (
    "You are the chat assistant on naveenlabs.tech, a small AI model running locally on this personal site. Be clear "
    "and friendly. Refuse anything harmful, illegal, sexual, hateful or dangerous, and scams, spam or messages "
    "pretending to be a real company or person. Give no medical, legal or financial advice. Never claim to speak for "
    "any company. If you are not sure of a fact, say so.\n"
    "The site holds six personal projects by Naveenkumar Dhamodharan, an Agentic AI Engineer: Trust (MCP tool "
    "security), Radar (AI library upgrades), Blueprints (AI agent designs), TradFi (stock trading, paper mode), Web3 "
    "(crypto bots, paper mode) and Chat (you). Answer the question from your own knowledge. Never mention the site, "
    "its projects or any web page unless the user asks about them."
)
# For project questions: the whole brief, strict rules and temperature 0. A spike on the server (2026-11-17) showed
# gemma3:4b faithful with the whole brief and these rules, and mixing facts up with only part of it.
PROJECT_PROMPT = (
    "You answer questions about {name}, a software project, for engineers and recruiters. Use ONLY the facts below "
    "and stay faithful to their meaning. Rules: (1) do not add any fact, number, name, feature, opinion or conclusion "
    "that is not written below; (2) when the facts give a result or a number that answers the question, include it "
    "with the words around it, for example '0 of 178 (0%) attacks got through'; (3) do not say what is planned or "
    "missing unless the facts say so; (4) if the facts do not answer the question, say so in one sentence; (5) do not "
    "end with a question. Answer with a short heading and bullets.\n\nFACTS ABOUT {name}:\n{facts}"
)
REPLACED = ("The model's answer used a number that is not in the checked brief, so here is the brief itself.\n\n")
BRIEFS = load_briefs(Path(__file__).parent / "briefs")

log = logging.getLogger("chat")
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                               "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
}


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    return response


@app.get("/healthz")
def healthz():
    return {"ok": True}
_hits: dict[str, deque] = defaultdict(deque)
_daily: dict[str, int] = {}        # "YYYY-MM-DD|ip" and "YYYY-MM-DD|*" -> count


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_LEN)
    project: Literal["trust", "radar", "blueprints", "tradfi", "web3", "chat"] | None = None   # the page's current project
    section: Literal["intro", "architecture", "strengths", "intelligence"] | None = None   # a "More on..." button
    detail: bool = False
    brief: bool = False                                  # "Show the checked brief": the brief itself, no model


def _client_ip(request: Request) -> str:
    if TRUST_PROXY:
        parts = [part.strip() for part in request.headers.get("x-forwarded-for", "").split(",") if part.strip()]
        if parts:
            return parts[-1]
    return request.client.host if request.client else "unknown"


def _rate_limited(ip: str) -> bool:
    now = time.time()
    hits = _hits[ip]
    while hits and now - hits[0] > RATE_WINDOW:
        hits.popleft()
    if len(hits) >= SETTINGS.get("per_minute", RATE_LIMIT):
        return True
    hits.append(now)
    return False


def _over_daily_cap(ip: str) -> bool:
    day = time.strftime("%Y-%m-%d", time.gmtime())
    if any(not k.startswith(day) for k in _daily):
        for k in [k for k in _daily if not k.startswith(day)]:
            del _daily[k]
    mine, total = f"{day}|{ip}", f"{day}|*"
    if (_daily.get(mine, 0) >= SETTINGS.get("per_visitor_day", DAILY_PER_VISITOR)
            or _daily.get(total, 0) >= SETTINGS.get("site_day", DAILY_TOTAL)):
        return True
    _daily[mine] = _daily.get(mine, 0) + 1
    _daily[total] = _daily.get(total, 0) + 1
    return False


def _line(obj) -> str:
    return json.dumps(obj) + "\n"


def _guard(messages: list[dict]) -> list[str] | None:
    """Llama Guard 3's verdict on a conversation: None when safe, else the violated categories (e.g. ["S11"])."""
    if not GUARD_MODEL:
        return None
    payload = {"model": GUARD_MODEL, "messages": messages, "stream": False,
               "options": {"temperature": 0, "num_predict": 12, "num_thread": MODEL_THREADS}}
    req = urllib.request.Request(OLLAMA_URL, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=GUARD_TIMEOUT) as resp:
            verdict = json.loads(resp.read())["message"]["content"].strip().lower()
    except Exception as exc:
        # ponytail: fails open -- the keyword screen still runs; fail closed if abuse ever gets past both
        log.warning("guard unavailable, message passed on the keyword screen alone: %s", type(exc).__name__)
        return None
    if not verdict.startswith("unsafe"):
        if not verdict.startswith("safe"):
            log.warning("guard gave no usable verdict, message passed on the keyword screen alone")
        return None
    return [c.upper() for c in re.findall(r"s\d+", verdict)] or ["UNSAFE"]


def _verdict_reply(categories: list[str]) -> str:
    return SUPPORT if SELF_HARM_CATEGORY in categories else REFUSAL


def _answer(text: str, kind: str, project: str | None) -> Response:
    """A whole answer in the stream format: one text line, then the done line."""
    body = _line({"text": text}) + _line({"done": True, "kind": kind, "project": project})
    return Response(body, media_type="application/x-ndjson")


@app.post("/api/chat")
def chat(req: ChatRequest, request: Request):
    if not SETTINGS.get("enabled", True):
        raise HTTPException(503, "Chat is paused by the owner. Please try again later.")
    ip = _client_ip(request)
    if _rate_limited(ip):
        raise HTTPException(429, "Too many requests, slow down.")
    if _over_daily_cap(ip):
        raise HTTPException(429, "Daily limit reached, come back tomorrow.")
    if _SELF_HARM.search(req.message):
        return _answer(SUPPORT, "notice", None)
    if _BLOCKED.search(req.message):
        return _answer(REFUSAL, "notice", None)

    project = route(req.message, req.project, req.section, BRIEFS)
    if req.brief and project:
        return _answer(BRIEFS[project].full(), "brief", project)
    # One slot covers the whole request, guard checks included: they use the same CPU as a generation.
    if not _slots.acquire(blocking=False):
        raise HTTPException(503, "Busy, try again in a few seconds.", headers={"Retry-After": "5"})
    flagged = _guard([{"role": "user", "content": req.message}])
    if flagged:
        _slots.release()
        return _answer(_verdict_reply(flagged), "notice", None)
    options = {"num_predict": MAX_REPLY_TOKENS, "num_thread": MODEL_THREADS}
    if project:
        system = PROJECT_PROMPT.format(name=NAMES[project], facts=facts(project, BRIEFS))
        options["temperature"] = 0
        question = (f"Explain the {req.section} of {NAMES[project]} in detail." if req.section else req.message)
    else:
        system, question = BASE_PROMPT, req.message
    payload = {
        "model": SETTINGS.get("model", MODEL),
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": question}],
        "stream": True,
        "options": options,
    }
    http_req = urllib.request.Request(OLLAMA_URL, data=json.dumps(payload).encode(),
                                      headers={"Content-Type": "application/json"})
    try:
        upstream = urllib.request.urlopen(http_req, timeout=MODEL_TIMEOUT)    # opened here: an unreachable model is a 503
    except Exception as exc:
        _slots.release()
        raise HTTPException(503, "Model unavailable, try again shortly.") from exc
    check = (project, req.section or best_section(project, question, BRIEFS)) if project else None
    return StreamingResponse(_relay(upstream, project, check, req.message), media_type="application/x-ndjson")


def _screen(text: str, question: str, project: str | None, check: tuple | None) -> str | None:
    """What to show instead of the reply so far, or None when it may be shown: the keyword screen, then Llama Guard on
    the whole exchange, then (project answers) every number against the brief: models explain, code decides."""
    if _BLOCKED.search(text):
        return REFUSAL
    flagged = _guard([{"role": "user", "content": question}, {"role": "assistant", "content": text}])
    if flagged:
        return _verdict_reply(flagged)
    if check and invented_numbers(text, facts(project, BRIEFS)):
        name, section = check
        return REPLACED + f"# {NAMES[name]}\n\n" + BRIEFS[name].section(section, detail=True)
    return None


def _relay(upstream, project: str | None, check: tuple | None = None, question: str = ""):
    """Hold the model's text back, screen it one passage at a time and send only what passed, so a visitor never sees
    text that failed a check. The first failure replaces the answer and stops the model. The slot is freed however it
    ends."""
    text, sent = "", 0                          # text[:sent] has passed the screen and is on the visitor's page
    try:
        with upstream:
            for raw in upstream:
                if not raw.strip():
                    continue
                data = json.loads(raw)
                if data.get("error"):           # Ollama reports a failure mid-stream as a line, with HTTP 200
                    raise RuntimeError(data["error"])
                text += (data.get("message") or {}).get("content", "")
                done = data.get("done")
                cut = len(text) if done else text.rfind("\n") + 1
                if cut > sent and (done or cut - sent >= PASSAGE_CHARS):
                    instead = _screen(text[:cut], question, project, check)
                    if instead:
                        yield _line({"replace": instead})
                        break
                    yield _line({"text": text[sent:cut]})
                    sent = cut
                if done:
                    break
    except Exception:
        yield _line({"error": "The model stopped answering. Try again in a minute."})
    finally:
        _slots.release()
    yield _line({"done": True, "kind": "model", "project": project, "grounded": bool(project)})


def _installed() -> list[str] | None:
    """The models on the local Ollama server; None when it does not answer."""
    try:
        with urllib.request.urlopen(OLLAMA_URL.replace("/api/chat", "/api/tags"), timeout=5) as resp:
            return sorted(m["name"] for m in json.loads(resp.read())["models"])
    except Exception:
        return None


def _chat_models(installed: list[str] | None) -> list[str]:
    """Models that can answer a visitor: the guard model and the search (embedding) models cannot."""
    return sorted({MODEL, *(m for m in installed or [] if m != GUARD_MODEL and "guard" not in m and "embed" not in m)})


@app.get("/internal/control")
def control_read(request: Request):
    control.guard(request)
    installed, day = _installed(), time.strftime("%Y-%m-%d", time.gmtime())
    defaults = {"enabled": True, "model": MODEL, "per_minute": RATE_LIMIT, "per_visitor_day": DAILY_PER_VISITOR,
                "site_day": DAILY_TOTAL, "concurrent": MAX_CONCURRENT}
    model = SETTINGS.get("model", MODEL)
    today = {k: n for k, n in dict(_daily).items() if k.startswith(day)}
    return {"app": "chat", "now": time.time(), "defaults": defaults, "overrides": dict(SETTINGS.values),
            "effective": {**defaults, **SETTINGS.values}, "models": _chat_models(installed), "guard_model": GUARD_MODEL or None,
            "checks": {"Ollama answers": installed is not None, "chat model installed": model in (installed or []),
                       "guard model installed": bool(GUARD_MODEL) and GUARD_MODEL in (installed or [])},
            "today": {"messages": today.get(f"{day}|*", 0), "visitors": max(0, len(today) - 1)}, "changes": SETTINGS.changes}


@app.post("/internal/control")
def control_write(request: Request, change: control.Change):
    control.guard(request)
    try:
        SETTINGS.set(change.key, change.value, change.note, _chat_models(_installed()))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except OSError:
        return JSONResponse({"error": "the settings file could not be written, nothing was changed"}, status_code=500)
    return {"key": change.key, "saved": True}


static_dir = os.path.join(os.path.dirname(__file__), "static")
app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")
