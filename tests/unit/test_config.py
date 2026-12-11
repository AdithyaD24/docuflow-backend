from __future__ import annotations

import pytest
from pydantic import SecretStr

from app.core.config import Environment, Settings


def test_cors_origins_from_comma_separated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CORS_ALLOW_ORIGINS", "https://a.example, https://b.example")
    assert Settings().cors_allow_origins == ["https://a.example", "https://b.example"]


def test_ai_unavailable_without_key() -> None:
    s = Settings(ai_enabled=True, ai_provider="anthropic", anthropic_api_key=None)
    assert s.ai_available is False


def test_ai_available_with_key() -> None:
    s = Settings(ai_enabled=True, anthropic_api_key=SecretStr("sk-test"))
    assert s.ai_available is True


def test_ai_flag_off_wins() -> None:
    s = Settings(ai_enabled=False, anthropic_api_key=SecretStr("sk-test"))
    assert s.ai_available is False


@pytest.mark.parametrize(
    ("env", "prod"),
    [(Environment.LOCAL, False), (Environment.STAGING, True), (Environment.PRODUCTION, True)],
)
def test_is_production(env: Environment, prod: bool) -> None:
    assert Settings(environment=env, jwt_secret=SecretStr("k" * 48)).is_production is prod


def test_secrets_not_in_repr() -> None:
    assert "minioadmin" not in repr(Settings())
