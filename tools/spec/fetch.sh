#!/usr/bin/env bash
# Fetch the official WebAssembly spec test suite into build/spec/testsuite and
# convert every core .wast to JSON + .wasm with wabt's wast2json.
# Usage: tools/spec/fetch.sh [commit]   (default: the commit recorded in tools/spec/COMMIT)
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
dst=$root/build/spec
commit=${1:-$(cat "$root/tools/spec/COMMIT" 2>/dev/null || echo main)}
mkdir -p "$dst"
if [ ! -d "$dst/testsuite/.git" ]; then
  git clone -q https://github.com/WebAssembly/testsuite.git "$dst/testsuite"
fi
git -C "$dst/testsuite" fetch -q origin
git -C "$dst/testsuite" checkout -q "$commit"
git -C "$dst/testsuite" rev-parse HEAD > "$root/tools/spec/COMMIT"
rm -rf "$dst/json" && mkdir -p "$dst/json"
ok=0; bad=0
for f in "$dst"/testsuite/*.wast; do
  n=$(basename "$f" .wast)
  mkdir -p "$dst/json/$n"
  if wast2json --enable-all "$f" -o "$dst/json/$n/$n.json" 2>"$dst/json/$n/wast2json.err"; then
    ok=$((ok+1))
  else
    bad=$((bad+1)); rm -rf "$dst/json/$n"
  fi
done
echo "testsuite $(cat "$root/tools/spec/COMMIT"): $ok files converted, $bad not parseable by wast2json"
