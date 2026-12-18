"""对比 freqtrade 对齐回测与 qlib 导出交易（strategy_trades.csv）。

用法:
  python scripts/btc_dynamic_sell/compare_qlib.py --scheme annual \
      --result <backtest_result.zip> [--out user_data/btc_dynamic_sell/alignment]
"""
from __future__ import annotations

import argparse
import io
import json
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]


def load_ft_trades(result_path: Path) -> pd.DataFrame:
    with zipfile.ZipFile(result_path) as z:
        name = [n for n in z.namelist() if n.endswith(".json")
                and "config" not in n and "meta" not in n][0]
        data = json.loads(z.read(name))
    strat = next(iter(data["strategy"]))
    t = pd.DataFrame(data["strategy"][strat]["trades"])
    t["open_date"] = pd.to_datetime(t["open_date"], utc=True)
    t["close_date"] = pd.to_datetime(t["close_date"], utc=True)
    t["entry_date"] = t["open_date"].dt.tz_convert(None).dt.tz_localize(None).dt.normalize()
    t["exit_date"] = t["close_date"].dt.tz_convert(None).dt.tz_localize(None).dt.normalize()
    t["side"] = np.where(t["is_short"], "short", "long")
    if "funding_fees" in t.columns:
        t["funding_ratio"] = t["funding_fees"] / t["stake_amount"]
    return t


def latest_result() -> Path:
    p = ROOT / "user_data" / "backtest_results" / ".last_result.json"
    info = json.loads(p.read_text(encoding="utf-8"))
    return p.parent / info["latest_backtest"]


