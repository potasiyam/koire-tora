#!/usr/bin/env bash
# Start the local board on 127.0.0.1:8765 (macOS/Linux; Windows uses run.cmd)
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p data
exec python -m uvicorn app:app --host 127.0.0.1 --port 8765
