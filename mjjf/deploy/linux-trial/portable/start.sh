#!/bin/sh
set -eu
umask 077
if [ "$(uname -sm)" != "Linux x86_64" ]; then
    echo "此包适用于 x86_64 Linux，请用 uname -m 确认服务器架构。" >&2
    exit 1
fi
cd "$(dirname "$0")"
root=$(pwd -P)
state=${FY3_HOME:-"$HOME/.local/share/fy3-demo"}
mkdir -p "$state"
cd "$state"
exec "$root/python/bin/python3" -EsB "$root/app/launcher.py" "$@"
