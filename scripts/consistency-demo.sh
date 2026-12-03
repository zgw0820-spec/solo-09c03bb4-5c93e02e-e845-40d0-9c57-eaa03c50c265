#!/usr/bin/env bash
# Consistency demo: real uvicorn + curl against a throw-away data dir.
#
#   bash scripts/consistency-demo.sh            # no Docker needed
#   PORT=8096 bash scripts/consistency-demo.sh
#
# Scenario A — a yank whose state.json write fails must not mark anything:
#   1. upload 1.0.0
#   2. make the next state.json replacement fail (pre-created directory)
#   3. yank 1.0.0 -> HTTP 500; HTML + JSON indexes keep the pre-yank markup
#   4. repair the disk, upload 3.0.0; response has version_yanked=false
#   5. state.json has no yank; restart still shows no yank
#
# Scenario B — downloads during a yank's disk write:
#   6. hold os.fsync inside the server (demo_harness control endpoints)
#   7. yank 2.0.0 blocks; meanwhile HTML index, JSON index and the wheel
#      download return at once, byte-identical, same SHA-256
#   8. release the write; the yank is then visible and survives a restart
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${PYTHON:-python3}"
PORT="${PORT:-8096}"
BASE="http://127.0.0.1:$PORT"
DATA="$(mktemp -d)"
WORK="$(mktemp -d)"
DIST="$ROOT/samples/dist"
V1="$DIST/demo_pkg-1.0.0-py3-none-any.whl"
V2="$DIST/demo_pkg-2.0.0-py3-none-any.whl"
PID=""

cleanup() {
  [[ -n "$PID" ]] && kill "$PID" 2>/dev/null || true
  rm -rf "$DATA" "$WORK"
}
trap cleanup EXIT

say() { printf '\n== %s ==\n' "$*"; }
sha() { sha256sum "$1" | cut -d' ' -f1; }
start() {  # start <module> [--factory]
  PYPILAB_DATA_DIR="$DATA" "$PY" -m uvicorn "$1" ${2:-} \
    --app-dir "$ROOT" --app-dir "$ROOT/scripts" \
    --host 127.0.0.1 --port "$PORT" --log-level warning &
  PID=$!
  for _ in $(seq 1 150); do
    curl -fsS "$BASE/healthz" >/dev/null 2>&1 && return 0
    sleep 0.1
  done
  echo "server failed to start" >&2; exit 1
}
stop() { kill "$PID" 2>/dev/null || true; wait "$PID" 2>/dev/null || true; PID=""; }
post() {  # post <version> <file>
  curl -sS -X POST "$BASE/api/upload" \
    -F "project=demo-pkg" -F "version=$1" -F "sha256=$(sha "$2")" \
    -F "file=@$2;type=application/octet-stream"
  echo
}
needs_pip() { "$PY" -m pip --version >/dev/null 2>&1; }
pip_install() {  # pip_install <target> <requirement>
  "$PY" -m pip install -q --disable-pip-version-check --no-cache-dir \
    --index-url "$BASE/simple/" --target "$1" "$2"
}
installed_version() { PYTHONPATH="$1" "$PY" -c "import demo_pkg;print(demo_pkg.__version__)"; }

[[ -f "$V1" && -f "$V2" ]] || {
  echo "-- samples/dist missing; generating with samples/wheelgen.py (stdlib only)"
  "$PY" "$ROOT/samples/wheelgen.py" 1.0.0 --outdir "$DIST"
  "$PY" "$ROOT/samples/wheelgen.py" 2.0.0 --outdir "$DIST"
}

# 3.0.0 wheel for Scenario A step 4 (generated in WORK, never written to the repo).
V3="$WORK/demo_pkg-3.0.0-py3-none-any.whl"
"$PY" "$ROOT/samples/wheelgen.py" 3.0.0 --outdir "$WORK" >/dev/null

say "Scenario A: failing state.json write during yank"
start app.main:create_app --factory
post 1.0.0 "$V1"

echo "-- break state.json (replacement will fail with EISDIR)"
mv "$DATA/state.json" "$DATA/state.json.real"
mkdir "$DATA/state.json"
code=$(curl -sS -o "$WORK/yank-fail.json" -w '%{http_code}' \
  -X POST "$BASE/api/projects/demo-pkg/1.0.0/yank" \
  -H 'content-type: application/json' -d '{"reason":"must not stick"}')
echo "yank HTTP $code: $(cat "$WORK/yank-fail.json")"
[[ "$code" == "500" ]] || { echo "FAIL: expected 500"; exit 1; }

curl -fsS "$BASE/simple/demo-pkg/" >"$WORK/html-fail.html"
grep -q 'data-yanked' "$WORK/html-fail.html" && { echo "FAIL: HTML got a phantom yank"; exit 1; }
echo "HTML index: no data-yanked (pre-yank markup kept)"
curl -fsS -H 'Accept: application/vnd.pypi.simple.v1+json' "$BASE/simple/demo-pkg/" \
  | "$PY" -c 'import json,sys; b=json.load(sys.stdin); assert all("yanked" not in f for f in b["files"]), b; print("JSON index: no yanked entry")'

