#!/bin/zsh
cd -- "$(dirname -- "$0")" || exit 1
if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3.9+ is required. Install Python from https://www.python.org/downloads/."
  read "REPLY?Press Enter to exit."
  exit 1
fi
python3 -B gpt_migrate.py "$@"
code=$?
echo
read "REPLY?Press Enter to close."
exit $code
