#!/usr/bin/env bash
# Start the Studio: ./run.sh [port]   (default 8765)
set -e
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  echo "Not installed yet. Run ./install.sh first."; exit 1
fi
source .venv/bin/activate
exec python er_clip.py studio "${1:-8765}"
