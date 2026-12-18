"""对齐结果验收闸门：检查 summary_all_schemes.json 是否满足逐笔一致。

通过标准（全部方案）：
- n_matched == n_qlib == n_freqtrade，无单边多出/缺失交易
- 入场价、平仓日、平仓原因 100% 一致
- 平仓价最大偏差 < 0.01 bp（仅浮点精度）
- 单笔收益最大偏差 < 0.001（来自手续费/资金费口径差异）
- 复利终值相对偏差 < 1%
退出码 0=PASS，1=FAIL。
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SUMMARY = ROOT / "user_data/btc_dynamic_sell/alignment/summary_all_schemes.json"


def main():
    rows = json.loads(SUMMARY.read_text(encoding="utf-8"))
    ok = True
    for r in rows:
        checks = {
            "count": r["n_matched"] == r["n_qlib"] == r["n_freqtrade"]
            and r["n_only_qlib"] == 0 and r["n_only_freqtrade"] == 0,
            "entry_price": r["entry_price_match"] == r["n_matched"],
            "exit_date": r["exit_date_match"] == r["n_matched"],
            "exit_reason": r["exit_reason_match"] == r["n_matched"],
            "exit_price_bp": r["exit_price_max_abs_diff_bp"] < 0.01,
            "ret_diff": r["ret_max_abs_diff"] < 0.001,
            "compound": abs(r["freqtrade_compound"] / r["qlib_compound"] - 1) < 0.01,
        }
        passed = all(checks.values())
        ok &= passed
        bad = [k for k, v in checks.items() if not v]
        print(f"{r['scheme']:12s} {'PASS' if passed else 'FAIL'} "
              f"matched={r['n_matched']}/{r['n_qlib']} compound={r['freqtrade_compound']:.4f}"
              + (f" failed={bad}" if bad else ""))
    print("ALL PASS" if ok else "SOME FAILED")
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
