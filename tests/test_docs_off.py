"""/docs, /redoc and /openapi.json list every endpoint: served only with DOCS_ENABLED=true (local/dev)."""
import importlib

from fastapi.testclient import TestClient


def _app(monkeypatch, enabled):
    if enabled is None:
        monkeypatch.delenv("DOCS_ENABLED", raising=False)
    else:
        monkeypatch.setenv("DOCS_ENABLED", enabled)
    import app.main as main
    return importlib.reload(main).create_app()


def test_docs_are_off_by_default(monkeypatch):
    client = TestClient(_app(monkeypatch, None))
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404, path


def test_docs_on_when_enabled(monkeypatch):
    client = TestClient(_app(monkeypatch, "true"))
    assert client.get("/openapi.json").status_code == 200
    _app(monkeypatch, None)  # leave the module as the other tests expect
