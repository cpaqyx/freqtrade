"""变动止损/label 参数后的端到端（重算 label -> 重训滚动折 -> 重回测）参数评估脚本。

背景：
- qlib 的 LABEL0 = ret_net / hold_days^alpha 由 s4_labels.py 的动态止损规则逐日模拟得到；
  改动 ma_period / ma_buffer / initial_stop_pct / ratchet_step / trail_pct 等会改变所有
  交易日的 label 分布，必须重新筛选特征、选 alpha、早停、选门槛并重训每折模型，不能
  只改 freqtrade 的止损参数或复用旧模型分数（旧 what-if 结论有严重选择偏差）。
- 本脚本复用 qlib 的 s15/s12 全部训练与评估函数，对每个候选配置：
    1) 用 s4_labels.simulate 重算多空 label（按 s4 的 %.10g CSV 往返，保证与 qlib 一致）；
    2) 按指定滚动方案（默认 annual 6 折 × 多空）逐折重训；
    3) 用生产规则 fixed_50 + avg(20,30) + 单边择向 1x 评估测试段；
    4) 输出总收益/夏普/回撤/笔数/分年度/搜索期与留出期收益等指标。
- 支持多进程并行不同候选配置，结果逐条落盘、可断点续跑。

运行环境（需要 qlib 的 lightgbm/qlib 依赖）：
    E:/git/qlib/.venv/Scripts/python.exe scripts/btc_dynamic_sell/optimize_label_params.py \
        --combos-file user_data/btc_dynamic_sell/param_optimization/combos_screen.json \
        --schemes annual --workers 6 --threads 1

参数覆盖键（overrides）：
    ma_period, ma_buffer, initial_stop_pct, ratchet_step, trail_pct,
    alpha (同时设置 alpha_candidates=[alpha]), alpha_fixed (强制固定 alpha),
    fee_entry, fee_exit_stop, fee_exit_close, funding_enabled,
    alpha_candidates (list)
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import tempfile
import time
import traceback
import uuid
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np
import pandas as pd

FREQTRADE_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_QLIB_ROOT = Path(os.environ.get("QLIB_ROOT", r"E:/git/qlib"))
DEFAULT_OUT = FREQTRADE_ROOT / "user_data/btc_dynamic_sell/param_optimization"
LABEL_KEYS = {
    "ma_period", "ma_buffer", "initial_stop_pct", "ratchet_step", "trail_pct",
    "alpha", "alpha_fixed", "alpha_candidates",
    "fee_entry", "fee_exit_stop", "fee_exit_close", "funding_enabled",
}

_W = {}


# --------------------------------------------------------------------------- helpers
def _add_paths(qlib_root: Path) -> None:
    user_dir = str(qlib_root / "user" / "dynamic_sell_btc")
    root = str(qlib_root)
    for p in (root, user_dir):
        if p not in sys.path:
            sys.path.insert(0, p)


def init_worker(qlib_root: str, threads: int) -> None:
    """每个工作进程只加载一次行情、特征、资金费与基础参数。"""
    _add_paths(Path(qlib_root).resolve())
    from src.common import load_ohlcv, load_params, p
    from src.s4_labels import funding_rates
    from src.s11_dual_side import long_params_from

    params = load_params()
    lp = long_params_from(params)
    ohlcv = load_ohlcv(params)
    talib = pd.read_csv(p(params["data"]["talib_dir"]) / "talib_selected_btcusdt.csv",
                        index_col=0, parse_dates=True)
    crypto = pd.read_csv(p(params["data"]["crypto_dir"]) / "crypto_features_btcusdt.csv",
                         index_col=0, parse_dates=True)
    fd = pd.read_csv(p(params["data"]["funding_csv"]), dtype={"date": str})
    fr = funding_rates(ohlcv, fd, params["freq"])
    _W.clear()
    _W.update({
        "qlib_root": str(Path(qlib_root).resolve()),
        "params": params,
        "lp": lp,
        "ohlcv": ohlcv,
        "talib": talib,
        "crypto": crypto,
        "fr": fr,
        "threads": int(threads),
    })


def default_combo_name(overrides: dict) -> str:
    if not overrides:
        return "base"
    return "_".join(f"{k}={overrides[k]}" for k in sorted(overrides))


def label_overrides(overrides: dict, side_name: str) -> dict:
    bad = set(overrides) - LABEL_KEYS
    if bad:
        raise ValueError(f"不支持的覆盖参数: {sorted(bad)}；可选: {sorted(LABEL_KEYS)}")
    return dict(overrides)


def make_trades(cfg: dict, tag: str, workdir: Path | None = None) -> pd.DataFrame:
    """按 s4 口径生成交易表，并做与 qlib 相同的 float_format=%.10g CSV 往返（内存中）。"""
    import io
    from src.s4_labels import label_from, simulate
    out = simulate(_W["ohlcv"], cfg, _W["fr"])
    out["LABEL0"] = label_from(out["ret_net"], out["hold_days"], cfg["alpha"])
    for a in cfg["alpha_candidates"]:
        out[f"LABEL_a{a}"] = label_from(out["ret_net"], out["hold_days"], a)
    buf = io.StringIO()
    out.reset_index().to_csv(buf, index=False, float_format="%.10g")
    t = pd.read_csv(io.StringIO(buf.getvalue()), index_col=0, parse_dates=True)
    t["entry_date"] = pd.to_datetime(t["entry_date"])
    t["exit_date"] = pd.to_datetime(t["exit_date"])
    return t


def _period_return(eq: pd.Series, start, end) -> float:
    if len(eq) == 0:
        return float("nan")
    ts = pd.to_datetime(eq.index)
    start = pd.Timestamp(start)
    end = pd.Timestamp(end)
    before = eq[ts < start]
    sub = eq[(ts >= start) & (ts <= end)]
    if len(sub) == 0:
        return float("nan")
    base = float(before.iloc[-1]) if len(before) else 1.0
    return float(sub.iloc[-1]) / base - 1.0


def run_combo(task: dict) -> dict:
    """工作进程入口：对一个参数组合重算 label、重训并评估。"""
    try:
        return _run_combo(task)
    except Exception as exc:  # 返回错误信息，主进程落盘
        return {
            "name": task.get("name"),
            "overrides": task.get("overrides", {}),
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc()[-3000:],
        }


def _run_combo(task: dict) -> dict:
    from src.common import benchmark_label, load_params, p
    from src.s12_rolling_single import build_splits
    from src.s15_strategy_fixed50_avg2030 import (
        LOOKBACKS, THRESHOLD_Q, apply_rule, evaluate_signals, threshold_fixed_quantile,
        train_fold_side, trend_table,
    )
    from src.s11_dual_side import yearly_return

    name = task["name"]
    ov = task.get("overrides", {})
    schemes = task.get("schemes", ["annual"])
    test_years = [int(x) for x in task.get("years", [2021, 2022, 2023, 2024, 2025, 2026])]

    base_params, base_lp = _W["params"], _W["lp"]
    params_s = copy.deepcopy(base_params)
    params_l = copy.deepcopy(base_lp)
    for ps, sd in ((params_s, "short"), (params_l, "long")):
        ps["label"]["side"] = sd
        ps["model"]["num_threads"] = int(_W["threads"])
        for k, v in label_overrides(ov, sd).items():
            if k == "alpha_fixed":
                ps["label"]["alpha"] = float(v)
                ps["label"]["alpha_candidates"] = [float(v)]
            elif k == "alpha":
                ps["label"]["alpha"] = float(v)
            elif k == "alpha_candidates":
                ps["label"]["alpha_candidates"] = [float(x) for x in v]
            else:
                ps["label"][k] = v

    t_start = time.time()
    t_long = make_trades(params_l["label"], "long", task["tmp_dir"])
    t_short = make_trades(params_s["label"], "short", task["tmp_dir"])
    sim_sec = round(time.time() - t_start, 3)

    ohlcv = _W["ohlcv"]
    talib, crypto = _W["talib"], _W["crypto"]
    end = min(ohlcv.index[-1],
              t_long.index[t_long["exit_date"].notna()].max(),
              t_short.index[t_short["exit_date"].notna()].max())
    dates = ohlcv.index[ohlcv.index <= end]
    x_all = pd.concat([talib, crypto], axis=1).reindex(dates)
    trades = {"long": t_long.reindex(dates), "short": t_short.reindex(dates)}
    trend = trend_table(ohlcv, LOOKBACKS)
    scfg = load_params().get("signal") or {}
    if str(scfg.get("threshold", "")) != "fixed_50" or list(scfg.get("trend_lookbacks", [])) != list(LOOKBACKS):
        print(f"[warn] params.signal={scfg} 与脚本固定规则 fixed_50 + avg{LOOKBACKS} 不同；"
              f"本脚本按 s15 生产规则评估", flush=True)

    # label 统计（多空合并）
    def _side_stats(t, sd):
        v = t[t["ret_net"].notna()]
        return {
            f"{sd}_n_days": int(len(v)),
            f"{sd}_mean_ret_net": float(v["ret_net"].mean()),
            f"{sd}_mean_hold": float(v["hold_days"].mean()),
            f"{sd}_win_rate": float((v["ret_net"] > 0).mean()),
            f"{sd}_entry_day_stop": float((v["exit_type"] == "entry_day_stop").mean()),
            f"{sd}_stop": float((v["exit_type"] == "stop").mean()),
        }

    lbl_stats = {**_side_stats(t_long, "long"), **_side_stats(t_short, "short")}

    rows = []
    fold_rows = []
    for scheme in schemes:
        start = pd.Timestamp(base_params["segments"]["train"][0])
        splits = build_splits(scheme, test_years, base_params["freq"], start,
                              base_params["segments"])
        sig_frames = []
        for split in splits:
            for side_name, ps in (("long", params_l), ("short", params_s)):
                res = train_fold_side(ps, x_all, dates, split, trades[side_name])
                if res is None:
                    continue
                info, pva, pte, _frows = res
                thr = threshold_fixed_quantile(pva["score"], THRESHOLD_Q)
                info["valid_rule"] = "fixed_50"
                info["threshold"] = thr
                if np.isfinite(thr):
                    pte2 = apply_rule(pte, trend, side_name, thr, LOOKBACKS)
                    dts = pd.to_datetime(pte2["date"])
                    pte2 = pte2[(dts >= split["test_start"]) & (dts <= split["test_end"])
                                & (pd.to_datetime(pte2["exit_date"]) <= end)].copy()
                    if len(pte2):
                        sig_frames.append(pte2)
                fold_rows.append(info)
        sig = pd.concat(sig_frames, ignore_index=True) if sig_frames else pd.DataFrame(
            columns=["date", "score", "threshold", "side", "ret_net", "hold_days",
                     "entry_date", "exit_date", "entry_price", "exit_price", "exit_type"])
        first_year = int(str(splits[0]["test_start"])[:4])
        idx_start = pd.Timestamp(f"{first_year}-01-01")
        row, brow, sel, eq = evaluate_signals(
            scheme, sig, dates, end, ohlcv, idx_start, bench=benchmark_label(base_params))
        yr = yearly_return(eq)
        out = {k: v for k, v in row.items()}
        out.update({
            "name": name,
            "overrides": json.dumps(ov, ensure_ascii=False, sort_keys=True),
            "scheme": scheme,
            "sim_seconds": sim_sec,
            "n_folds": len(fold_rows),
            "valid_rank_ic_mean": float(np.nanmean([r["valid_rank_ic"] for r in fold_rows]))
            if fold_rows else np.nan,
            "test_rank_ic_mean": float(np.nanmean([r["test_rank_ic"] for r in fold_rows]))
            if fold_rows else np.nan,
            "best_iter_median": float(np.nanmedian([r["best_iter"] for r in fold_rows]))
            if fold_rows else np.nan,
            "alpha_fixed_fraction": float(np.mean([r["alpha"] == 0.5 for r in fold_rows]))
            if fold_rows else np.nan,
            "total_seconds": round(time.time() - t_start, 1),
        })
        for y in (2021, 2022, 2023, 2024, 2025, 2026):
            out[f"yr{y}"] = float(yr.get(str(y), np.nan))
        out["ret_2021_2023"] = _period_return(eq, "2021-01-01", "2023-12-31")
        out["ret_2024_2026"] = _period_return(eq, "2024-01-01", "2026-12-31")
        out["ret_2025_2026"] = _period_return(eq, "2025-01-01", "2026-12-31")
        out.update(lbl_stats)
        rows.append(out)
        print(f"[{name}] {scheme}: trades={out['n_trades']} total={out['total_ret']*100:.1f}% "
              f"sharpe={out['sharpe']:.2f} mdd={out['max_drawdown']*100:.1f}% "
              f"2021-23={out['ret_2021_2023']*100:.1f}% 2024-26={out['ret_2024_2026']*100:.1f}% "
              f"({round(time.time()-t_start,1)}s)", flush=True)
    return {"name": name, "overrides": ov, "rows": rows}


# --------------------------------------------------------------------------- main
def load_combos(path: str | None, inline: str | None) -> list[dict]:
    if inline:
        raw = json.loads(inline)
        if isinstance(raw, dict):
            raw = raw.get("combos", raw)
        if isinstance(raw, list):
            return raw
        raise SystemExit("--overrides-json 需要单个对象，例如 {\"ratchet_step\":0.03}")
    if not path:
        return [{"name": "base", "overrides": {}}]
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("combos", data)
    combos = []
    for i, item in enumerate(data if isinstance(data, list) else [data]):
        if isinstance(item, dict) and "overrides" in item:
            ov = item["overrides"]
            nm = item.get("name") or default_combo_name(ov)
        else:
            ov = item
            nm = default_combo_name(ov)
        combos.append({"name": str(nm), "overrides": ov})
    return combos


def main():
    ap = argparse.ArgumentParser(description="qlib 止损/label 参数端到端优化（重算标签+重训）")
    ap.add_argument("--qlib-root", default=str(DEFAULT_QLIB_ROOT))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--combos-file", default="")
    ap.add_argument("--overrides-json", default="")
    ap.add_argument("--name", default="")
    ap.add_argument("--schemes", default="annual")
    ap.add_argument("--years", default="")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--threads", type=int, default=1)
    ap.add_argument("--resume", action="store_true", default=True)
    ap.add_argument("--no-resume", dest="resume", action="store_false")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = out_dir / "_tmp"
    tmp_dir.mkdir(exist_ok=True)

    if args.overrides_json:
        ov = json.loads(args.overrides_json)
        combos = [{"name": args.name or default_combo_name(ov), "overrides": ov}]
    else:
        combos = load_combos(args.combos_file, None)
    if args.name and len(combos) == 1:
        combos[0]["name"] = args.name

    schemes = [s.strip() for s in args.schemes.split(",") if s.strip()]
    if args.years:
        years = [int(x) for x in args.years.split(",") if x.strip()]
    else:
        from importlib import import_module
        # 年份默认 2021~2026
        years = [2021, 2022, 2023, 2024, 2025, 2026]

    results_csv = out_dir / "results.csv"
    existing = pd.read_csv(results_csv) if results_csv.exists() else pd.DataFrame()
    done = set(existing["name"].astype(str)) if len(existing) and "name" in existing.columns else set()
    # 同名组合但方案不同：按 name+scheme 判断已完成
    done_keys = set(zip(existing.get("name", pd.Series(dtype=str)).astype(str),
                        existing.get("scheme", pd.Series(dtype=str)).astype(str))) if len(existing) else set()
    pending = []
    for c in combos:
        if args.resume and all((str(c["name"]), s) in done_keys for s in schemes):
            print(f"[skip] {c['name']} 已完成", flush=True)
            continue
        pending.append(c)
    if args.dry_run:
        for c in pending:
            print(f"{c['name']}: {c['overrides']}")
        print(f"共 {len(pending)} 个待评估组合 × schemes={schemes}")
        return

    if not pending:
        print("没有待评估组合（可用 --no-resume 强制重跑）")
        return

    print(f"评估 {len(pending)} 个组合，schemes={schemes} years={years} "
          f"workers={args.workers} threads={args.threads}", flush=True)
    t0 = time.time()
    tasks = []
    for c in pending:
        for scheme in schemes:
            if args.resume and (str(c["name"]), str(scheme)) in done_keys:
                continue
            tasks.append({"name": c["name"], "overrides": c["overrides"], "schemes": [scheme],
                          "years": years, "tmp_dir": str(tmp_dir)})

    all_rows, errors = [], []
    if args.workers <= 1:
        init_worker(args.qlib_root, args.threads)
        for task in tasks:
            res = run_combo(task)
            if "error" in res:
                errors.append(res)
            else:
                all_rows.extend(res["rows"])
    else:
        with ProcessPoolExecutor(max_workers=args.workers, initializer=init_worker,
                                 initargs=(args.qlib_root, args.threads)) as ex:
            futs = {ex.submit(run_combo, t): t for t in tasks}
            for fut in as_completed(futs):
                task = futs[fut]
                try:
                    res = fut.result()
                except Exception as exc:
                    res = {"name": task["name"], "overrides": task["overrides"],
                           "error": f"{type(exc).__name__}: {exc}"}
                if "error" in res:
                    errors.append(res)
                    print(f"[ERROR] {res['name']}: {res['error']}", flush=True)
                else:
                    all_rows.extend(res["rows"])
                    if all_rows:
                        df_now = pd.concat([existing, pd.DataFrame(all_rows)], ignore_index=True) \
                            if len(existing) else pd.DataFrame(all_rows)
                        df_now.to_csv(results_csv, index=False, encoding="utf-8-sig")
                    print(f"[done] {res['name']} ({len(all_rows)} rows so far, "
                          f"elapsed={round(time.time()-t0,1)}s)", flush=True)

    if all_rows:
        df = pd.concat([existing, pd.DataFrame(all_rows)], ignore_index=True) if len(existing) \
            else pd.DataFrame(all_rows)
        # 去重：同 name+scheme 保留最后一次
        df = df.drop_duplicates(subset=["name", "scheme"], keep="last")
        df.to_csv(results_csv, index=False, encoding="utf-8-sig")
        print(f"\n结果已保存: {results_csv} ({len(df)} 行)")
    if errors:
        (out_dir / "errors.json").write_text(json.dumps(errors, ensure_ascii=False, indent=2),
                                             encoding="utf-8")
        print(f"失败 {len(errors)} 个，详见 {out_dir / 'errors.json'}")
        sys.exit(1)
    try:
        (out_dir / "_tmp").rmdir()
    except OSError:
        pass
    print(f"总用时 {round(time.time()-t0,1)}s")


if __name__ == "__main__":
    main()
