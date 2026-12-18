"""BtcDynamicSell 自动参数优化（freqtrade hyperopt + walk-forward 样本外验证）。

流程：
1. 在 train 区间上对 buy 空间 9 个参数做 hyperopt（默认 SharpeHyperOptLossDaily）；
2. 把导出的最优参数保存到 user_data/btc_dynamic_sell/optimization/，
   并清理 user_data/strategies/BtcDynamicSell.json（避免影响对齐回测默认参数）；
3. 用最优参数在 test 区间做样本外回测，输出收益/回撤/夏普对比报告。

用法:
  python scripts/btc_dynamic_sell/optimize_params.py --epochs 80 \
      --train 20210101-20241231 --test 20250101-20261218
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import zipfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PARAM_FILE = ROOT / "user_data/strategies/BtcDynamicSell.json"
OUT_DIR = ROOT / "user_data/btc_dynamic_sell/optimization"


def run(cmd: list[str]) -> str:
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    out = proc.stdout + "\n" + proc.stderr
    if proc.returncode != 0:
        raise RuntimeError(f"命令失败: {' '.join(cmd)}\n{out[-3000:]}")
    return out


def parse_buy_params(text: str) -> dict:
    m = re.search(r"buy_params\s*=\s*\{(.*?)\}", text, re.S)
    if not m:
        return {}
    body = m.group(1)
    out = {}
    for line in body.splitlines():
        mm = re.match(r'\s*"([^"]+)"\s*:\s*([^,]+),?\s*$', line)
        if mm:
            k, v = mm.groups()
            v = v.strip()
            out[k] = json.loads(v) if v not in ("True", "False") else v == "True"
    return out


def read_latest_backtest_metrics() -> dict:
    """从 freqtrade 回测结果文件读取关键指标。"""
    last = json.loads((ROOT / "user_data/backtest_results/.last_result.json").read_text(encoding="utf-8"))
    zpath = ROOT / "user_data/backtest_results" / last["latest_backtest"]
    with zipfile.ZipFile(zpath) as z:
        name = [n for n in z.namelist() if n.endswith(".json")
                and "config" not in n and "meta" not in n][0]
        data = json.loads(z.read(name))
    s = data["strategy"][next(iter(data["strategy"]))]
    ws = s.get("wallet_stats", {})
    return {
        "trades": s.get("total_trades"),
        "total_profit_pct": round(s.get("profit_total", 0) * 100, 2),
        "final_balance": s.get("final_balance"),
        "max_drawdown_pct": round(s.get("max_drawdown_account", 0) * 100, 2),
        "sharpe_daily_wallet": ws.get("sharpe"),
        "sortino_daily_wallet": ws.get("sortino"),
        "calmar_daily_wallet": ws.get("calmar"),
        "winrate_pct": round(s.get("winrate", 0) * 100, 2),
        "long_trades": s.get("trade_count_long"),
        "short_trades": s.get("trade_count_short"),
        "backtest_start": s.get("backtest_start"),
        "backtest_end": s.get("backtest_end"),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="user_data/config_btc_dynamic_1d_backtest_real.json")
    ap.add_argument("--datadir", default="user_data/data/binance")
    ap.add_argument("--timerange", dest="run_range", default="", help="可选：覆盖 train+test 的完整区间")
    ap.add_argument("--train", default="20210101-20241231")
    ap.add_argument("--test", default="20250101-20261218")
    ap.add_argument("--epochs", type=int, default=80)
    ap.add_argument("--loss", default="SharpeHyperOptLossDaily")
    ap.add_argument("--spaces", default="buy")
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    py = sys.executable
    base_cmd = [py, "-m", "freqtrade"]

    backup = PARAM_FILE.read_text(encoding="utf-8") if PARAM_FILE.exists() else None
    if PARAM_FILE.exists():
        PARAM_FILE.unlink()
    try:
        # 1) hyperopt（训练集）
        ho = run(base_cmd + [
            "hyperopt", "--config", args.config, "--strategy", "BtcDynamicSell",
            "--datadir", args.datadir, "--timerange", args.train,
            "--spaces", args.spaces, "--epochs", str(args.epochs),
            "--hyperopt-loss", args.loss, "--random-state", str(args.seed),
        ])
        params = parse_buy_params(ho)
        if PARAM_FILE.exists():
            raw = json.loads(PARAM_FILE.read_text(encoding="utf-8"))
            full = raw.get("params", {})
            params = full.get("buy", {}) or params
        if not params:
            raise RuntimeError("未能解析 hyperopt 最优参数")
        params_path = OUT_DIR / f"best_params_{ts}.json"
        params_path.write_text(json.dumps(params, ensure_ascii=False, indent=2), encoding="utf-8")

        # 2) 样本外回测（把最优参数临时放到策略参数文件）
        ft_params = {
            "strategy_name": "BtcDynamicSell",
            "params": {"buy": params},
            "ft_stratparam_v": 1,
        }
        PARAM_FILE.write_text(json.dumps(ft_params, ensure_ascii=False, indent=2), encoding="utf-8")
        test_range = args.run_range or args.test
        bt = run(base_cmd + [
            "backtesting", "--config", args.config, "--strategy", "BtcDynamicSell",
            "--datadir", args.datadir, "--timerange", test_range,
            "--cache", "none", "--export", "trades",
        ])
        metrics = read_latest_backtest_metrics()

        report = {
            "timestamp": ts,
            "config": args.config,
            "loss": args.loss,
            "epochs": args.epochs,
            "train": args.train,
            "test": test_range,
            "best_params_file": str(params_path.relative_to(ROOT)),
            "best_params": params,
            "test_metrics": metrics,
        }
        report_path = OUT_DIR / "report_latest.json"
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False, indent=2))
        print(f"\n已保存: {params_path}")
        print(f"已保存: {report_path}")
    finally:
        # 恢复策略参数文件状态（默认无参数文件，使用类默认值 = qlib 原始参数）
        if backup is not None:
            PARAM_FILE.write_text(backup, encoding="utf-8")
        elif PARAM_FILE.exists():
            PARAM_FILE.unlink()


if __name__ == "__main__":
    main()
