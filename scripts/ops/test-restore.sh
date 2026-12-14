#!/bin/bash
set -euo pipefail
umask 077
tmp=$(mktemp -d)
cd "$tmp"
container=""
trap 'if test -n "$container"; then docker rm -fv "$container" >/dev/null; fi; rm -rf -- "$tmp"' EXIT
tar -xf - SHA256SUMS plane.dump oplog.sqlite3 history.sqlite3 uploads.tgz
sha256sum -c SHA256SUMS
mkdir files
tar -xzf uploads.tgz -C files
python3 - <<'PY'
import sqlite3
for db in ['oplog','history']:
    with sqlite3.connect(db+'.sqlite3') as src:
        assert src.execute('pragma integrity_check').fetchall()==[('ok',)]
        assert src.execute("select count(*) from sqlite_master where type='table'").fetchone()[0]>0
print('SQLite restore OK')
PY
container=$(docker run -d --pull=never --network none --memory 500m -e POSTGRES_HOST_AUTH_METHOD=trust "${RESTORE_POSTGRES_IMAGE:?pin a compatible local image}")
for _ in {1..40}; do if docker exec "$container" pg_isready -U postgres -h localhost >/dev/null; then break;fi; sleep 1; done
docker exec -i "$container" pg_restore --no-owner --no-acl --exit-on-error -U postgres -d postgres < plane.dump 2>"$tmp/pg.log" || { echo 'pg_restore failed'; exit 1; }
docker exec "$container" psql -U postgres -Atc "SELECT EXISTS (SELECT 1 FROM pages) AND EXISTS (SELECT 1 FROM issues)" | grep -qx t
echo "PostgreSQL isolated restore OK"
