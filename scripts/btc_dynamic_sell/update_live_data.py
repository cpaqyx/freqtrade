"""一键更新实盘/仿真数据（增量）：
1) 资金费率、恐慌贪婪指数 -> user_data/data_btc_live/
2) 币安永续 1d/1h 合约、标记价、资金费历史 -> user_data/data/binance/futures（回测用，可跳过）

用法:
  python scripts/btc_dynamic_sell/update_live_data.py [--proxy http://127.0.0.1:7890] [--skip-download]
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

from user_data.btc_dynamic_sell.live_data import (  # noqa: E402
    format_aux_status_lines,
    resolve_aux_paths,
    resolve_proxy,
    update_aux_data,
)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--proxy", default=None, help="默认从配置文件读取")
    ap.add_argument("--config", default=str(ROOT / "user_data/config_btc_dynamic_1d_live.json"))
    ap.add_argument("--start", default="2019-09-01", help="(保留兼容参数)")
    ap.add_argument("--skip-download", action="store_true")
    args = ap.parse_args()

    cfg_path = Path(args.config)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
    proxy = args.proxy
    if proxy is None and cfg:
        proxy = resolve_proxy(cfg)
    if proxy:
        proxy = None if proxy.lower() in ("", "none", "off") else proxy

    funding_path, fg_path = resolve_aux_paths(cfg)
    status = update_aux_data(
        funding_path.parent, proxy, force=True,
        funding_path=funding_path, fg_path=fg_path,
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
        "--pairs", "BTC/USDT:USDT",
        "--timeframes", "1d", "1h",
        "--trading-mode", "futures",
        "--candle-types", "futures", "mark", "funding_rate",
    ]
    print("运行:", " ".join(cmd[2:]))
    subprocess.run(cmd, cwd=ROOT, check=True)


if __name__ == "__main__":
    main()
