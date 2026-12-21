#!/bin/bash
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
cd "$(dirname "$0")" || exit 1
if ! python3 -c 'import sys; sys.exit(sys.version_info < (3,10))' 2>/dev/null; then
  echo 'Python 3.10 이상이 필요합니다. 설치 방법은 README.md를 확인하세요.'
  read -r -p 'Enter로 종료'
  exit 1
fi
/usr/bin/osascript -e 'display notification "화면과 알림 점검 중 · 실제 시세가 아닙니다." with title "MinuteWatch" sound name "Glass"'
exec python3 -B watch.py --demo
