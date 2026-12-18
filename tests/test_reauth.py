"""Tests for re-minting a token after a 401 the exp check did not predict."""

from __future__ import annotations

import base64
import json
import time

import httpx
import pytest

from plaud_cli import api as plaud_api
from plaud_cli import cli
from plaud_cli import config as cfg


def _jwt(claims: dict) -> str:
    def b64(o: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(o).encode()).decode().rstrip("=")
    return f"{b64({'alg': 'HS256', 'typ': 'JWT'})}.{b64(claims)}.sig"


OLD = _jwt({"exp": int(time.time()) + 80000, "n": "old"})
NEW = _jwt({"exp": int(time.time()) + 80000, "n": "new"})
_FILES_OK = {"status": 200, "data": [{"file_id": "abc", "file_name": "note"}]}


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)


def _client(handler, reauth=None) -> plaud_api.PlaudClient:
    client = plaud_api.PlaudClient(token=OLD, reauth=reauth)
    client._http = httpx.Client(
        transport=httpx.MockTransport(handler),
        headers={"Authorization": f"Bearer {OLD}"},
    )
    return client


def _only_new_token(seen: list[str]):
    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization", "")
        seen.append(auth)
        if auth == f"Bearer {NEW}":
            return httpx.Response(200, json=_FILES_OK)
        return httpx.Response(401, json={"status": 401})
    return handler


def test_401_reauths_once_and_retries_with_new_token():
    seen: list[str] = []
    calls = {"n": 0}

    def reauth() -> str:
        calls["n"] += 1
        return NEW

    files = _client(_only_new_token(seen), reauth).list_files()
    assert files[0]["file_id"] == "abc"
    assert calls["n"] == 1
    assert seen == [f"Bearer {OLD}", f"Bearer {NEW}"]


def test_401_without_reauth_raises_auth_error():
    with pytest.raises(plaud_api.PlaudApiError) as exc:
        _client(_only_new_token([])).list_files()
    assert exc.value.category == "auth"


def test_reauth_is_attempted_only_once_per_client():
    calls = {"n": 0}

    def reauth() -> str:
        calls["n"] += 1
        return NEW

    def always_401(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"status": 401})

    client = _client(always_401, reauth)
    for _ in range(2):
        with pytest.raises(plaud_api.PlaudApiError):
            client.list_files()
    assert calls["n"] == 1


def test_failed_reauth_reports_the_original_401():
    def reauth() -> str:
        raise plaud_api.PlaudApiError("auth", "login refused")

    with pytest.raises(plaud_api.PlaudApiError) as exc:
        _client(_only_new_token([]), reauth).list_files()
    assert exc.value.status == 401


def test_make_client_wires_reauth_only_with_credentials(tmp_path, monkeypatch):
    cfg.set_config_path(tmp_path / "config.yaml")
    monkeypatch.delenv("PLAUD_EMAIL", raising=False)
    monkeypatch.delenv("PLAUD_PASSWORD", raising=False)
    assert cli._make_client(OLD)._reauth is None

    monkeypatch.setenv("PLAUD_EMAIL", "me@example.com")
    monkeypatch.setenv("PLAUD_PASSWORD", "pw")
    monkeypatch.setattr(plaud_api, "authenticate", lambda e, p: NEW)
    client = cli._make_client(OLD)
    assert client._reauth is not None
    assert client._reauth() == NEW
    assert cfg.get_token() == NEW
