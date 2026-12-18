#!/bin/zsh
tool_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P) || exit 1
python_cmd=/Library/Frameworks/Python.framework/Versions/Current/bin/python3
if [[ ! -x "$python_cmd" ]]; then
  python_cmd=$(command -v python3)
fi
if [[ -n "$python_cmd" ]] && "$python_cmd" -B -c 'import sys; sys.exit(sys.version_info < (3,9))'; then
  "$python_cmd" -B "$tool_dir/gpt_migrate_gui.py"
  gpt_gui_exit=$?
  if [[ "$gpt_gui_exit" -eq 0 ]]; then exit 0; fi
else
  gpt_gui_exit=1
fi
printf '\n%s\n' '无法启动图形窗口。请使用 python.org 提供的带 Tk 的 Python 3.9 或以上，或运行同目录的 启动_Mac.command 打开终端模式。'
if [[ -t 0 ]]; then read "REPLY?按 Enter 关闭。"; fi
exit "$gpt_gui_exit"
