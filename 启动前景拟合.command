#!/bin/zsh
set -e
TASK_DIR="${0:A:h}"
cd "$TASK_DIR"
python3 glyphflow/serve_glyphflow.py --open
