"""Точка входа: официальный сервер upstream + наш слой. Транспорт — как у upstream (stdio)."""

from __future__ import annotations

import os
import sys


def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else "stdio"
    if mode != "stdio":
        sys.exit("plane-project-os supports stdio")
    state_dir = os.getenv("PLANE_MCP_STATE_DIR", "")
    if not os.path.isabs(state_dir):
        # Журнал операций и блокировки должны быть общими для всех процессов и релизов:
        # относительный путь зависит от рабочего каталога и молча разводит их по разным журналам.
        sys.exit("plane-project-os: задайте PLANE_MCP_STATE_DIR — абсолютный путь вне каталога релиза")
    os.makedirs(state_dir, exist_ok=True)
    os.environ.setdefault("LOG_PAYLOADS", "false")

    from plane_mcp.server import get_stdio_mcp

    from plane_project_os.layer import apply

    apply(get_stdio_mcp()).run()


if __name__ == "__main__":
    main()
