"""更新实盘/仿真所需辅助数据（资金费率、恐慌贪婪指数），增量拉取。

输出（默认 user_data/data_btc_live/）：
- funding_rate_BTCUSDT.csv：date,symbol,funding_rate,mark_price
- fear_greed_index.csv：date,value,classification
- update_status.json：最近一次更新时间、数据范围与错误信息

用法:
  python scripts/btc_dynamic_sell/update_aux_data.py [--out-dir user_data/data_btc_live] \
      [--proxy http://127.0.0.1:7890] [--start 2019-09-01]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from user_data.btc_dynamic_sell.live_data import (  # noqa: E402
    format_aux_status_lines,
    update_aux_data,
)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", default=str(ROOT / "user_data/data_btc_live"))
    ap.add_argument("--proxy", default=None)
    ap.add_argument("--start", default="2019-09-01")
    args = ap.parse_args()
    status = update_aux_data(args.out_dir, args.proxy, force=True)
    for line in format_aux_status_lines(status):
        print(line)
    if status.get("errors"):
        print("errors:", status["errors"])
    raise SystemExit(0 if status.get("ok") else 1)


if __name__ == "__main__":
    main()
