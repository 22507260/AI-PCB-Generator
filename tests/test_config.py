"""Tests for configuration helpers."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.config import default_file_path, get_settings


@pytest.fixture(autouse=True)
def _fresh_settings():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_unset_dir_keeps_previous_behaviour(monkeypatch):
    monkeypatch.delenv("DEFAULT_FILE_DIR", raising=False)
    assert default_file_path() == ""
    assert default_file_path("board.apcb") == "board.apcb"


def test_existing_dir_is_used(monkeypatch, tmp_path):
    monkeypatch.setenv("DEFAULT_FILE_DIR", str(tmp_path))
    assert default_file_path() == str(tmp_path)
    assert default_file_path("board.apcb") == str(tmp_path / "board.apcb")


def test_missing_dir_falls_back(monkeypatch, tmp_path):
    monkeypatch.setenv("DEFAULT_FILE_DIR", str(tmp_path / "does-not-exist"))
    assert default_file_path() == ""
    assert default_file_path("bom.csv") == "bom.csv"
