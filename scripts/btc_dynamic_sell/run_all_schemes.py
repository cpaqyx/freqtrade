"""对全部 qlib 滚动方案运行 freqtrade 对齐回测，并逐方案与 qlib 交易明细对比。

用法:
  python scripts/btc_dynamic_sell/run_all_schemes.py [--schemes annual,semi,...]
输出:
  user_data/btc_dynamic_sell/alignment/summary_all_schemes.json
  user_data/btc_dynamic_sell/alignment/summary_all_schemes.csv
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

from compare_qlib import compare, latest_result, load_ft_trades  # noqa: E402

BASE_CONFIG = ROOT / "user_data/config_btc_dynamic_1d_qlib_alignment.json"
REGISTRY = ROOT / "user_data/models/btc_dynamic_sell_btc/registry.json"
TRADES_CSV = ROOT / "user_data/data_qlib/features/strategy_trades.csv"
OUT_DIR = ROOT / "user_data/btc_dynamic_sell/alignment"
TMP_DIR = ROOT / "user_data/btc_dynamic_sell/.tmp_configs"


def run_scheme(scheme: str, timerange: str, datadir: str) -> dict:
    cfg = json.loads(BASE_CONFIG.read_text(encoding="utf-8"))
    cfg["btc_scheme"] = scheme
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    cfg_path = TMP_DIR / f"alignment_{scheme}.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    cmd = [
        sys.executable, "-m", "freqtrade", "backtesting",
        "--config", str(cfg_path),
        "--strategy", "BtcDynamicSell",
        "--datadir", datadir,
        "--timerange", timerange,
        "--cache", "none",
        "--export", "trades",
    ]
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        tail = "\n".join((proc.stdout + proc.stderr).splitlines()[-15:])
        raise RuntimeError(f"scheme {scheme} 回测失败:\n{tail}")

    result = latest_result()
    import shutil
    saved_result = OUT_DIR / f"result_{scheme}.zip"
    shutil.copy2(result, saved_result)
    ft = load_ft_trades(result)
    q_all = pd.read_csv(TRADES_CSV, encoding="utf-8-sig")
    q = q_all[q_all["scheme"] == scheme].copy()
    both, summary = compare(ft, q)
    summary["scheme"] = scheme
    out_csv = OUT_DIR / f"trade_diff_{scheme}.csv"
    both.to_csv(out_csv, index=False, encoding="utf-8-sig")
    summary["trade_diff_csv"] = str(out_csv.relative_to(ROOT))
    summary["result_zip"] = str(saved_result.relative_to(ROOT))
    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--schemes", default="")
    ap.add_argument("--timerange", default="20210101-20261210")
    ap.add_argument("--datadir", default="user_data/data_qlib_alignment/binance")
    args = ap.parse_args()

    reg = json.loads(REGISTRY.read_text(encoding="utf-8"))
    schemes = args.schemes.split(",") if args.schemes else list(reg["schemes"].keys())
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    rows = []
    for s in schemes:
        print(f"[run] {s} ...", flush=True)
        summary = run_scheme(s, args.timerange, args.datadir)
        rows.append(summary)
        print(
            f"      qlib={summary['n_qlib']} ft={summary['n_freqtrade']} "
            f"matched={summary['n_matched']} only_q={summary['n_only_qlib']} "
            f"only_ft={summary['n_only_freqtrade']} "
            f"compound q={summary['qlib_compound']:.3f} ft={summary['freqtrade_compound']:.3f}",
            flush=True,
        )

    (OUT_DIR / "summary_all_schemes.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    df = pd.DataFrame(rows)
    cols = ["scheme", "n_qlib", "n_freqtrade", "n_matched", "n_only_qlib", "n_only_freqtrade",
            "exit_date_match", "exit_reason_match", "exit_price_max_abs_diff_bp",
            "ret_mean_diff", "ret_max_abs_diff", "funding_diff_mean", "funding_fee_ratio_mean",
            "qlib_compound", "freqtrade_compound", "qlib_sum_ret", "freqtrade_sum_ret",
            "result_zip"]
    df[cols].to_csv(OUT_DIR / "summary_all_schemes.csv", index=False, encoding="utf-8-sig")
    print(df[cols].to_string(index=False))


if __name__ == "__main__":
    main()
