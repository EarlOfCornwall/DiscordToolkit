#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
SRC="${1:?usage: ./clone.sh <source_guild_id> <target_guild_id>}"
DST="${2:?usage: ./clone.sh <source_guild_id> <target_guild_id>}"
PY="${PYTHON:-python}"

"$PY" "$ROOT/ServerCloner/main.py" export --source "$SRC"
"$PY" "$ROOT/MassChannelCreater/main.py" --from-bundle "$ROOT/ServerCloner/bundles/$SRC" --guild "$DST" --apply
"$PY" "$ROOT/ServerCloner/main.py" import --bundle "$ROOT/ServerCloner/bundles/$SRC" --target "$DST"
