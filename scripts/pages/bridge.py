"""One socket connection. Fixed commands and root-owned source files only. No network listener."""
import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit
from uuid import UUID

HERE = Path(__file__).resolve().parent


def run(cmd, obj):
    result = subprocess.run(cmd, input=json.dumps(obj, ensure_ascii=False).encode(),
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            check=True, timeout=35)
    return json.loads(result.stdout)


def prepare(payload):
    args = payload["args"]
    slug = os.environ["PROJECT_OS_WORKSPACE_SLUG"]
    if payload.get("workspace") != slug:
        return None, {"status": "not_found_or_denied", "project_id": args["project_id"]}
    base_url = os.environ["PROJECT_OS_PLANE_URL"].rstrip("/")
    parsed = urlsplit(base_url)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username
            or parsed.password or parsed.path or parsed.query or parsed.fragment):
        raise ValueError("PROJECT_OS_PLANE_URL must be an HTTP(S) origin")
    workspace_id = str(UUID(os.environ["PROJECT_OS_WORKSPACE_ID"]))
    sandbox_id = os.environ.get("PROJECT_OS_TEST_PROJECT_ID")
    config = {
        "slug": slug,
        "workspace_id": workspace_id,
        "base_url": base_url,
        "sandbox_id": str(UUID(sandbox_id)) if sandbox_id else None,
    }
    request = {"args": args, "token": payload["token"], "config": config}
    # Environment is owned by the operator. No tool caller can choose an image, container or command.
    container = os.environ["PROJECT_OS_API_CONTAINER"]
    if not container or container.startswith("-"):
        raise ValueError("invalid API container name")
    db = ["/usr/bin/docker", "exec", "-i", "-u", "nobody", "-w", "/code", container,
          "python", "-B", "-c", (HERE / "backend.py").read_text(encoding="utf-8")]
    action = args["action"]
    if action in {"update", "attach", "create"}:
        data = {"name": args.get("name"), "description_html": args.get("description_html")}
        if action != "create":
            preliminary = run(db, {**request, "prepare": True})
            if preliminary.get("status") != "ready":
                return None, preliminary
            data = preliminary["render"]
            if action == "attach":
                request["asset_id"] = preliminary["asset_id"]
        # Container gets only title/body. Never pass it the API token or project data.
        request["editor"] = run([
            "/usr/bin/docker", "run", "--rm", "-i", "--pull=never", "--network=none", "--read-only",
            "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user=nobody", "--memory=420m",
            "--pids-limit=64", "--cpus=1.5", "-w", "/app/apps/live", "--entrypoint=node",
            "makeplane/plane-live:v1.5.1", "--input-type=module", "-e", (HERE / "editor.mjs").read_text()
        ], data)
    return db, request


def handle(payload):
    pid = payload["args"]["project_id"]
    try:
        db, request = prepare(payload)
    except Exception as exc:
        print("page preparation:", type(exc).__name__, file=sys.stderr)
        return {"project_id": pid, "status": "preparation_failed", "written": False,
                "reason": "Page validation or editor conversion failed before saving",
                "kind": type(exc).__name__}
    if db is None:
        return {**request, "project_id": pid}
    return run(db, request)


if __name__ == "__main__":
    try:
        result = handle(json.loads(sys.stdin.buffer.read(10_000_000)))
    except Exception as exc:
        print("page bridge:", type(exc).__name__, file=sys.stderr)
        result = {"status": "unavailable"}
    print(json.dumps(result, ensure_ascii=False))
