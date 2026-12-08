#!/usr/bin/env bash
# รันชุดทดสอบจำลอง (ไม่ใช้ SDR / LINE จริง) — รันได้ทั้งบน Pi และบนคอม
set -euo pipefail
cd "$(dirname "$0")"
PY=./venv/bin/python
[ -x "$PY" ] || PY=python3
"$PY" -m pip install -q -r requirements.txt -r requirements-dev.txt
"$PY" -m pytest -v -p no:warnings tests "$@"
