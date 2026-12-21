"""下载 HTX 永续历史数据（BTC/ETH/SOL）。

用法:
  python scripts/htx_dynamic_sell/download_data.py --coins btc,eth,sol
  python scripts/htx_dynamic_sell/download_data.py --coins btc --proxy none
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from user_data.htx_dynamic_sell.history import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
