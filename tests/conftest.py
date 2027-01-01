"""Shared fixtures: isolate cache DB, skip the Ollama model check, mock LLM calls."""
import os
import sys
import json
import pytest
from pathlib import Path

# Point the cache DB at a temp location BEFORE backend import, and skip the
# background model pull check.
os.environ.setdefault("LOCALCURA_SKIP_MODEL_CHECK", "1")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import backend.localcura as lc  # noqa: E402


@pytest.fixture()
def isolated_cache(tmp_path, monkeypatch):
    """Give each test a fresh in-memory cache AND a fresh SQLite file."""
    monkeypatch.setattr(lc, "_analysis_cache", {})
    db_file = tmp_path / "test_cache.db"
    monkeypatch.setattr(lc, "_CACHE_DB_PATH", db_file)
    # Force the connection singleton to rebuild against the new path
    if lc._cache_db_conn is not None:
        try:
            lc._cache_db_conn.close()
        except Exception:
            pass
    monkeypatch.setattr(lc, "_cache_db_conn", None)
    yield
    if lc._cache_db_conn is not None:
        try:
            lc._cache_db_conn.close()
        except Exception:
            pass
        lc._cache_db_conn = None


def make_ollama_payload(tags=None, description="a test image", **extra):
    """Build the JSON payload the LLM is expected to return."""
    body = {
        "tags": tags if tags is not None else ["test", "mock"],
        "description": description,
    }
    body.update(extra)
    return body


@pytest.fixture()
def mock_ollama(monkeypatch):
    """Replace the Ollama chat call with a canned JSON response.

    Returns a recorder dict so tests can inspect what was sent.
    """
    calls = []

    def fake_invoke(self, prompt, user_payload, model=None):
        calls.append({"prompt": prompt, "user_payload": user_payload, "model": model})
        return make_ollama_payload()

    monkeypatch.setattr(lc.OllamaClient, "_invoke_chat", fake_invoke)
    return calls


@pytest.fixture()
def mock_ollama_factory(monkeypatch):
    """Like mock_ollama but lets the test control the response per-call."""

    def install(responder):
        calls = []

        def fake_invoke(self, prompt, user_payload, model=None):
            calls.append({"prompt": prompt, "user_payload": user_payload, "model": model})
            return responder(prompt, user_payload, len(calls))

        monkeypatch.setattr(lc.OllamaClient, "_invoke_chat", fake_invoke)
        return calls

    return install


@pytest.fixture()
def png_bytes():
    """A small valid PNG as bytes."""
    from PIL import Image
    import io

    img = Image.new("RGB", (64, 64), (200, 100, 50))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
def client(isolated_cache, mock_ollama):
    """FastAPI TestClient with cache isolation and mocked Ollama."""
    from fastapi.testclient import TestClient

    return TestClient(lc.app)