def compare(ft: pd.DataFrame, q: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    q = q.copy()
    q["entry_date"] = pd.to_datetime(q["entry_date"]).dt.normalize()
    q["exit_date"] = pd.to_datetime(q["exit_date"]).dt.normalize()
    q["key"] = q["entry_date"].astype(str) + "|" + q["side"]
    ft["key"] = ft["entry_date"].dt.strftime("%Y-%m-%d") + "|" + ft["side"]

    cols_q = ["key", "date", "entry_date", "exit_date", "side", "entry_price",
              "exit_price", "exit_type", "ret_net", "funding", "fee"]
    q = q[[c for c in cols_q if c in q.columns]]
    cols_ft = ["key", "open_date", "close_date", "entry_date", "exit_date", "side",
               "open_rate", "close_rate", "exit_reason", "profit_ratio",
               "funding_fees", "profit_abs", "stake_amount"]
    ft2 = ft[[c for c in cols_ft if c in ft.columns]].copy()

    both = q.merge(ft2, on="key", how="outer", suffixes=("_q", "_ft"), indicator=True)
    both["price_diff_bp"] = (both["close_rate"] / both["exit_price"] - 1.0) * 10000.0
    both["entry_diff_bp"] = (both["open_rate"] / both["entry_price"] - 1.0) * 10000.0
    both["ret_diff"] = both["profit_ratio"] - both["ret_net"]
    both["exit_date_diff"] = (both["exit_date_ft"] - both["exit_date_q"]).dt.days
    # 费用/资金费口径分解：
    # qlib 手续费 = entry 0.02% + exit 0.05%；freqtrade = 0.035% 双边
    # ret_diff = profit_ratio - ret_net = fee_diff + funding_diff（价格与方向已对齐）
    ratio = both["exit_price"] / both["entry_price"]
    both["fee_ret_q"] = 0.0002 + 0.0005 * ratio
    both["fee_ret_ft"] = 0.00035 + 0.00035 * both["close_rate"] / both["open_rate"]
    both["fee_diff"] = both["fee_ret_ft"] - both["fee_ret_q"]
    both["funding_diff"] = both["ret_diff"] - both["fee_diff"]
    both["funding_fees_ratio"] = both["funding_fees"] / both["stake_amount"]

    matched = both[both["_merge"] == "both"]
    only_q = both[both["_merge"] == "left_only"]
    only_ft = both[both["_merge"] == "right_only"]

    summary = {
        "n_qlib": int(len(q)),
        "n_freqtrade": int(len(ft)),
        "n_matched": int(len(matched)),
        "n_only_qlib": int(len(only_q)),
        "n_only_freqtrade": int(len(only_ft)),
        "entry_price_match": int((matched["entry_diff_bp"].abs() < 1e-4).sum())
        if len(matched) else 0,
        "exit_date_match": int((matched["exit_date_diff"] == 0).sum()) if len(matched) else 0,
        "exit_price_max_abs_diff_bp": float(matched["price_diff_bp"].abs().max())
        if len(matched) else float("nan"),
        "exit_price_mean_abs_diff_bp": float(matched["price_diff_bp"].abs().mean())
        if len(matched) else float("nan"),
        "exit_reason_match": int((matched["exit_reason"] == matched["exit_type"]).sum())
        if len(matched) else 0,
        "ret_mean_diff": float(matched["ret_diff"].mean()) if len(matched) else float("nan"),
        "ret_max_abs_diff": float(matched["ret_diff"].abs().max()) if len(matched) else float("nan"),
        "fee_diff_mean": float(matched["fee_diff"].mean()) if len(matched) else float("nan"),
        "funding_diff_mean": float(matched["funding_diff"].mean()) if len(matched) else float("nan"),
        "funding_diff_max_abs": float(matched["funding_diff"].abs().max()) if len(matched) else float("nan"),
        "funding_fee_ratio_mean": float(matched["funding_fees_ratio"].mean()) if len(matched) else float("nan"),
        "qlib_compound": float((1 + q["ret_net"]).prod()),
        "freqtrade_compound": float((1 + ft["profit_ratio"]).prod()),
        "qlib_sum_ret": float(q["ret_net"].sum()),
        "freqtrade_sum_ret": float(ft["profit_ratio"].sum()),
    }
    if len(only_q):
        summary["only_qlib_keys"] = only_q["key"].tolist()
    if len(only_ft):
        summary["only_freqtrade_keys"] = only_ft["key"].tolist()
    return both, summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scheme", default="annual")
    ap.add_argument("--result", default=None)
    ap.add_argument("--trades-csv", default=str(ROOT / "user_data/data_qlib/features/strategy_trades.csv"))
    ap.add_argument("--out", default=str(ROOT / "user_data/btc_dynamic_sell/alignment"))
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    if args.result:
        result = Path(args.result)
    else:
        default_out = (ROOT / "user_data/btc_dynamic_sell/alignment").resolve()
        saved = out.resolve() / f"result_{args.scheme}.zip"
        if out.resolve() == default_out and saved.exists():
            result = saved
        else:
            result = latest_result()

    q_all = pd.read_csv(args.trades_csv, encoding="utf-8-sig")
    q = q_all[q_all["scheme"] == args.scheme].copy()
    ft = load_ft_trades(result)
    both, summary = compare(ft, q)

    both.to_csv(out / f"trade_diff_{args.scheme}.csv", index=False, encoding="utf-8-sig")
    (out / f"summary_{args.scheme}.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    # 打印差异最大的前 15 笔
    m = both[both["_merge"] == "both"].copy()
    if len(m):
        m["abs_ret_diff"] = m["ret_diff"].abs()
        show = m[(m["entry_diff_bp"].abs() > 1e-4) | (m["exit_date_diff"] != 0)
                 | (m["price_diff_bp"].abs() > 1e-4) | (m["exit_reason"] != m["exit_type"])]
        print(f"\n匹配交易中价格/日期不一致笔数: {len(show)}")
        if len(show):
            cols = ["entry_date_q", "side_q", "entry_price", "open_rate",
                    "exit_date_q", "exit_date_ft", "exit_price", "close_rate",
                    "exit_type", "exit_reason", "price_diff_bp", "ret_net", "profit_ratio",
                    "fee_diff", "funding_diff", "ret_diff"]
            print(show.sort_values("abs_ret_diff", ascending=False)[cols].head(15).to_string())


if __name__ == "__main__":
    main()
