"""Bitget 辅助数据定时刷新守护脚本（多币种通用；可替代/补充策略进程内的自动刷新）。

- 启动时立即刷新一次；
- 之后每 --interval 秒刷新一次（默认 900）；
- 每天 UTC 00:01 之后额外执行一次天维度刷新（资金费 8h 结算，到期才请求）；
- --config 指定该币种的 freqtrade 配置文件，用于读取代理与辅助 CSV 路径、symbol。

用法:
  python scripts/bitget_dynamic_sell/live_data_daemon.py --once --config user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_btc_live.json
  python scripts/bitget_dynamic_sell/live_data_daemon.py --interval 900 --config /path/config.json
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from user_data.bitget_dynamic_sell.live_data import (  # noqa: E402
    AuxDataUpdater,
    format_aux_status_lines,
    resolve_aux_paths,
    resolve_proxy,
    update_aux_data,
)


def _load_cfg(path: str | None) -> dict:
    if not path:
        return {}
    p = Path(path)
    if not p.is_absolute():
        p = ROOT / p
    return json.loads(p.read_text(encoding="utf-8"))


def _resolve_args(args, cfg: dict) -> str | None:
    if args.proxy is not None:
        val = args.proxy
    elif cfg:
        val = resolve_proxy(cfg)
    else:
        val = args.proxy
    if not val:
        return None
    return None if str(val).lower() in ("", "none", "off") else str(val)


def _resolve_paths(args, cfg: dict) -> tuple[Path, Path, str]:
    if cfg:
        funding_path, fg_path = resolve_aux_paths(cfg)
        coin = str(cfg.get("ds_coin") or args.coin).strip().lower()
    else:
        coin = str(args.coin).strip().lower()
        out_dir = Path(args.data_dir) if args.data_dir else ROOT / "user_data" / "data_bitget_live" / coin
        if not out_dir.is_absolute():
            out_dir = ROOT / out_dir
        funding_path = out_dir / f"funding_rate_{args.symbol.upper()}.csv"
        fg_path = out_dir / "fear_greed_index.csv"
    if args.funding_csv:
        funding_path = Path(args.funding_csv)
    if args.fear_greed_csv:
        fg_path = Path(args.fear_greed_csv)
    if not funding_path.is_absolute():
        funding_path = ROOT / funding_path
    if not fg_path.is_absolute():
        fg_path = ROOT / fg_path
    symbol = str((cfg or {}).get("ds_symbol") or args.symbol or f"{coin.upper()}USDT").upper()
    return funding_path, fg_path, symbol


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=None, help="freqtrade 配置（读取代理/辅助 CSV 路径/symbol）")
    ap.add_argument("--coin", default="btc")
    ap.add_argument("--symbol", default=None)
    ap.add_argument("--data-dir", default=None)
    ap.add_argument("--funding-csv", default=None, help="覆盖资金费率 CSV 路径")
    ap.add_argument("--fear-greed-csv", default=None, help="覆盖恐慌贪婪 CSV 路径")
    ap.add_argument("--proxy", default=None, help="代理地址；none 表示不使用代理")
    ap.add_argument("--interval", type=float, default=900.0)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--full", action="store_true", help="资金费率全量重拉（仅建议配合 --once 使用）")
    args = ap.parse_args()

    if not args.symbol:
        args.symbol = f"{str(args.coin).upper()}USDT"
    cfg = _load_cfg(args.config)
    proxy = _resolve_args(args, cfg)
    funding_path, fg_path, symbol = _resolve_paths(args, cfg)
    funding_path.parent.mkdir(parents=True, exist_ok=True)
    fg_path.parent.mkdir(parents=True, exist_ok=True)

    if args.once:
        status = update_aux_data(
            funding_path.parent, proxy, force=True,
            funding_path=funding_path, fg_path=fg_path,
            symbol=symbol, full=args.full,
        )
        print(json.dumps(status, ensure_ascii=False, indent=2))
        sys.exit(0 if status.get("ok") else 1)

    updater = AuxDataUpdater(
        funding_path.parent, proxy=proxy, interval_sec=args.interval,
        funding_path=funding_path, fg_path=fg_path, symbol=symbol,
    )
    print(f"[{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}] "
          f"辅助数据守护启动: symbol={symbol} funding={funding_path} fear_greed={fg_path} "
          f"interval={args.interval}s proxy={proxy}", flush=True)
    while True:
        try:
            status = updater.run_once()
            for line in format_aux_status_lines(status):
                print(f"[{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}] "
                      f"{line}", flush=True)
            if status.get("errors"):
                print(f"[{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}] "
                      f"errors={status.get('errors')}", flush=True)
        except Exception as exc:
            print(f"[{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}] "
                  f"更新异常: {exc}", flush=True)
        deadline = time.time() + args.interval
        last_day = datetime.now(timezone.utc).date()
        while time.time() < deadline:
            cur = datetime.now(timezone.utc)
            if cur.date() != last_day and (cur.hour > 0 or cur.minute >= 1):
                break
            time.sleep(min(30.0, max(1.0, deadline - time.time())))


if __name__ == "__main__":
    main()
