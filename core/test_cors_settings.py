import runpy
from pathlib import Path
from typing import Any

import pytest
from django.test import Client

SETTINGS_PATH = Path(__file__).resolve().parent / "settings.py"
DEFAULT_ORIGINS = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:3000",
]


def _evaluate_settings() -> dict[str, Any]:
    return runpy.run_path(str(SETTINGS_PATH))


def _preflight(client: Client, origin: str) -> str | None:
    response = client.options(
        "/api/",
        HTTP_ORIGIN=origin,
        HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET",
    )
    return response.headers.get("Access-Control-Allow-Origin")


def test_cors_origins_default_to_local_frontend_origins_when_env_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CORS_ALLOWED_ORIGINS", raising=False)

    assert _evaluate_settings()["CORS_ALLOWED_ORIGINS"] == DEFAULT_ORIGINS


def test_cors_origins_default_when_env_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "")

    assert _evaluate_settings()["CORS_ALLOWED_ORIGINS"] == DEFAULT_ORIGINS


@pytest.mark.parametrize("origin", DEFAULT_ORIGINS)
def test_default_origins_are_echoed_on_preflight(
    monkeypatch: pytest.MonkeyPatch, settings: Any, origin: str
) -> None:
    monkeypatch.delenv("CORS_ALLOWED_ORIGINS", raising=False)
    settings.CORS_ALLOWED_ORIGINS = _evaluate_settings()["CORS_ALLOWED_ORIGINS"]

    assert _preflight(Client(), origin) == origin


def test_unlisted_origin_is_not_allowed_on_preflight(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    monkeypatch.delenv("CORS_ALLOWED_ORIGINS", raising=False)
    settings.CORS_ALLOWED_ORIGINS = _evaluate_settings()["CORS_ALLOWED_ORIGINS"]

    assert _preflight(Client(), "http://evil.example") is None


def test_cors_origins_come_from_env_when_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "http://a.example,https://b.example:8443")

    assert _evaluate_settings()["CORS_ALLOWED_ORIGINS"] == [
        "http://a.example",
        "https://b.example:8443",
    ]
