#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ "$(uname -s)" == Darwin && "$PWD" == */.t3/worktrees/* ]]; then
    export UV_CACHE_DIR="$PWD/.uv-cache"
fi
tracked_market_data=$(git ls-files -- data/stock/ results/)
if [[ -n "$tracked_market_data" ]]; then
    echo "Local market data and experiment results must stay outside Git:" >&2
    echo "$tracked_market_data" >&2
    exit 1
fi

uv sync --locked --python 3.14
uv run --locked python -c "import moomoo; import plotly; import kaleido; import yfinance; from webull.data.data_streaming_client import DataStreamingClient"
uv run --locked ruff check .
uv run --locked mypy .
uv run --locked python scripts/check_test_layout.py
uv run --locked python scripts/check_strategy_imports.py
uv run --locked python - <<'PY'
import sys
import unittest

suite = unittest.defaultTestLoader.discover(".")
result = unittest.TextTestRunner(verbosity=2).run(suite)
sys.exit(0 if result.wasSuccessful() and not result.skipped else 1)
PY
