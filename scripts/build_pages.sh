#!/usr/bin/env bash
# Builds the free GitHub Pages version of Job Agent into _site/.
# Same page as the desktop app; web/static-backend.js answers its /api calls inside the browser.
set -euo pipefail
cd "$(dirname "$0")/.."
OUT=_site
rm -rf "$OUT"
mkdir -p "$OUT"
cp web/static-backend.js "$OUT/"
python3 - "$OUT/index.html" <<'PY'
import sys
src = open("jobagent/gui/static/index.html", encoding="utf-8").read()
tag = "<script>\nconst $ = s =>"
assert src.count(tag) == 1, "main script tag not found"
src = src.replace(tag, '<script src="static-backend.js"></script>\n' + tag)
src = src.replace("<title>Job Agent</title>", "<title>Job Agent: find jobs from your CV</title>\n"
                  '<meta name="description" content="Upload your CV (PDF or photo), get matching jobs and a tailored resume and cover letter for each. Free, runs in your browser.">')
open(sys.argv[1], "w", encoding="utf-8").write(src)
PY
touch "$OUT/.nojekyll"
echo "Built $OUT/"
