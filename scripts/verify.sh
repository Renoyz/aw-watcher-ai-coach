#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

VERIFY_HOME="$(mktemp -d)"
cleanup() {
    rm -rf "$VERIFY_HOME" build dist src/*.egg-info
}
trap cleanup EXIT
export HOME="$VERIFY_HOME"
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1

if [[ -n "${PYTHON:-}" ]]; then
    PYTHON_BIN="$PYTHON"
elif [[ -x "$ROOT_DIR/.venv/bin/python" ]]; then
    PYTHON_BIN="$ROOT_DIR/.venv/bin/python"
else
    PYTHON_BIN="$(command -v python3)"
fi

"$PYTHON_BIN" -m ruff check .
"$PYTHON_BIN" -m mypy src/aw_coach --ignore-missing-imports
# ResourceWarning raised from __del__ is wrapped by pytest as an unraisable warning,
# so both categories must be fatal for the test gate to catch leaked resources.
PYTHONPATH=src "$PYTHON_BIN" -m pytest tests/ -q \
    -W 'error::ResourceWarning' \
    -W 'error::pytest.PytestUnraisableExceptionWarning'
"$PYTHON_BIN" -m build --wheel

"$PYTHON_BIN" - <<'PY'
from pathlib import Path
from zipfile import ZipFile

wheels = sorted(Path("dist").glob("*.whl"))
if not wheels:
    raise SystemExit("No wheel produced in dist/")

with ZipFile(wheels[-1]) as wheel:
    names = set(wheel.namelist())

for required in (
    "aw_coach/rules/builtin/cn.yml",
    "aw_coach/rules/builtin/global.yml",
    "aw_coach/web/templates/dashboard.html",
    "aw_coach/web/templates/dashboard_v2.html",
    "aw_coach/web/templates/report.html",
    "aw_coach/web/templates/report_editor.html",
    "aw_coach/web/static/report-editor.js",
    "aw_coach/web/static/visual-timeline.css",
    "aw_coach/web/static/visual-timeline.js",
):
    if required not in names:
        raise SystemExit(f"Missing packaged data: {required}")

print(f"Verified wheel package data: {wheels[-1].name}")
PY
