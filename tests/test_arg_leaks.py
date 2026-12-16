"""Неверные аргументы page_import/page_attachment: значение (ссылка с подписью) не уходит ни в ответ, ни в stderr."""

import asyncio
import json
import os
import sys

import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport

SECRET = "sig-5ecret-7c1e9a"
URL = f"https://files.example.org/scan.pdf?sig={SECRET}"
PID = "11111111-1111-4111-8111-111111111111"
CHANGE = {"reason": "r"}

CASES = [
    ("page_import", dict(project_id=PID, change=CHANGE, url=URL), "unknown_arguments"),
    ("page_attachment", dict(action="upload", project_id=PID, page_id=PID, change=CHANGE, link=URL),
     "unknown_arguments"),
    ("page_import", dict(change=CHANGE, source_url=URL), "invalid_arguments"),
    ("page_attachment", dict(action="upload", project_id=PID, source_url=URL), "invalid_arguments"),
    ("page_import", dict(project_id=[URL], change=CHANGE), "invalid_arguments"),
    ("page_import", dict(project_id=PID, change=CHANGE, title={"t": URL}), "invalid_arguments"),
    ("page_import", dict(project_id=PID, change=CHANGE, key=[URL]), "invalid_arguments"),
    ("page_import", dict(project_id=PID, change=CHANGE, transcript=[URL], data_base64="eA=="), "invalid_arguments"),
    ("page_import", dict(project_id=PID, change={"reason": [URL]}), "invalid_arguments"),
    ("page_import", dict(project_id=PID, change=URL), "invalid_arguments"),
    ("page_attachment", dict(action="upload", project_id=PID, page_id=PID, change=CHANGE,
                             expected_version={"v": URL}), "invalid_arguments"),
    ("page_attachment", dict(action=[URL], project_id=PID, page_id=PID), "invalid_arguments"),
    ("page_attachment", dict(action="upload", project_id=PID, page_id=7, source_url=URL), "invalid_arguments"),
]


def _check(results):
    for (tool, _, code), r in zip(CASES, results):
        text = "".join(getattr(b, "text", "") for b in r.content)
        assert r.is_error and SECRET not in text and "files.example.org" not in text, (tool, text)
        body = json.loads(text[text.index("{"):])
        assert body["error"] == code and "source_url" in body["allowed"], text
        if code == "unknown_arguments":
            assert "source_url" in body["instead"]


async def _calls(client):
    out = []
    for tool, args, _ in CASES:
        out.append(await client.call_tool(tool, args, raise_on_error=False))
    return out


def test_bad_args_in_memory(mcp, caplog, capfd):
    import logging
    caplog.set_level(logging.DEBUG)
    for m in mcp.middleware:
        if type(m).__name__ == "PlaneLoggingMiddleware":
            m.include_payloads = False  # как в проде: LOG_PAYLOADS=false

    async def go():
        async with Client(mcp) as c:
            return await _calls(c)

    _check(asyncio.run(go()))
    err = capfd.readouterr()
    assert SECRET not in caplog.text and SECRET not in err.out + err.err


def test_bad_args_through_stdio_entrypoint(tmp_path):
    """Настоящая точка входа службы: stdio, LOG_PAYLOADS=false выставляет она сама; stderr — в файл."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PLANE_", "LOG_PAYLOADS"))}
    env.update(PLANE_MCP_STATE_DIR=str(tmp_path / "state"), PLANE_MCP_HISTORY_DIR=str(tmp_path / "history"),
               PLANE_API_KEY="test-key", PLANE_WORKSPACE_SLUG="test", PLANE_BASE_URL="https://plane.invalid",
               PYTHONIOENCODING="utf-8")
    log = tmp_path / "stderr.log"

    async def go():
        with open(log, "w", encoding="utf-8") as f:
            transport = StdioTransport(command=sys.executable, args=["-m", "plane_project_os", "stdio"],
                                       env=env, cwd=str(tmp_path), log_file=f)
            async with Client(transport) as c:
                return await _calls(c)

    _check(asyncio.run(go()))
    stderr = log.read_text(encoding="utf-8", errors="replace")
    assert SECRET not in stderr and "files.example.org" not in stderr
