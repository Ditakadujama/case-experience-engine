#!/bin/sh
set -eu
project_root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$project_root"
exec "$project_root/.venv/bin/python" -m case_experience.cli serve "$@"
