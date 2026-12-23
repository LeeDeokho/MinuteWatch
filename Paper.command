#!/bin/bash
cd "$(dirname "$0")" || exit 1
export PATH="$PWD/.venv/bin:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
if ! python3 -c 'import sys; sys.exit(sys.version_info < (3,10))' 2>/dev/null; then
  echo 'Python 3.10 이상이 필요합니다. README.md를 확인하세요.'
else
  /usr/bin/caffeinate -i python3 -B paper.py
fi
read -r -p 'Enter로 닫기'
