"""The owner's settings for Chat, changed from the private console over the internal network. A proxied request or a wrong
token gets a 404, as if the address did not exist. A saved value beats the default until it is cleared; the file lives on
a small volume so it survives a new deploy."""
import hmac
import json
import os
import threading
import time
from pathlib import Path

from fastapi import HTTPException, Request
from pydantic import BaseModel

RULES = {"enabled": bool, "model": str, "per_minute": (1, 60), "per_visitor_day": (0, 500), "site_day": (0, 10_000), "concurrent": (1, 4)}
PROXY_HEADERS = ("x-forwarded-for", "x-forwarded-host", "x-real-ip")
KEEP_CHANGES = 50


class Change(BaseModel):
    key: str
    value: bool | int | float | str | None = None
    note: str = ""


class Settings:
    def __init__(self, path: str = ""):
        self.path, self.lock = Path(path) if path else None, threading.Lock()
        self.values, self.changes = {}, []
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8")) if self.path else {}
            self.values = {k: v for k, v in saved.get("values", {}).items() if k in RULES}
            self.changes = saved.get("changes", [])[:KEEP_CHANGES]
        except (OSError, ValueError, AttributeError):
            pass                                          # no file yet, or an unreadable one: the defaults apply

    def get(self, field: str, default):
        return self.values.get(field, default)

    def set(self, key: str, value, note: str, models: list[str]) -> None:
        field = key.removeprefix("chat.")
        if not key.startswith("chat.") or field not in RULES:
            raise ValueError(f"unknown setting {key!r}")
        if value is not None:
            value = check(key, RULES[field], value, models)
        with self.lock:
            values, old = dict(self.values), self.values.get(field)
            values.pop(field, None) if value is None else values.update({field: value})
            changes = [{"key": key, "old": old, "new": value, "note": (note or "")[:300], "at": time.time()}, *self.changes][:KEEP_CHANGES]
            if self.path:                                 # written whole, then swapped in: a crash never leaves half a file
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps({"values": values, "changes": changes}), encoding="utf-8")
                os.replace(tmp, self.path)
            self.values, self.changes = values, changes


def check(key: str, rule, value, models: list[str]):
    if rule is bool:
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be on or off")
        return value
    if rule is str:
        if value not in models:
            raise ValueError(f"{key} must be a model that is installed on the server")
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value != int(value):
        raise ValueError(f"{key} must be a whole number")
    lo, hi = rule
    if not lo <= value <= hi:
        raise ValueError(f"{key} must be between {lo} and {hi}")
    return int(value)


def guard(request: Request) -> None:
    token = os.environ.get("CONTROL_TOKEN", "")
    given = request.headers.get("x-control-token", "")
    if not token or any(h in request.headers for h in PROXY_HEADERS) or not hmac.compare_digest(token.encode(), given.encode()):
        raise HTTPException(404)


class Slots:
    """At most `limit()` generations at once; the limit is read on every request, so a change needs no restart."""

    def __init__(self, limit):
        self.limit, self.used, self.lock = limit, 0, threading.Lock()

    def acquire(self, blocking: bool = False) -> bool:
        with self.lock:
            if self.used >= self.limit():
                return False
            self.used += 1
            return True

    def release(self) -> None:
        with self.lock:
            self.used = max(0, self.used - 1)
