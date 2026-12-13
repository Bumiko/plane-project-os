import importlib.util
from pathlib import Path
from uuid import uuid4

from plane_project_os import pages
from plane_project_os.http import PlaneHTTP


def test_guide_uses_the_configured_workspace_and_library(monkeypatch):
    pid, iid = str(uuid4()), str(uuid4())
    http = PlaneHTTP("https://plane.example.org", "another-team", {"X-Api-Key": "example"})
    monkeypatch.delenv("PROJECT_OS_LIBRARY_PROJECT_ID", raising=False)
    assert pages.guide(http, "skill")["status"] == "not_configured"
    monkeypatch.setenv("PROJECT_OS_LIBRARY_PROJECT_ID", pid)

    def exchange(payload):
        assert payload["workspace"] == "another-team"
        assert payload["args"]["project_id"] == pid
        if payload["args"]["action"] == "inventory":
            return {
                "status": "ok", "project_id": pid, "next_page_results": False,
                "results": [{"external_source": "project-os-pages", "external_id": "skill", "id": iid}],
            }
        assert payload["args"]["page_id"] == iid
        return {
            "status": "ok", "project_id": pid, "id": iid, "description_html": "<p>Example rules</p>",
            "name": "Skill", "updated_at": "2027-01-01", "version": "a" * 64,
        }

    monkeypatch.setattr(pages, "exchange", exchange)
    guide = pages.guide(http, "skill")
    assert guide["text"] == "Example rules"
    assert f"/another-team/projects/{pid}/pages/{iid}/" in guide["url"]


def test_bridge_uses_the_operator_configuration(monkeypatch):
    script = Path(__file__).resolve().parents[1] / "scripts" / "pages" / "bridge.py"
    spec = importlib.util.spec_from_file_location("test_pages_bridge", script)
    bridge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge)
    pid, wid = str(uuid4()), str(uuid4())
    monkeypatch.setenv("PROJECT_OS_WORKSPACE_SLUG", "demo")
    monkeypatch.setenv("PROJECT_OS_WORKSPACE_ID", wid)
    monkeypatch.setenv("PROJECT_OS_API_CONTAINER", "demo-api")
    monkeypatch.setenv("PROJECT_OS_PLANE_URL", "https://plane.example.org")
    monkeypatch.delenv("PROJECT_OS_TEST_PROJECT_ID", raising=False)
    requested = {"args": {"action": "list", "project_id": pid}, "token": "test-token",
                 "workspace": "other", "config": {"workspace_id": str(uuid4())}}
    assert bridge.handle(requested)["status"] == "not_found_or_denied"

    def run(command, request):
        assert command[:7] == ["/usr/bin/docker", "exec", "-i", "-u", "nobody", "-w", "/code"]
        assert command[7] == "demo-api"
        assert request["config"] == {
            "slug": "demo", "workspace_id": wid, "base_url": "https://plane.example.org", "sandbox_id": None,
        }
        return {"status": "ok"}

    monkeypatch.setattr(bridge, "run", run)
    assert bridge.handle({**requested, "workspace": "demo"}) == {"status": "ok"}
