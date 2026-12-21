#!/bin/bash
cd "$(dirname "$0")" || exit 1
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
if ! python3 -B auto.py --stop; then
  echo '중지 요청 실패 · Auto.command 터미널에서 Control+C 후 토스에서 주문 상태를 확인하세요.'
fi
read -r -p 'Enter로 닫기'
