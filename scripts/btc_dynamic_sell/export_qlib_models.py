"""从 qlib 项目导出全部 8 个滚动方案、151 折、多空两侧的模型与标准化参数到 freqtrade。

做法：只读复用 qlib 已产出且经 s15/s12 验证的每折入选特征顺序（strategy_features.csv）
与每折 alpha / best_iter / threshold（strategy_folds.csv），按 qlib 相同代码重新训练最终
LightGBM（与 s16_export_freqtrade.train_side 完全相同的标准化/截尾/早停），并逐折校验
重训得到的 best_iter 与 threshold 是否与 qlib 参考一致。

运行（使用 qlib 的虚拟环境，因为需要 lightgbm/qlib 依赖）：
    E:/git/qlib/.venv/Scripts/python.exe scripts/btc_dynamic_sell/export_qlib_models.py
可选参数：
    --qlib-root E:/git/qlib
    --out user_data/models/btc_dynamic_sell_btc
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

FREQTRADE_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_QLIB_ROOT = Path("E:/git/qlib")


def normalize_lf_file(path: Path) -> None:
    """LightGBM 文本模型统一写成 LF，保证跨平台 sha256 一致。"""
    data = path.read_bytes().replace(b"\r\n", b"\n")
    path.write_bytes(data)


def sha256(path: Path) -> str:
    # 与运行时校验保持一致：按 LF 规范化后计算哈希
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--qlib-root", default=str(DEFAULT_QLIB_ROOT))
    ap.add_argument("--out", default=str(FREQTRADE_ROOT / "user_data/models/btc_dynamic_sell_btc"))
    ap.add_argument("--ref-dir", default=str(FREQTRADE_ROOT / "user_data/data_qlib/features"))
    args = ap.parse_args()

    qlib_root = Path(args.qlib_root).resolve()
    out_root = Path(args.out).resolve()
    ref_dir = Path(args.ref_dir).resolve()

    sys.path.insert(0, str(qlib_root / "user" / "dynamic_sell_btc"))
    from src.common import load_params  # noqa: E402
    from src.s12_rolling_single import SCHEMES, build_splits  # noqa: E402
    from src.s15_strategy_fixed50_avg2030 import (  # noqa: E402
        _part, load_canonical_params, load_inputs, threshold_fixed_quantile,
    )
    from src.s9_walk_forward import fit_model, normalize_features  # noqa: E402

    params = load_canonical_params()
    data = load_inputs(params)
    dates, x_all, trades_all, lp = data["dates"], data["x_all"], data["trades"], data["lp"]
    freq = params["freq"]
    start = pd.Timestamp(params["segments"]["train"][0])
    test_years = params.get("walk_forward", {}).get("test_years", [2021, 2022, 2023, 2024, 2025, 2026])

    ref_features = pd.read_csv(ref_dir / "strategy_features.csv")
    ref_folds = pd.read_csv(ref_dir / "strategy_folds.csv")

    out_root.mkdir(parents=True, exist_ok=True)
    schemes_out = {}
    verify_rows = []
    (out_root / "schemes").mkdir(exist_ok=True)

    for scheme in SCHEMES:
        splits = build_splits(scheme, test_years, freq, start, params["segments"])
        folds_meta = []
        for split in splits:
            fold = str(split["fold"])
            fold_dir_name = fold.replace("-", "_")
            fold_entry = {
                "fold": fold,
                "train_start": str(split["train_start"]), "train_end": str(split["train_end"]),
                "valid_start": str(split["valid_start"]), "valid_end": str(split["valid_end"]),
                "test_start": str(split["test_start"]), "test_end": str(split["test_end"]),
                "sides": {},
            }
            in_train = (dates >= split["train_start"]) & (dates <= split["train_end"])
            in_valid = (dates >= split["valid_start"]) & (dates <= split["valid_end"])
            for sd, ps in (("long", lp), ("short", params)):
                key = (ref_features["scheme"] == scheme) & (ref_features["fold"].astype(str) == fold) & (
                    ref_features["side"] == sd)
                chosen = ref_features.loc[key, "feature"].astype(str).tolist()
                if not chosen:
                    raise RuntimeError(f"缺少特征参考：{scheme}/{fold}/{sd}")
                rk = (ref_folds["scheme"] == scheme) & (ref_folds["fold"].astype(str) == fold) & (
                    ref_folds["side"] == sd)
                if rk.sum() != 1:
                    raise RuntimeError(f"缺少 fold 参考：{scheme}/{fold}/{sd}")
                rrow = ref_folds[rk].iloc[0]
                alpha = float(rrow["alpha"])
                ref_best_iter = int(rrow["best_iter"])
                ref_threshold = float(rrow["threshold"])

                trades_side = trades_all[sd]
                mp = ps["model"]
                y_sel = trades_side["LABEL0"].reindex(dates)
                exit_date = trades_side["exit_date"].reindex(dates)
                ret_net = trades_side["ret_net"].reindex(dates)
                hold_days = trades_side["hold_days"].reindex(dates)
                ok_label = ret_net.notna()
                y_l0 = (ret_net / np.power(hold_days, alpha)).reindex(dates)
                tr_mask = in_train & ok_label & (exit_date <= split["train_end"]) & y_l0.notna()
                va_mask = in_valid & ok_label & y_l0.notna()

                raw_tr = x_all.loc[in_train, chosen].to_numpy(dtype=float)
                med = np.nanmedian(raw_tr, axis=0)
                mad = np.nanmedian(np.abs(raw_tr - med), axis=0) + 1e-7
                scale = mad * 1.4826
                x_norm = pd.DataFrame(
                    normalize_features(raw_tr, x_all[chosen].to_numpy(dtype=float)),
                    index=x_all.index, columns=chosen)
                x = x_norm[chosen].to_numpy(dtype=float)
                lo, hi = y_l0[tr_mask].quantile(0.01), y_l0[tr_mask].quantile(0.99)
                y_clip = y_l0.clip(lo, hi)
                booster = fit_model(x[tr_mask], y_clip[tr_mask].to_numpy(),
                                    x[va_mask], y_clip[va_mask].to_numpy(), mp)
                best_iter = int(booster.best_iteration) or int(mp["num_boost_round"])
                pred_va = booster.predict(x[va_mask], num_iteration=best_iter)
                pva = _part(pred_va, va_mask, dates, trades_side)
                thr = float(threshold_fixed_quantile(pva["score"], 0.5))
                valid_rank_ic = float(pd.Series(pred_va).corr(
                    pd.Series(y_l0[va_mask].to_numpy()), method="spearman"))

                d = out_root / "schemes" / scheme / fold_dir_name / sd
                d.mkdir(parents=True, exist_ok=True)
                model_file = d / "model.txt"
                booster.save_model(str(model_file))
                normalize_lf_file(model_file)
                (d / "feature_list.json").write_text(json.dumps({
                    "side": sd, "features": chosen,
                    "groups": {f: "unknown" for f in chosen},
                }, ensure_ascii=False, indent=2), encoding="utf-8")
                # 补全分组
                fg = ref_features.loc[key, ["feature", "group"]].set_index("feature")["group"].to_dict()
                (d / "feature_list.json").write_text(json.dumps({
                    "side": sd, "features": chosen,
                    "groups": {f: fg.get(f, "unknown") for f in chosen},
                    "order": "模型输入顺序，按此顺序取列、标准化后喂给 LightGBM",
                }, ensure_ascii=False, indent=2), encoding="utf-8")
                (d / "scaler.json").write_text(json.dumps({
                    "side": sd,
                    "method": "RobustZScoreNorm: (x - median) / (MAD * 1.4826), clip [-3, 3]",
                    "eps": 1e-7, "clip": [-3.0, 3.0],
                    "median": {f: float(v) for f, v in zip(chosen, med)},
                    "scale": {f: float(v) for f, v in zip(chosen, scale)},
                }, ensure_ascii=False, indent=2), encoding="utf-8")

                di = {
                    "scheme": scheme, "fold": fold, "side": sd,
                    "alpha": alpha, "best_iter": best_iter,
                    "ref_best_iter": ref_best_iter,
                    "threshold": thr, "ref_threshold": ref_threshold,
                    "n_features": len(chosen),
                    "n_train": int(tr_mask.sum()), "n_valid": int(va_mask.sum()),
                    "valid_rank_ic": valid_rank_ic,
                    "train_start": str(split["train_start"]), "train_end": str(split["train_end"]),
                    "valid_start": str(split["valid_start"]), "valid_end": str(split["valid_end"]),
                    "test_start": str(split["test_start"]), "test_end": str(split["test_end"]),
                    "model_file": "model.txt",
                    "feature_list_file": "feature_list.json",
                    "scaler_file": "scaler.json",
                    "sha256": {"model.txt": sha256(model_file)},
                }
                (d / "meta.json").write_text(json.dumps(di, ensure_ascii=False, indent=2),
                                             encoding="utf-8")
                fold_entry["sides"][sd] = {
                    "dir": str(d.relative_to(out_root)).replace("\\", "/"),
                    "alpha": alpha, "best_iter": best_iter, "threshold": thr,
                    "n_features": len(chosen),
                    "test_start": str(split["test_start"]), "test_end": str(split["test_end"]),
                }
                verify_rows.append(di)

            folds_meta.append(fold_entry)
        # 按测试窗口起点排序
        folds_meta.sort(key=lambda x: (x["test_start"], x["fold"]))
        schemes_out[scheme] = {"folds": folds_meta}
        print(f"[export] {scheme}: {len(folds_meta)} 折完成", flush=True)

    # live 指针：annual 2026 折（与 s16 最新导出同口径）
    live_entry = None
    for fe in schemes_out.get("annual", {}).get("folds", []):
        if fe["fold"] == "2026":
            live_entry = {"scheme": "annual", **fe}
            break
    registry = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "qlib_root": str(qlib_root),
        "symbol": params["symbol"],
        "freq": params["freq"],
        "live": live_entry,
        "schemes": schemes_out,
    }
    (out_root / "registry.json").write_text(json.dumps(registry, ensure_ascii=False, indent=2),
                                            encoding="utf-8")

    dfv = pd.DataFrame(verify_rows)
    dfv["best_iter_match"] = dfv["best_iter"] == dfv["ref_best_iter"]
    dfv["threshold_abs_diff"] = (dfv["threshold"] - dfv["ref_threshold"]).abs()
    dfv.to_csv(out_root / "export_verify.csv", index=False, encoding="utf-8-sig")

    # 复制 qlib s16 原始最新导出作为来源备份
    s16_src = qlib_root / ".qlib" / "freqtrade_export" / "fold2026_20261209_202612181310_9b4f12a6"
    if s16_src.exists():
        dst = out_root / "qlib_s16_fold2026_20261209"
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(s16_src, dst)

    lines = [
        f"导出 {len(dfv)} 个模型（{len(schemes_out)} 方案 / {sum(len(v['folds']) for v in schemes_out.values())} 折）",
        f"best_iter 与 qlib 参考一致：{int(dfv['best_iter_match'].sum())}/{len(dfv)}",
        f"threshold 最大绝对差：{dfv['threshold_abs_diff'].max():.3e}",
        f"threshold 差 > 1e-10 的个数：{int((dfv['threshold_abs_diff'] > 1e-10).sum())}",
    ]
    if not dfv["best_iter_match"].all():
        lines.append("不一致行：\n" + dfv.loc[~dfv["best_iter_match"],
                     ["scheme", "fold", "side", "best_iter", "ref_best_iter"]].to_string(index=False))
    report = "\n".join(lines)
    (out_root / "export_verify.txt").write_text(report + "\n", encoding="utf-8")
    print(report)


if __name__ == "__main__":
    main()
