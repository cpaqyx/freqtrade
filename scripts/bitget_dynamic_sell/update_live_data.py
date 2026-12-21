"""增量更新某 Bitget 币种的辅助数据（资金费率、恐慌贪婪指数）。

用法:
  python scripts/bitget_dynamic_sell/update_live_data.py --config user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_btc_live.json
  python scripts/bitget_dynamic_sell/update_live_data.py --coin sol --full
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from user_data.bitget_dynamic_sell.live_data import (  # noqa: E402
    DEFAULT_FUNDING_START,
    format_aux_status_lines,
    resolve_aux_paths,
    resolve_proxy,
    update_aux_data,
)


def _cfg_path(args) -> Path | None:
    if args.config:
        p = Path(args.config)
        return p if p.is_absolute() else ROOT / p
    if args.coin:
        return ROOT / "user_data" / "bitget_dynamic_sell" / f"config_bitget_dynamic_1d_{args.coin}_live.json"
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=None)
    ap.add_argument("--coin", default=None)
    ap.add_argument("--proxy", default=None, help="默认从配置读取；none 表示直连")
    ap.add_argument("--start", default=DEFAULT_FUNDING_START)
    ap.add_argument("--full", action="store_true", help="忽略本地记录，从 --start 起全量重拉资金费")
    ap.add_argument("--force", action="store_true", help="强制立刻刷新（默认增量到期才请求）")
    args = ap.parse_args(argv)

    cfg: dict = {}
    cfg_path = _cfg_path(args)
    if cfg_path is not None and cfg_path.exists():
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    coin = str(cfg.get("ds_coin") or args.coin or "btc").strip().lower()
    symbol = str(cfg.get("ds_symbol") or f"{coin.upper()}USDT").strip().upper()
    contract_code = cfg.get("ds_contract_code")

    proxy = args.proxy
    if proxy is None:
        proxy = resolve_proxy(cfg) if cfg else None
    if proxy and str(proxy).lower() in ("", "none", "off", "direct"):
        proxy = None

    if cfg:
        funding_path, fg_path = resolve_aux_paths(cfg)
    else:
        out_dir = ROOT / "user_data" / "data_bitget_live" / coin
        funding_path = out_dir / f"funding_rate_{symbol}.csv"
        fg_path = out_dir / "fear_greed_index.csv"

    status = update_aux_data(
        funding_path.parent, proxy, force=bool(args.force or args.full),
        funding_path=funding_path, fg_path=fg_path,
        symbol=symbol, full=args.full, start_default=args.start,
        contract_code=contract_code,
    )
    for line in format_aux_status_lines(status):
        print(line)
    if status.get("errors"):
        print("errors:", status["errors"], file=sys.stderr)
    print(f"输出目录: {funding_path.parent}")
    return 0 if status.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
