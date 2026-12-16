# Install on a Plane host

This guide uses Linux, systemd, Docker and Python 3.11 or newer on the host running **Plane CE 1.5.1**. Use the official [Plane release](https://github.com/makeplane/plane/releases/tag/v1.5.1) if you need a fresh instance. Create a workspace and projects with identifiers `SKILLS` and `MCPTEST`. Enable Pages in both, and create an API token for a member permitted to create pages and tasks there. Keep a separate project for the demo or reuse MCPTEST.

Get the workspace and project UUIDs from the Plane API. `GET /api/v1/workspaces/<slug>/projects/` returns project IDs and their workspace ID. The adapter needs the Compose container name of the `api` service. Get it from `docker compose ps api` in the Plane deployment directory. Use the origin of your Plane instance in both environment files, including the port if applicable.

## Install the stdio service

Clone this repository on the host. Use a stable location for the checkout and a service account without Docker access. From the checkout, run:

```sh
sudo useradd --system --home-dir /var/lib/plane-project-os --shell /usr/sbin/nologin planeproject
sudo install -d -m 0700 -o planeproject -g planeproject /var/lib/plane-project-os
sudo install -d -m 0750 -o root -g planeproject /etc/plane-project-os
sudo install -m 0640 -o root -g planeproject .env.example /etc/plane-project-os/mcp.env
sudo python3 -m venv /opt/plane-project-os-venv
sudo /opt/plane-project-os-venv/bin/pip install '.[importer]'
```

Fill in `/etc/plane-project-os/mcp.env`, including the token and the UUID of SKILLS. Keep that file readable only by root and the service group. Set the API origin to the Plane instance itself. The optional test UUID is the one for MCPTEST.

## Outbound downloads

`page_import` and `page_attachment` can fetch a file from `source_url` or Google Drive. The loader accepts only HTTPS on port 443, checks every DNS answer and redirect, refuses private, loopback, link-local and the host's own addresses, follows up to five redirects, stops at 5 MiB and runs at most two downloads at a time. `PLANE_MCP_FETCH_DEADLINE` sets the overall deadline in seconds (default 45). Plane headers and tokens are never sent to the source. Allow outbound HTTPS from the service if you want this feature.

### Optional: private Google Drive files

Without configuration only files shared as "Anyone with the link can view" are available. For private files:

1. In Google Cloud, create a service account and a JSON key, and enable the Drive API. No project roles are needed.
2. Share the specific files or folder with the service account's email as Viewer.
3. Store the key for the service account: `sudo install -m 0600 -o planeproject -g planeproject key.json /etc/plane-project-os/drive-sa.json`.
4. Add `PLANE_MCP_DRIVE_CREDENTIALS=/etc/plane-project-os/drive-sa.json` (an absolute path) to `/etc/plane-project-os/mcp.env` and restart the service.

The server requests only the `drive.readonly` scope, keeps the token in memory and sends it only to googleapis.com without redirects. A broken key returns `drive_misconfigured` without the path or its contents.

## Install the Pages adapter

The adapter runs one short-lived process per local socket connection. The process uses Docker to invoke fixed code in the configured Plane API container and to render content with Plane's editor. The code files, socket units and configuration must remain owned and writable only by root. The MCP service account connects to the socket.

```sh
sudo docker pull makeplane/plane-live:v1.5.1
sudo install -d -m 0700 /usr/local/lib/plane-project-os-pages
sudo install -m 0600 scripts/pages/bridge.py scripts/pages/backend.py scripts/pages/page_text.py scripts/pages/editor.mjs \
  /usr/local/lib/plane-project-os-pages/
sudo install -m 0600 deploy/bridge.env.example /etc/plane-project-os/bridge.env
sudo install -m 0644 scripts/pages/plane-pages.socket /etc/systemd/system/plane-project-os-pages.socket
sudo install -m 0644 scripts/pages/plane-pages@.service /etc/systemd/system/plane-project-os-pages@.service
```

Fill in `bridge.env`. It contains the workspace binding, Plane origin and API container name. The adapter receives the API token from each local MCP request and checks project permissions against the installed Plane instance.

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now plane-project-os-pages.socket
sudo systemctl status plane-project-os-pages.socket
```

## Bootstrap project Pages

From a checkout readable by the service account, run the bootstrap commands with its environment:

```sh
sudo -u planeproject sh -c 'set -a; . /etc/plane-project-os/mcp.env; set +a
  /opt/plane-project-os-venv/bin/python scripts/seed.py library'
sudo -u planeproject sh -c 'set -a; . /etc/plane-project-os/mcp.env; set +a
  /opt/plane-project-os-venv/bin/python scripts/seed.py demo'
```

The second command seeds MCPTEST with an example source, vision and Roadmap. It leaves existing pages untouched. Read [the demo walkthrough](demo.md) to create an example work item, edit the Roadmap and verify the revision history.

Configure your MCP client to launch `/opt/plane-project-os-venv/bin/plane-project-os stdio` as the service account with this environment. A client running on another host can invoke that same stdio command over an SSH connection scoped to the service, or connect through a separately configured authenticated MCP gateway. Avoid copying the Plane token into a shared MCP configuration.

## Test and back up

`python -m pip install '.[test]'` and `python -m pytest -q` run the offline suite. The live suite takes several minutes and requires an empty MCPTEST, the workspace and sandbox UUIDs on both sides, and the same service environment. Run `scripts/live_check.py` as `planeproject` using the venv with the test extra installed. It checks the sandbox binding before writing and deletes only this run's fixtures. Run it before seeding the demo and confirm cleanup.

Back up Plane's database and object storage. Also back up the SQLite journals in the configured state and history directories using SQLite's backup facilities. Task writes rely on the operation journal for coordination after an uncertain response. Use one MCP process per API token for the configured rate limiter. Multiple processes still share Plane's upstream token limit.

## Optional encrypted snapshots

The examples in scripts/ops target Linux with Docker, Bash, Python 3, age and a Windows client with OpenSSH and age. Adapt and review the scripts before installing. Keep all service files and environment settings controlled by the operator.

1. Generate a recovery identity on the backup computer using age-keygen. Store the private identity outside source control with restrictive ACLs and a secure independent recovery copy. Copy only the recipient text to the server.
2. Set SNAPSHOT_DIR to a dedicated existing private directory, AGE_RECIPIENT_FILE to the public recipient file, PLANE_DB_CONTAINER and PLANE_UPLOADS_VOLUME to your container and volume, and PLANE_MCP_STATE_DIR and PLANE_MCP_HISTORY_DIR to the two journal directories. The PostgreSQL image must support local socket access as its own configured user. Use a compatible age version on both hosts.
3. Schedule snapshot.sh daily on the host with read access to the journals, Docker and the volume. It retains 14 days of matching archives. It takes sequential snapshots of the database, files and SQLite. Schedule a quiet period and inspect the timer log. External object storage needs a separate provider-specific backup.
4. Put pull.ps1 in a private directory on the backup computer alongside recovery.key and age/age.exe. Set PLANE_BACKUP_SSH_HOST to an SSH alias or user@host with read access and PLANE_BACKUP_REMOTE_DIR to the archive path. Verify the host key separately. Schedule the script at sign-in and daily after the server backup. It verifies newly downloaded ciphertext and retains 30 archives. Monitor last-ok.txt and job failures.
5. Test a trusted decrypted archive by piping it into test-restore.sh on a controlled host with Docker and a locally available RESTORE_POSTGRES_IMAGE matching the source database. The test checks hashes, extracts the volume, checks SQLite and loads the dump into an isolated disposable database. It does not start the application. Back up deployment configuration and credentials through a separate secure process.