echo "-- repair disk and upload 3.0.0"
rmdir "$DATA/state.json"; mv "$DATA/state.json.real" "$DATA/state.json"
post 3.0.0 "$V3" | tee "$WORK/upload-after.json"
"$PY" - "$WORK/upload-after.json" <<'PY'
import json, sys
body = json.load(open(sys.argv[1]))
assert body["created"] is True, body
assert body["version_yanked"] is False, body
print("later upload: version_yanked=false (no inherited tombstone)")
PY
"$PY" - "$DATA/state.json" <<'PY'
import json, sys
raw = json.load(open(sys.argv[1]))
bad = {v: e["yanked"] for v, e in raw["projects"]["demo-pkg"]["versions"].items() if e["yanked"]}
assert not bad, bad
print("state.json: every version yanked=false")
PY

echo "-- restart after the successful upload"
stop; start app.main:create_app --factory
grep -q 'data-yanked' <(curl -fsS "$BASE/simple/demo-pkg/") \
  && { echo "FAIL: phantom yank survived restart"; exit 1; } \
  || echo "after restart: still no data-yanked"
curl -fsS -o "$WORK/old-link.whl" "$BASE/packages/demo-pkg/demo_pkg-1.0.0-py3-none-any.whl"
cmp "$WORK/old-link.whl" "$V1" && echo "old 1.0.0 link: byte-identical"

say "Scenario B: downloads while the yank's state write is in progress"
stop
start demo_harness:app
post 2.0.0 "$V2"
ORIG_SHA=$(sha "$V2")

curl -fsS "$BASE/control/arm" >/dev/null
curl -sS -X POST "$BASE/api/projects/demo-pkg/2.0.0/yank" \
  -H 'content-type: application/json' -d '{"reason":"slow disk"}' >"$WORK/yank-slow.json" &
YANK_PID=$!
for _ in $(seq 1 150); do
  [[ "$(curl -fsS "$BASE/control/state" | "$PY" -c 'import json,sys;print(json.load(sys.stdin)["entered"])')" == "True" ]] && break
  sleep 0.05
done
kill -0 "$YANK_PID" 2>/dev/null && echo "yank request is parked inside os.fsync" || { echo "FAIL: yank already returned"; exit 1; }

T0=$("$PY" -c 'import time;print(time.time())')
curl -fsS "$BASE/simple/demo-pkg/" >"$WORK/html-during.html"
curl -fsS -D "$WORK/dl-during.headers" -o "$WORK/dl-during.whl" \
  "$BASE/packages/demo-pkg/demo_pkg-2.0.0-py3-none-any.whl"
curl -fsS -H 'Accept: application/vnd.pypi.simple.v1+json' "$BASE/simple/demo-pkg/" >"$WORK/json-during.json"
T1=$("$PY" -c 'import time;print(time.time())')
"$PY" - "$T0" "$T1" <<'PY'
import sys
print(f"HTML index + download + JSON index: {float(sys.argv[2])-float(sys.argv[1]):.3f}s while fsync was blocked")
PY
grep -q 'data-yanked' "$WORK/html-during.html" && { echo "FAIL: yank visible before commit"; exit 1; }
echo "HTML during write: pre-yank markup"
"$PY" - "$WORK/json-during.json" <<'PY'
import json, sys
body = json.load(open(sys.argv[1]))
assert all("yanked" not in f for f in body["files"]), body
print("JSON during write: no yanked entry")
PY
cmp "$WORK/dl-during.whl" "$V2" && echo "download during write: byte-identical"
GOT=$(grep -i '^x-checksum-sha256:' "$WORK/dl-during.headers" | tr -d '\r' | awk '{print $2}')
echo "sha256 during write: $GOT"
[[ "$GOT" == "$ORIG_SHA" ]] || { echo "FAIL: checksum changed"; exit 1; }

curl -fsS "$BASE/control/fire" >/dev/null
wait "$YANK_PID"
echo "yank response: $(cat "$WORK/yank-slow.json")"
curl -fsS "$BASE/simple/demo-pkg/" | grep -o 'data-yanked="[^"]*"'
curl -fsS -o "$WORK/dl-after.whl" "$BASE/packages/demo-pkg/demo_pkg-2.0.0-py3-none-any.whl"
cmp "$WORK/dl-after.whl" "$V2" && echo "download after commit: byte-identical"

echo "-- restart with the committed yank"
stop; start app.main:create_app --factory
curl -fsS "$BASE/simple/demo-pkg/" | grep -o 'data-yanked="[^"]*"'
curl -fsS -o "$WORK/dl-restart.whl" "$BASE/packages/demo-pkg/demo_pkg-2.0.0-py3-none-any.whl"
cmp "$WORK/dl-restart.whl" "$V2" && echo "download after restart: byte-identical"

if needs_pip; then
  say "pip still honours the committed yank (implicit install skips 2.0.0)"
  pip_install "$WORK/target-default" demo-pkg
  v="$(installed_version "$WORK/target-default")"
  echo "installed: $v"
  [[ "$v" == "3.0.0" ]] || { echo "FAIL: expected 3.0.0"; exit 1; }
  pip_install "$WORK/target-pin" 'demo-pkg==2.0.0'
  v="$(installed_version "$WORK/target-pin")"
  echo "exact pin installed: $v"
  [[ "$v" == "2.0.0" ]] || { echo "FAIL: expected 2.0.0"; exit 1; }
else
  echo "(pip unavailable; skipping pip-level yank checks)"
fi

say "consistency demo complete"
