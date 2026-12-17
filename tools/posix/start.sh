#!/bin/sh
# This file is packaged as AscendFIRst.command for Finder and start.sh for Linux.
set -eu
umask 077
root=$(CDPATH='' cd -P "$(dirname "$0")" && pwd -P)
if [ ! -f "$root/workspace.py" ]; then
    case "$root" in
        */tools/posix) root=$(CDPATH='' cd -P "$root/../.." && pwd -P) ;;
    esac
fi
if [ ! -f "$root/workspace.py" ]; then
    echo '找不到 workspace.py。请完整解压工作台，或运行源码目录中的 tools/posix/start.sh。' >&2
    exit 1
fi
system=$(uname -s)

if [ "$system" = Darwin ]; then
    # Finder often starts Terminal without the package manager's PATH entries.
    PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
    export PATH
    state="$HOME/Library/Application Support/AscendFIRst"
else
    state="$HOME/.local/state/ascendfirst"
    case "${XDG_STATE_HOME:-}" in
        /*) state="$XDG_STATE_HOME/ascendfirst" ;;
    esac
    if [ -z "${DISPLAY:-}${WAYLAND_DISPLAY:-}${BROWSER:-}" ]; then
        set -- --no-browser "$@"
    fi
fi
if [ -z "${ASCENDFIRST_STATE_DIR:-}" ]; then
    if [ -d "$root/.state" ]; then state="$root/.state"; fi
    export ASCENDFIRST_STATE_DIR="$state"
fi

# An installed python3 may be too old or lack the SQLite tokenizer used at startup.
# Check it in memory, before creating any workspace files.
check_python() {
    "$1" -X utf8 -B -c '
import sys
if sys.version_info < (3, 10):
    sys.exit("Python >= 3.10 required")
import sqlite3, ssl
db = sqlite3.connect(":memory:")
db.execute("select json_extract(?, ?)", ("{}", "$"))
db.execute("create virtual table probe using fts5(text, tokenize=trigram)")
db.close()
'
}

if [ -n "${ASCENDFIRST_PYTHON:-}" ]; then
    interpreter=$ASCENDFIRST_PYTHON
    if ! check_python "$interpreter"; then
        echo 'ASCENDFIRST_PYTHON 指定的 Python 不可用。请检查路径、版本和 SQLite 的 JSON、FTS5 trigram 支持。' >&2
        exit 1
    fi
else
    interpreter=
    for candidate in python3 python3.14 python3.13 python3.12 python3.11 python3.10 python; do
        if command -v "$candidate" >/dev/null 2>&1 && check_python "$candidate" 2>/dev/null; then
            interpreter=$candidate
            break
        fi
    done
    if [ -z "$interpreter" ]; then
        echo '需要 Python 3.10 或以上版本，含 SSL、SQLite JSON 和 FTS5 trigram。建议安装 Python 3.12 后重试。' >&2
        echo '也可设置 ASCENDFIRST_PYTHON 指向可用的 Python 可执行文件。' >&2
        exit 1
    fi
fi

exec "$interpreter" -X utf8 -B "$root/workspace.py" "$@"
