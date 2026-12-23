#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."
testdir="$(mktemp -d)"
trap 'rm -rf "$testdir"' EXIT
mkdir -p "$testdir/runtime/bin"
ln -s "$PWD/.venv/bin/python3" "$testdir/runtime/bin/python3"
cat > "$testdir/paper_service.py" <<'PY'
import json,os,sys,time
from pathlib import Path
def emit(mode,status):
    print(json.dumps(dict(mode=mode, status=status, updated=time.time(), equity=500000,
                          seed=500000, cash=500000, usage={})),flush=True)
case=Path('case')
name=case.read_text()
if '--snapshot' in sys.argv:
    emit('paused','snapshot')
    sys.exit()
assert '--supervised' in sys.argv and '--restore' in sys.argv
if name=='bad-book':
    emit('error','invalid ledger')
    sys.exit(1)
if name.startswith('crash'):
    emit('run','before crash')
    if name=='crash-once':
        case.write_text('stable')
    os._exit(7)
emit('run','restored')
assert os.read(0,1)==b'\x01'
emit('paused','stopped')
PY
xcrun swiftc -swift-version 5 macos/Engine.swift macos/tests/recovery.swift -o "$testdir/test-recovery"
"$testdir/test-recovery" "$testdir"
