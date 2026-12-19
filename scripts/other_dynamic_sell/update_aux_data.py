"""更新指定币种的辅助数据（资金费率、恐慌贪婪指数）。

- 资金费率：币安 U 本位永续接口，按 symbol 分页；--full 时从 --start 起全量重拉覆盖，
  否则本地无文件时自动全量、有文件时仅增量补齐。
- 恐慌贪婪指数：alternative.me 全量拉取并与本地合并去重。

用法示例：
  python scripts/other_dynamic_sell/update_aux_data.py --config user_data/config_other_dynamic_1d_eth_live.json --full
  python scripts/other_dynamic_sell/update_aux_data.py --coin sol --out-dir user_data/data_other_live/sol --symbol SOLUSDT --full
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from user_data.other_dynamic_sell.live_data import (  # noqa: E402
    format_aux_status_lines,
    resolve_aux_paths,
    resolve_proxy,
    update_aux_data,
)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=None, help="freqtrade 配置（读取 ds_* 路径/代理/symbol）")
    ap.add_argument("--coin", default="eth")
    ap.add_argument("--symbol", default=None)
    ap.add_argument("--out-dir", default=None)
    ap.add_argument("--proxy", default=None)
    ap.add_argument("--start", default="2019-09-01")
    ap.add_argument("--full", action="store_true", help="忽略本地已有记录，从 --start 全量重拉资金费")
    args = ap.parse_args()

    cfg: dict = {}
    if args.config:
        cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    coin = str(cfg.get("ds_coin") or args.coin).strip().lower()
    symbol = str(cfg.get("ds_symbol") or args.symbol or f"{coin.upper()}USDT").strip().upper()

    proxy = args.proxy
    if proxy is None and cfg:
        proxy = resolve_proxy(cfg)
    if proxy and proxy.lower() in ("", "none", "off"):
        proxy = None

    if cfg:
        funding_path, fg_path = resolve_aux_paths(cfg)
    else:
        out_dir = Path(args.out_dir) if args.out_dir else ROOT / "user_data" / "data_other_live" / coin
        if not out_dir.is_absolute():
            out_dir = ROOT / out_dir
        funding_path = out_dir / f"funding_rate_{symbol}.csv"
        fg_path = out_dir / "fear_greed_index.csv"

    status = update_aux_data(
        funding_path.parent, proxy, force=True,
        funding_path=funding_path, fg_path=fg_path,
        symbol=symbol, full=args.full, start_default=args.start,
    )
    for line in format_aux_status_lines(status):
        print(line)
    if status.get("errors"):
        print("errors:", status["errors"], file=sys.stderr)
    print(f"输出目录: {funding_path.parent}")
    raise SystemExit(0 if status.get("ok") else 1)


if __name__ == "__main__":
    main()
