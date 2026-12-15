"""Tests for AIClient configuration."""

from __future__ import annotations

import pytest

from src.ai.client import AIClient
from src.config import get_settings


@pytest.fixture(autouse=True)
def _fresh_settings(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_timeout_defaults_to_600_seconds(monkeypatch):
    monkeypatch.delenv("OPENAI_TIMEOUT", raising=False)
    assert AIClient()._client.timeout == 600.0


def test_timeout_is_read_from_environment(monkeypatch):
    monkeypatch.setenv("OPENAI_TIMEOUT", "1800")
    assert AIClient()._client.timeout == 1800.0


def test_timeout_must_be_positive(monkeypatch):
    monkeypatch.setenv("OPENAI_TIMEOUT", "0")
    with pytest.raises(Exception):
        get_settings()


def test_max_retries_defaults_to_2(monkeypatch):
    monkeypatch.delenv("OPENAI_MAX_RETRIES", raising=False)
    assert AIClient()._client.max_retries == 2


def test_max_retries_is_read_from_environment(monkeypatch):
    monkeypatch.setenv("OPENAI_MAX_RETRIES", "0")
    assert AIClient()._client.max_retries == 0


def test_max_retries_must_not_be_negative(monkeypatch):
    monkeypatch.setenv("OPENAI_MAX_RETRIES", "-1")
    with pytest.raises(Exception):
        get_settings()
