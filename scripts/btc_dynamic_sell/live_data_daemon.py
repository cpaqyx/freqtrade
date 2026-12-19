"""独立运行的辅助数据定时刷新守护脚本（可替代/补充策略进程内的自动刷新）。

- 启动时立即刷新一次；
- 之后每 --interval 秒刷新一次（默认 900）；
- 每天 UTC 00:01 之后额外执行一次天维度刷新；
- --config 可指定 freqtrade 配置文件，用于自动读取代理 (btc_update_proxy / httpsProxy)。

用法:
  python scripts/btc_dynamic_sell/live_data_daemon.py --once --config user_data/config_btc_dynamic_1d_live.json
  python scripts/btc_dynamic_sell/live_data_daemon.py --interval 900 --proxy http://127.0.0.1:7890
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

from user_data.btc_dynamic_sell.live_data import (  # noqa: E402
    AuxDataUpdater,
    format_aux_status_lines,
    resolve_proxy,
    update_aux_data,
)


def _resolve_args(args) -> str | None:
    if args.proxy is not None:
        return None if args.proxy.lower() in ("", "none", "off") else args.proxy
    if args.config:
        cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
        return resolve_proxy(cfg)
    return "http://127.0.0.1:7890"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default=str(ROOT / "user_data/data_btc_live"))
    ap.add_argument("--proxy", default=None, help="代理地址；none 表示不使用代理")
    ap.add_argument("--config", default=None, help="从 freqtrade 配置读取代理")
    ap.add_argument("--interval", type=float, default=900.0)
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    proxy = _resolve_args(args)

    if args.once:
        status = update_aux_data(args.data_dir, proxy, force=True)
        print(json.dumps(status, ensure_ascii=False, indent=2))
        sys.exit(0 if status.get("ok") else 1)

    updater = AuxDataUpdater(args.data_dir, proxy=proxy, interval_sec=args.interval)
    print(f"[{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}] "
          f"BTC 辅助数据守护启动: dir={args.data_dir} interval={args.interval}s proxy={proxy}",
          flush=True)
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
