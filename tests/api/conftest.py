"""Shared pytest fixtures for API-layer tests.

Anything that needs a tmp SQLite path, an in-process FastAPI app, an httpx
client, or a stubbed LLM lives here.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# Make `import api.X` work regardless of cwd.
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch, tmp_path):
    """Each test runs against a tmp SQLite path and a fixed timezone.

    Autouse so individual tests don't have to remember to override.
    """
    monkeypatch.setenv("PRELUDE_DB_PATH", str(tmp_path / "jobs.db"))
    monkeypatch.setenv("PRELUDE_TIMEZONE", "UTC")
    yield


@pytest.fixture
def db_path(tmp_path) -> Path:
    return tmp_path / "jobs.db"
