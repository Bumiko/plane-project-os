import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

os.environ.update(PLANE_API_KEY="test-key", PLANE_WORKSPACE_SLUG="ws", PLANE_BASE_URL="http://plane.test")


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("PLANE_MCP_STATE_DIR", str(tmp_path / "state"))
    from plane_project_os import http, search, upsert

    search._cache.clear()  # кэш справочников живёт на уровне модуля

    monkeypatch.setattr(http.RATE, "per_minute", 100000)
    monkeypatch.setattr(upsert, "_sleep", lambda s: None)
    monkeypatch.setattr(http.time, "sleep", lambda s: None)


@pytest.fixture
def plane(monkeypatch):
    from fakeplane import FakePlane

    fp = FakePlane()
    fp.install(monkeypatch)
    return fp


@pytest.fixture
def http_client():
    from plane_project_os.http import PlaneHTTP

    return PlaneHTTP.from_context()


@pytest.fixture
def mcp():
    from plane_mcp.server import get_stdio_mcp

    from plane_project_os.layer import apply

    return apply(get_stdio_mcp())
