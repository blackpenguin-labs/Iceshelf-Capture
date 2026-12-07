#!/usr/bin/env bash
# Prerequisite probe, then a real strict-mode inspect/plan/apply through the isolated worker.
set -euo pipefail
/usr/local/bin/isolation-preflight.sh
cli=/opt/iceshelf-capture/bin/iceshelf-capture
/opt/iceshelf-capture/bin/python /opt/iceshelf-capture/make_sample.py sample.pdf
"$cli" inspect sample.pdf --json >/dev/null
"$cli" plan create sample.pdf --order 3,1 --exclude 2:blank --rotate 1:90 --output plan.json \
  >/dev/null
"$cli" apply plan.json --input sample.pdf --output-dir result >/dev/null
test -s result/COMPLETE
grep -q '"isolation":"strict"' result/manifest.json
printf '%s\n' '{"name":"container-ocr","revision":1,"ocr":{"languages":["deu","eng"],"pages":"all"}}' > ocr-profile.json
"$cli" recognize sample.pdf --profile ocr-profile.json --output observations.json --store ocr-store
# Native sample pages deliberately use pages=all to exercise the real C API under seccomp.
grep -q '"kind":"ocr_text"' observations.json
echo "PASS strict worker end-to-end (including OCR)"
