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

from user_data.btc_dynamic_sell.live_data import resolve_proxy, update_aux_data  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--proxy", default=None, help="默认从配置文件读取")
    ap.add_argument("--config", default=str(ROOT / "user_data/config_btc_dynamic_1d_live.json"))
    ap.add_argument("--start", default="2019-09-01", help="(保留兼容参数)")
    ap.add_argument("--skip-download", action="store_true")
    args = ap.parse_args()

    cfg_path = Path(args.config)
    proxy = args.proxy
    if proxy is None and cfg_path.exists():
        proxy = resolve_proxy(json.loads(cfg_path.read_text(encoding="utf-8")))
    if proxy:
        proxy = None if proxy.lower() in ("", "none", "off") else proxy

    status = update_aux_data(ROOT / "user_data/data_btc_live", proxy)
    fr = status.get("funding_rate") or {}
    fg = status.get("fear_greed") or {}
    if fr:
        print(f"funding_rate: {fr.get('rows')} rows, {fr.get('first')} ~ {fr.get('last')} "
              f"(+{fr.get('new_rows')})")
    if fg:
        print(f"fear_greed: {fg.get('rows')} rows, {fg.get('first')} ~ {fg.get('last')} "
              f"(+{fg.get('new_rows')})")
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
