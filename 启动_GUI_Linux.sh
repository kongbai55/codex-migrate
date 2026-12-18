#!/bin/sh
# 可通过 sh ./启动_GUI_Linux.sh 启动。
tool_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P) || exit 1
if ! command -v python3 >/dev/null 2>&1 || ! python3 -B -c 'import sys; sys.exit(sys.version_info < (3,9))'; then
  printf '%s\n' '需要 Python 3.9 或以上。请使用发行版的软件包管理器安装 Python 及其 Tkinter 组件。'
  exit 1
fi
python3 -B "$tool_dir/gpt_migrate_gui.py"
gpt_gui_exit=$?
if [ "$gpt_gui_exit" -ne 0 ]; then
  printf '\n%s\n' '图形窗口需要 Tkinter 和可用的图形桌面。终端模式可运行同目录的 启动_Linux.sh。'
fi
exit "$gpt_gui_exit"
