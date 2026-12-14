#!/bin/bash
# Root-owned install. No API credentials and no secret decryption key on this host.
set -euo pipefail
umask 077
cd "${SNAPSHOT_DIR:?set private output directory}"
exec 9>.lock
flock -n 9 || exit 1
stamp=$(date -u +%Y%m%dT%H%M%SZ)
work=$(mktemp -d .snapshot.XXXXXX)
trap 'rm -rf -- "$work"' EXIT
db=${PLANE_DB_CONTAINER:?set database container}
vol=$(docker volume inspect -f '{{.Mountpoint}}' "${PLANE_UPLOADS_VOLUME:?set upload volume}")
test -d "$vol"
docker exec "$db" sh -ec 'PGHOST=/var/run/postgresql pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$work/plane.dump"
docker exec -i "$db" pg_restore -l < "$work/plane.dump" >/dev/null
python3 - "$work" <<'PY'
import sqlite3,sys,os
from pathlib import Path
from contextlib import closing
for folder,name in [('state','oplog'),('history','history')]:
    root=Path(os.environ['PLANE_MCP_'+folder.upper()+'_DIR'])
    path=(root/(name+'.sqlite3')).resolve().as_uri()+'?mode=ro'
    with closing(sqlite3.connect(path, uri=True)) as src, closing(sqlite3.connect(f'{sys.argv[1]}/{name}.sqlite3')) as dst:
        src.backup(dst)
        if dst.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise RuntimeError(name)
PY
tar -C "$vol" -czf "$work/uploads.tgz" .
(cd "$work"; sha256sum plane.dump *.sqlite3 uploads.tgz > SHA256SUMS)
tar -C "$work" -cf - SHA256SUMS plane.dump history.sqlite3 oplog.sqlite3 uploads.tgz | age -R "${AGE_RECIPIENT_FILE:?set public recipient file}" -o "$work/archive"
test -s "$work/archive"
mv "$work/archive" "plane-$stamp.tar.age"
find . -maxdepth 1 -type f -name 'plane-????????T??????Z.tar.age' -mtime +13 -delete
echo "Encrypted Plane snapshot $stamp"
