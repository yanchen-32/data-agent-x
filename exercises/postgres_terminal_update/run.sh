#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
umask 077
bin=${PGBIN:-$(pg_config --bindir)}
tmp=$(mktemp -d /tmp/terminal-lab.XXXXXXXX)
cleanup() {
    if [[ -f "$tmp/data/postmaster.pid" ]]; then
        "$bin/pg_ctl" -D "$tmp/data" -m fast -w stop >/dev/null || return
    fi
    rm -rf -- "$tmp"
}
trap cleanup EXIT
unset PGSERVICE PGHOSTADDR PGOPTIONS PYTHONOPTIMIZE
export PGHOST="$tmp" PGPORT=5432 PGUSER=lab_owner
"$bin/initdb" -D "$tmp/data" -U "$PGUSER" --auth-local=trust --auth-host=reject --no-locale -E UTF8 >/dev/null
"$bin/pg_ctl" -D "$tmp/data" -l "$tmp/server.log" -o "-k $tmp -c listen_addresses='' -p $PGPORT" -w start >/dev/null || { cat "$tmp/server.log" >&2; exit 1; }
python3 -B lab.py
