"""The private control interface: who may use it, what it accepts, and that each setting changes what a visitor gets."""
import control
import main
import pytest
from fastapi.testclient import TestClient

TOKEN = "c" * 40
H = {"X-Control-Token": TOKEN}


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("CONTROL_TOKEN", TOKEN)
    monkeypatch.setattr(main, "SETTINGS", control.Settings(str(tmp_path / "s.json")))
    monkeypatch.setattr(main, "_installed", lambda: ["gemma3:12b", "gemma3:4b", "llama-guard3:1b", "nomic-embed-text:latest"])
    main._hits.clear()
    main._daily.clear()
    return TestClient(main.app)


def put(client, key, value, note=""):
    return client.post("/internal/control", headers=H, json={"key": key, "value": value, "note": note})


def brief(client):
    return client.post("/api/chat", json={"message": "show it", "project": "trust", "brief": True}).status_code


@pytest.mark.parametrize("headers", [{}, {"X-Control-Token": "wrong"}, {**H, "X-Forwarded-For": "1.2.3.4"}, {**H, "X-Real-IP": "1.2.3.4"}])
def test_a_wrong_token_or_a_proxied_request_is_a_404(client, headers):
    assert client.get("/internal/control", headers=headers).status_code == 404
    assert client.post("/internal/control", headers=headers, json={"key": "chat.enabled", "value": False}).status_code == 404
    assert brief(client) == 200


def test_without_a_token_there_is_no_interface(client, monkeypatch):
    monkeypatch.delenv("CONTROL_TOKEN")
    assert client.get("/internal/control", headers={"X-Control-Token": ""}).status_code == 404


def test_the_report_shows_settings_checks_models_and_use(client):
    assert brief(client) == 200
    r = client.get("/internal/control", headers=H).json()
    assert r["effective"] == r["defaults"] and r["overrides"] == {} and r["effective"]["model"] == "gemma3:4b"
    assert r["models"] == ["gemma3:12b", "gemma3:4b"] and all(r["checks"].values())
    assert r["today"] == {"messages": 1, "visitors": 1}


def test_the_switch_pauses_chat_and_clearing_it_brings_chat_back(client):
    assert put(client, "chat.enabled", False).status_code == 200
    assert brief(client) == 503
    put(client, "chat.enabled", None)
    assert brief(client) == 200


@pytest.mark.parametrize("key", ["chat.per_minute", "chat.per_visitor_day", "chat.site_day"])
def test_each_limit_takes_effect_on_the_next_message(client, key):
    put(client, key, 1)
    assert [brief(client), brief(client)] == [200, 429]


def test_the_number_of_answers_at_once_follows_the_setting(client):
    slots = control.Slots(lambda: main.SETTINGS.get("concurrent", 1))
    assert slots.acquire() and not slots.acquire()
    put(client, "chat.concurrent", 2)
    assert slots.acquire() and not slots.acquire()
    slots.release()
    assert slots.acquire()


def test_the_chosen_model_is_the_one_asked(client, monkeypatch):
    asked = []

    def refuse(req, timeout):
        asked.append(main.json.loads(req.data)["model"])
        raise OSError("down")
    monkeypatch.setattr(main.urllib.request, "urlopen", refuse)
    monkeypatch.setattr(main, "_guard", lambda messages: None)
    put(client, "chat.model", "gemma3:12b")
    assert client.post("/api/chat", json={"message": "hello there"}).status_code == 503
    assert asked == ["gemma3:12b"]


@pytest.mark.parametrize("key, value", [("chat.model", "llama-guard3:1b"), ("chat.model", "gpt"), ("chat.model", 1), ("chat.per_minute", 0),
                                        ("chat.per_minute", 1.5), ("chat.per_minute", True), ("chat.site_day", "many"), ("chat.enabled", 1),
                                        ("chat.nope", 1), ("trust.enabled", True), ("enabled", True)])
def test_bad_values_and_unknown_keys_change_nothing(client, key, value):
    assert put(client, key, value).status_code == 400
    assert main.SETTINGS.values == {} and main.SETTINGS.changes == []


def test_settings_and_history_survive_a_restart(client):
    put(client, "chat.site_day", 2000, "demo day")
    again = control.Settings(str(main.SETTINGS.path))
    assert again.values == {"site_day": 2000} and again.changes[0]["note"] == "demo day"


def test_an_unreadable_file_means_defaults(tmp_path):
    (tmp_path / "s.json").write_text("{broken")
    assert control.Settings(str(tmp_path / "s.json")).values == {}
