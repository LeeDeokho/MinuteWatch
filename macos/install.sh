#!/bin/bash
# Build and install locally. No Developer ID, uploaded build or API credentials needed.
set -euo pipefail
cd "$(dirname "$0")/.."
python="${PYTHON:-.venv/bin/python3}"
base="$("$python" -I -B -c 'import sys; print(sys.base_prefix)')"
version="$("$python" -I -B -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
runtime="$base/bin/python$version"
if [[ ! -x "$runtime" ]] || otool -L "$runtime" | grep -Eq 'libpython|Python.framework'; then
    echo '독립 실행형 Python이 필요합니다. uv로 설치한 CPython 3.12를 PYTHON에 지정하세요.' >&2
    exit 1
fi
dest="$HOME/Applications/MinuteWatch.app"
if [[ -e "$dest" ]]; then
    if [[ "$(plutil -extract CFBundleIdentifier raw "$dest/Contents/Info.plist")" != kr.minutewatch.paper ]]; then
        echo '같은 이름의 다른 앱이 있어 설치를 중단합니다.' >&2
        exit 1
    fi
    if [[ "${1-}" != "--update" ]] && pgrep -x MinuteWatch >/dev/null; then
        echo '메뉴 막대에서 MinuteWatch를 종료한 다음 다시 설치하세요.' >&2
        exit 1
    fi
fi
mkdir -p "$HOME/Applications"
tmp="$(mktemp -d "$HOME/Applications/.minutewatch-install.XXXXXXXX")"
trap 'rm -rf "$tmp"' EXIT
app="$tmp/MinuteWatch.app"
res="$app/Contents/Resources"
pylib="$res/runtime/lib/python$version"
mkdir -p "$app/Contents/MacOS" "$pylib/lib-dynload" "$res/runtime/bin" "$tmp/MinuteWatch.iconset"
cp macos/Info.plist "$app/Contents/"
plutil -lint "$app/Contents/Info.plist"
xcrun swiftc -swift-version 5 -O -target "$(uname -m)-apple-macosx13.0" \
    macos/main.swift macos/Views.swift macos/Controls.swift macos/Engine.swift macos/StrategyBridge.swift macos/Telegram.swift -o "$app/Contents/MacOS/MinuteWatch"
xcrun swift macos/build/icon.swift "$tmp/MinuteWatch.iconset"
iconutil -c icns "$tmp/MinuteWatch.iconset" -o "$res/MinuteWatch.icns"

# Copy only paper-mode code and a self-contained standard library. Do not include the project or profiles.
cp paper.py paper_ai.py paper_book.py paper_quotes.py paper_plan.py paper_stats.py paper_insights.py paper_service.py paper_strategy.py paper_parallel.py paper_analysis.py paper_review.py paper_backtest.py paper.html macos/StrategyEditor.html paper_research.py "$res/"
cp -L "$runtime" "$res/runtime/bin/python3"
rsync -a --exclude=__pycache__ --exclude=site-packages --exclude=lib-dynload \
    --exclude='config-*' --exclude='*.pyc' --exclude=ensurepip --exclude=idlelib \
    --exclude=tkinter --exclude=turtledemo --exclude=test "$base/lib/python$version/" "$pylib/"
codesign --force --sign - "$res/runtime/bin/python3"
"$res/runtime/bin/python3" -I -B -c '
import pathlib, sys, ssl
root = pathlib.Path(sys.executable).parents[1]
assert pathlib.Path(sys.base_prefix) == root, "Python runtime is not relocatable"
sys.path.insert(0,str(root.parent))
import paper_service
assert ssl.create_default_context().get_ca_certs(), "No trust store"
assert not set(sys.modules).intersection({"pair","auto","engine","watch"})
'
codesign --force --sign - "$app"
codesign --verify --deep --strict --verbose=2 "$app"
if [[ "${1-}" == "--update" ]]; then
    echo "빌드 검증 완료  $app"
    echo '기존 앱의 종료를 기다립니다. 일시정지를 누르지 않고 종료하면 운용 중 상태를 유지합니다.'
    until ! pgrep -x MinuteWatch >/dev/null; do sleep 0.25; done
fi
if [[ -e "$dest" ]]; then
    mv "$dest" "$tmp/previous.app"
fi
if ! mv "$app" "$dest"; then
    if [[ -e "$tmp/previous.app" ]]; then mv "$tmp/previous.app" "$dest"; fi
    exit 1
fi
echo "설치 완료  $dest"
if ! open "$dest" --args --show-dashboard; then
    if [[ -e "$tmp/previous.app" ]]; then
        mv "$dest" "$tmp/failed.app"
        mv "$tmp/previous.app" "$dest"
        open "$dest" --args --show-dashboard
    fi
    exit 1
fi
