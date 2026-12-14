"""Create the rule library or the fictional demo in your own Plane."""
import argparse
import asyncio
from html import escape
import os
from pathlib import Path
import sys
from uuid import UUID

from fastmcp import Client
from fastmcp.client.transports import StdioTransport


TEMPLATES = Path(__file__).resolve().parents[1] / "templates"
SOURCE = "project-os-pages"


def template(section):
    title, _, body = (TEMPLATES / f"{section}.md").read_text(encoding="utf-8").partition("\n")
    paragraphs = [f"<p>{escape(block)}</p>" for block in body.strip().split("\n\n") if block.strip()]
    return title.removeprefix("# "), "".join(paragraphs)


def uuid_env(name):
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"Set {name} before bootstrapping Pages.")
    return str(UUID(value))


async def call(client, tool, **args):
    result = await client.call_tool(tool, args)
    value = result.structured_content
    if not isinstance(value, dict):
        raise RuntimeError(f"{tool} returned an unexpected result.")
    return value


async def save(client, project_id, key, title, html):
    result = await call(
        client, "page", action="create", project_id=project_id, name=title,
        description_html=html, external_source=SOURCE, external_id=key,
        change={"reason": "Initial project template", "agent": "plane-project-os seed"},
    )
    if result.get("status") not in {"created", "unchanged"} or not result.get("verified"):
        raise RuntimeError(f"Seed stopped at {key}: {result.get('status', 'unknown')}. Check the existing page.")
    print(f"{result['status']} {key} {result['url']}")
    return result["url"]


async def run(mode):
    setting, expected = {
        "library": ("PROJECT_OS_LIBRARY_PROJECT_ID", "SKILLS"),
        "demo": ("PROJECT_OS_TEST_PROJECT_ID", "MCPTEST"),
    }[mode]
    project_id = uuid_env(setting)
    workspace_id = uuid_env("PROJECT_OS_WORKSPACE_ID")
    transport = StdioTransport(
        command=sys.executable, args=["-m", "plane_project_os"], env=os.environ.copy()
    )
    async with Client(transport) as client:
        project = await call(client, "project", action="retrieve", project_id=project_id)
        if (project.get("identifier"), str(project.get("workspace"))) != (expected, workspace_id):
            raise RuntimeError(f"Expected project {expected} in the configured workspace.")
        if mode == "library":
            for section in ("vision", "skill", "checker"):
                await save(client, project_id, section, *template(section))
            return

        source = await save(
            client, project_id, "source/kickoff", "Garden kickoff · fictional meeting notes",
            "<p>1 June 2027. The lead confirmed that the garden should welcome its first visitors in June."
            " The team needs a key to the gate before it can run a supervised tour.</p>",
        )
        link = f'<a href="{escape(source, quote=True)}">Garden kickoff</a>'
        await save(
            client, project_id, "vision", "Community garden · Vision",
            f"<p>Goal: Open the garden to neighbors with a supervised tour in June. A successful first visit "
            f"has safe access and a volunteer guide. Source: {link}.</p>",
        )
        await save(
            client, project_id, "roadmap", "Community garden · Roadmap",
            f"<p>Current stage: Confirm gate access. Next, agree a tour date and assign a volunteer. "
            f"Accept the opening milestone after the first supervised visit. Source: {link}.</p>",
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["library", "demo"])
    asyncio.run(run(parser.parse_args().mode))


if __name__ == "__main__":
    main()
