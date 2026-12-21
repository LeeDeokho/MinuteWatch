#!/bin/bash
cd "$(dirname "$0")" || exit 1
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
if ! python3 -c 'import sys; sys.exit(sys.version_info < (3,10))' 2>/dev/null; then
  echo 'Python 3.10 이상이 필요합니다. README.md를 확인하세요.'
  read -r -p 'Enter로 종료'
  exit 1
fi
echo 'MinuteWatch  /  이 화면에서는 실제 주문을 전송할 수 없습니다.'
echo '1  Codex 기업 조사만 열기 · 토스 연결 없음 · 버튼을 누를 때 조사'
echo '2  Codex 자동 조사 + 토스 시세 감시 · 맥이 켜져 있을 때'
echo '3  토스 시세 감시만 열기 · Codex 사용 안 함'
echo '4  오프라인 화면 점검'
echo '1·2번은 ChatGPT의 Codex 사용량을 소비합니다. 계정의 추가 과금 설정을 확인하세요.'
read -r -p '실행할 번호 (그 외 종료)  ' action
case "$action" in
  1) python3 -B watch.py --research-only ;;
  2) /usr/bin/caffeinate -i python3 -B watch.py --auto-research ;;
  3) /usr/bin/caffeinate -i python3 -B watch.py ;;
  4) python3 -B watch.py --demo ;;
  *) exit 0 ;;
esac
read -r -p 'Enter로 종료'
