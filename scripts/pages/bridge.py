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


def failed(stage, exc, data):
    size = len((data.get("description_html") or "").encode("utf-8"))
    failure = {"status": "preparation_failed", "written": False, "stage": stage,
               "kind": type(exc).__name__, "html_bytes": size}
    if isinstance(exc, subprocess.TimeoutExpired):
        failure.update(code="timeout", reason=f"{stage} exceeded the {exc.timeout}s timeout")
    elif isinstance(exc, subprocess.CalledProcessError):
        hint = {125: "container startup failed", 126: "entrypoint is not executable",
                127: "entrypoint not found", 137: "process killed, check the container memory limit"}.get(
                    exc.returncode, "subprocess failed")
        failure.update(code="process_exit", exit_code=exc.returncode,
                       reason=f"{stage}: {hint} (exit {exc.returncode})")
    elif isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
        failure.update(code="invalid_output", reason=f"{stage} returned invalid or truncated JSON")
    else:
        failure.update(code="unavailable", reason=f"{stage} failed before writing ({type(exc).__name__})")
    return failure


def convert(cmd, data):
    try:
        result = run(cmd, data)
    except Exception as exc:
        return None, failed("editor", exc, data)
    if not isinstance(result, dict) or not {"binary", "html", "json"} <= result.keys():
        error = result.get("error", {}) if isinstance(result, dict) else {}
        stage = error.get("stage")
        if stage not in ("stdin_read", "stdin_parse", "html_encode", "base_decode", "merge", "verify", "render"):
            stage = "editor"
        code = error.get("code")
        if code in ("already_applied", "operation_conflict", "heading_conflict"):
            return None, {"status": "unchanged" if code == "already_applied" else "conflict",
                          "reason": code, "written": False}
        conversion = {
            "stdin_read": "Editor could not finish reading the input stream",
            "stdin_parse": "Editor received incomplete or invalid JSON on stdin",
            "html_encode": "Could not convert the supplied HTML to an editor document",
            "base_decode": "Could not decode the existing page's Yjs document before applying the edit",
            "merge": "Could not merge the edit into the existing Yjs document",
            "verify": "Could not read the title from the converted Yjs document",
            "render": "Could not render the merged document as HTML and JSON",
        }
        reasons = {"title_mismatch": "Editor changed the page title during conversion",
                   "empty_html": "Editor returned empty HTML",
                   "range_error": "Editor exceeded a size or nesting limit",
                   "type_error": "Editor rejected the document structure",
                   "conversion_failed": conversion.get(stage, "Editor could not convert the document")}
        if code not in reasons:
            code = "invalid_output"
        return None, {"status": "preparation_failed", "written": False, "stage": stage,
                      "code": code, "reason": reasons.get(code, "Editor returned an incomplete document"),
                      "html_bytes": len(data["description_html"].encode("utf-8"))}
    return result, None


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
          "python", "-B", "-c", (HERE / "page_text.py").read_text(encoding="utf-8") + "\n" +
          (HERE / "backend.py").read_text(encoding="utf-8")]
    action = args["action"]
    if action in {"update", "attach", "create"}:
        data = {"name": args.get("name"), "description_html": args.get("description_html")}
        if action != "create":
            preliminary = run(db, {**request, "prepare": True})
            if preliminary.get("status") != "ready":
                return None, preliminary
            data = preliminary["render"]
            if args.get("operation"):
                args["expected_version"] = preliminary["version"]
            if action == "attach":
                request["asset_id"] = preliminary["asset_id"]
        # Container gets only title/body. Never pass it the API token or project data.
        request["editor"], error = convert([
            "/usr/bin/docker", "run", "--rm", "-i", "--pull=never", "--network=none", "--read-only",
            "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user=nobody", "--memory=420m",
            "--pids-limit=64", "--cpus=1.5", "-w", "/app/apps/live", "--entrypoint=node",
            "makeplane/plane-live:v1.5.1", "--input-type=module", "-e", (HERE / "editor.mjs").read_text()
        ], data)
        if error:
            if error.get("reason") == "already_applied":
                error.update(id=args["page_id"], version=preliminary["version"], replay=True)
            return None, error
    return db, request


def handle(payload):
    pid = payload["args"]["project_id"]
    try:
        db, request = prepare(payload)
    except Exception as exc:
        return {"project_id": pid, **failed("prepare_page", exc, payload["args"])}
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
