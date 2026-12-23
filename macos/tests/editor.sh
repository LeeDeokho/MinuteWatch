#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."
testdir="$(mktemp -d)"
trap 'rm -rf "$testdir"' EXIT
if [[ -z "${1-}" ]]; then
    mkdir -p "$testdir/runtime/bin"
    ln -s "$PWD/.venv/bin/python3" "$testdir/runtime/bin/python3"
    cp paper_strategy.py paper.html macos/StrategyEditor.html "$testdir/"
fi
xcrun swiftc -swift-version 5 macos/StrategyBridge.swift macos/tests/editor.swift -o "$testdir/editor-test"
"$testdir/editor-test" "${1:-$testdir}"
