"""一键更新某币种的实盘/回测数据（增量）：
1) 资金费率、恐慌贪婪指数 -> user_data/data_other_live/<coin>/
2) 该币种永续合约 1d 行情、标记价、资金费历史 -> user_data/data/binance/futures（可 --skip-download）

用法:
  python scripts/other_dynamic_sell/update_live_data.py --config user_data/config_other_dynamic_1d_eth_live.json \
      [--skip-download] [--full]
"""
from __future__ import annotations

import argparse
import json
import subprocess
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


def _resolve_cfg(args) -> Path:
    if args.config:
        p = Path(args.config)
        return p if p.is_absolute() else ROOT / p
    coin = str(args.coin or "eth").lower()
    return ROOT / "user_data" / f"config_other_dynamic_1d_{coin}_live.json"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=None)
    ap.add_argument("--coin", default="eth")
    ap.add_argument("--proxy", default=None, help="默认从配置文件读取")
    ap.add_argument("--start", default="2019-09-01", help="全量重拉资金费起点")
    ap.add_argument("--full", action="store_true", help="资金费率全量重拉")
    ap.add_argument("--skip-download", action="store_true")
    args = ap.parse_args()

    cfg_path = _resolve_cfg(args)
    if not cfg_path.exists():
        print(f"[错误] 配置文件不存在: {cfg_path}", file=sys.stderr)
        raise SystemExit(1)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    coin = str(cfg.get("ds_coin") or args.coin).strip().lower()
    symbol = str(cfg.get("ds_symbol") or f"{coin.upper()}USDT").strip().upper()
    pair = ((cfg.get("exchange") or {}).get("pair_whitelist") or [None])[0]
    if not pair:
        base = symbol[:-4]
        pair = f"{base}/USDT:USDT"

    proxy = args.proxy
    if proxy is None:
        proxy = resolve_proxy(cfg)
    if proxy and proxy.lower() in ("", "none", "off"):
        proxy = None

    funding_path, fg_path = resolve_aux_paths(cfg)
    status = update_aux_data(
        funding_path.parent, proxy, force=True,
        funding_path=funding_path, fg_path=fg_path,
        symbol=symbol, full=args.full, start_default=args.start,
    )
    for line in format_aux_status_lines(status):
        print(line)
    if status.get("errors"):
        print("errors:", status["errors"], file=sys.stderr)

    if args.skip_download:
        return
    cmd = [
        sys.executable, "-m", "freqtrade", "download-data",
        "--config", str(cfg_path),
        "--pairs", str(pair),
        "--timeframes", "1d", "1h",
        "--trading-mode", "futures",
        "--candle-types", "futures", "mark", "funding_rate",
    ]
    print("运行:", " ".join(cmd[2:]))
    subprocess.run(cmd, cwd=ROOT, check=True)


if __name__ == "__main__":
    main()
