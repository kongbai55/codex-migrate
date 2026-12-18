#!/bin/sh
# Works even when the executable bit was lost during ZIP extraction:
# sh ./启动_Linux.sh
tool_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P) || exit 1
if ! command -v python3 >/dev/null 2>&1 || ! python3 -B -c 'import sys; sys.exit(sys.version_info < (3,9))'; then
  printf '%s\n' '需要 Python 3.9 或以上，请使用 Linux 发行版的软件包管理器安装 python3。'
  exit 1
fi
exec python3 -B "$tool_dir/gpt_migrate.py" "$@"
