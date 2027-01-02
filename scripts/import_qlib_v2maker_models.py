"""导入 qlib 2027-01-02 导出的 Maker v2（合约版方案 B）模型到 freqtrade 模型库。

映射（以 qlib `.qlib/freqtrade_export_v2/latest_v2_<coin>.json` 当前指向为准）：
    BTC -> user_data/models/btc_dynamic_sell_btc   scheme=v2maker_quarter_v6
    ETH -> user_data/models/other_dynamic_sell_eth scheme=v2maker_quarter_v6
    BNB -> user_data/models/other_dynamic_sell_bnb scheme=v2maker_quarter
    SOL -> user_data/models/other_dynamic_sell_sol scheme=v2maker_quarter_v6

独立 scheme 目录保存，不覆盖旧的 quarter_v6/2026_Q4、annual/2026 等模型。
导入后：
- registry.schemes.<v2scheme>.folds 追加该折（含执行口径 d_pct / stop_variant /
  stop_params / rules / threshold_q / label_base 等，供策略读取）；
- registry.live 指向新方案，实盘有效期 test_start/test_end = 2027-01-01 ~ 2027-03-31
  （qlib 原始测窗保留在 qlib_test_start/qlib_test_end）。

用法：
    .venv/Scripts/python.exe scripts/import_qlib_v2maker_models.py --qlib-root E:/git/qlib
    .venv/Scripts/python.exe scripts/import_qlib_v2maker_models.py --qlib-root E:/git/qlib --dry-run
    .venv/Scripts/python.exe scripts/import_qlib_v2maker_models.py --verify-only
"""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

LIVE_START = "2027-01-01 00:00:00"
LIVE_END = "2027-03-31 23:59:59"

TARGETS: dict[str, dict[str, str]] = {
    "btc": {
        "store": "user_data/models/btc_dynamic_sell_btc",
        "pointer": ".qlib/freqtrade_export_v2/latest_v2_btc.json",
        "style": "btc",
    },
    "eth": {
        "store": "user_data/models/other_dynamic_sell_eth",
        "pointer": ".qlib/freqtrade_export_v2/latest_v2_eth.json",
        "style": "other",
    },
    "bnb": {
        "store": "user_data/models/other_dynamic_sell_bnb",
        "pointer": ".qlib/freqtrade_export_v2/latest_v2_bnb.json",
        "style": "other",
    },
    "sol": {
        "store": "user_data/models/other_dynamic_sell_sol",
        "pointer": ".qlib/freqtrade_export_v2/latest_v2_sol.json",
        "style": "other",
    },
}


def _lf_bytes(path: Path) -> bytes:
    return path.read_bytes().replace(b"\r\n", b"\n")


def _sha256_lf(data: bytes) -> str:
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _dump_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _v2_scheme(meta: dict[str, Any]) -> str:
    src = str(meta.get("scheme") or "").strip()
    if not src:
        raise RuntimeError("meta.json 缺少 scheme")
    return f"v2maker_{src}"


def _resolve_export(qlib_root: Path, pointer: str) -> tuple[Path, dict[str, Any]]:
    ptr_path = qlib_root / pointer
    if not ptr_path.exists():
        raise FileNotFoundError(f"qlib 指针不存在: {ptr_path}")
    ptr = _load_json(ptr_path)
    rel = str(ptr.get("path") or "")
    if not rel:
        raise RuntimeError(f"指针缺少 path 字段: {ptr_path}")
    src_dir = Path(rel)
    if not src_dir.is_absolute():
        src_dir = qlib_root / src_dir
    meta_path = src_dir / "meta.json"
    if not meta_path.exists():
        raise FileNotFoundError(f"导出目录缺少 meta.json: {meta_path}")
    return src_dir, _load_json(meta_path)


def _check_qmeta(coin: str, src_dir: Path, meta: dict[str, Any]) -> None:
    if str(meta.get("caliber") or "") != "maker_v2":
        raise RuntimeError(f"{coin}: caliber={meta.get('caliber')} != maker_v2 ({src_dir})")
    if str(meta.get("plan") or "") != "B":
        raise RuntimeError(f"{coin}: plan={meta.get('plan')} != B")
    if str(meta.get("market") or "") != "binance_usdt_m_perpetual":
        raise RuntimeError(f"{coin}: market={meta.get('market')} 非合约口径")
    if int(meta.get("buffer_days") or 0) != 10:
        raise RuntimeError(f"{coin}: 不是 buffer10 导出（buffer_days={meta.get('buffer_days')}）")
    split = meta.get("split") or {}
    if not split.get("fold"):
        raise RuntimeError(f"{coin}: meta.json 缺少 split.fold")
    if meta.get("d_pct") is None:
        raise RuntimeError(f"{coin}: meta.json 缺少 d_pct")
    if not meta.get("stop_variant"):
        raise RuntimeError(f"{coin}: meta.json 缺少 stop_variant")
    if not isinstance(meta.get("stop_params"), dict):
        raise RuntimeError(f"{coin}: meta.json 缺少 stop_params")
    files_sha = meta.get("files_sha256") or {}
    if not files_sha:
        raise RuntimeError(f"{coin}: meta.json 缺少 files_sha256")
    for fn, want in files_sha.items():
        p = src_dir / fn
        if not p.exists():
            raise FileNotFoundError(f"{coin}: 缺少导出文件 {p}")
        got = hashlib.sha256(p.read_bytes()).hexdigest()
        if got.lower() != str(want).lower():
            raise ValueError(f"{coin}: sha256 不一致 {fn}: qlib={want} 本地={got}")
    for side in ("long", "short"):
        sm = (meta.get("sides") or {}).get(side) or {}
        for key in ("model_file", "feature_list_file", "scaler_file", "alpha", "best_iter",
                    "threshold", "n_features"):
            if key not in sm:
                raise RuntimeError(f"{coin}/{side}: meta.json side 缺少 {key}")
        for key in ("model_file", "feature_list_file", "scaler_file"):
            fn = str(sm[key])
            if fn not in files_sha:
                raise RuntimeError(f"{coin}/{side}: {fn} 未列入 files_sha256")
            if not (src_dir / fn).exists():
                raise FileNotFoundError(f"{coin}/{side}: 缺少文件 {fn}")


def _side_meta(scheme: str, fold: str, side: str, meta: dict[str, Any], src_rel: str,
               model_sha: str, fl_sha: str, sc_sha: str, n_features: int) -> dict[str, Any]:
    split = meta["split"]
    sm = meta["sides"][side]
    return {
        "scheme": scheme,
        "source_scheme": meta.get("scheme"),
        "fold": fold,
        "side": side,
        "symbol": meta.get("symbol"),
        "coin": meta.get("coin"),
        "version": meta.get("version"),
        "git_commit": meta.get("git_commit"),
        "generated_at": meta.get("generated_at"),
        "caliber": meta.get("caliber"),
        "plan": meta.get("plan"),
        "market": meta.get("market"),
        "d_pct": float(meta["d_pct"]),
        "stop_variant": meta.get("stop_variant"),
        "stop_rule": meta.get("stop_rule"),
        "stop_params": meta.get("stop_params") or {},
        "rules": meta.get("rules") or {},
        "rule_layer": meta.get("rule_layer"),
        "threshold_q": meta.get("threshold_q"),
        "label_base": meta.get("label_base") or {},
        "execution": meta.get("execution") or {},
        "data_last_date": meta.get("data_last_date"),
        "buffer_days": int(meta.get("buffer_days") or 0),
        "buffer_end": split.get("buffer_end") or meta.get("buffer_end"),
        "test_start_effective": meta.get("test_start_effective"),
        "valid_rule": meta.get("valid_rule"),
        "threshold_rule": meta.get("threshold_rule"),
        "alpha": float(sm["alpha"]),
        "best_iter": int(sm["best_iter"]),
        "threshold": float(sm["threshold"]),
        "n_features": int(n_features),
        "n_train": sm.get("n_train"),
        "n_valid": sm.get("n_valid"),
        "valid_rank_ic": sm.get("valid_rank_ic"),
        "test_rank_ic": sm.get("test_rank_ic"),
        "train_start": str(split["train_start"]),
        "train_end": str(split["train_end"]),
        "valid_start": str(split["valid_start"]),
        "valid_end": str(split["valid_end"]),
        "test_start": LIVE_START,
        "test_end": LIVE_END,
        "qlib_test_start": str(split["test_start"]),
        "qlib_test_end": str(split["test_end"]),
        "model_file": "model.txt",
        "feature_list_file": "feature_list.json",
        "scaler_file": "scaler.json",
        "sha256": {"model.txt": model_sha},
        "files_sha256": {
            "model.txt": model_sha,
            "feature_list.json": fl_sha,
            "scaler.json": sc_sha,
        },
        "source_files_sha256": meta.get("files_sha256") or {},
        "source_version": meta.get("version"),
        "source_git_commit": meta.get("git_commit"),
        "source_export_dir": src_rel,
    }


def _build_fold_entry(scheme: str, meta: dict[str, Any],
                      n_features: dict[str, int]) -> dict[str, Any]:
    split = meta["split"]
    fold = str(split["fold"])
    fold_dir = fold.replace("-", "_")
    sides: dict[str, Any] = {}
    for side in ("long", "short"):
        sm = meta["sides"][side]
        sides[side] = {
            "dir": f"schemes/{scheme}/{fold_dir}/{side}",
            "alpha": float(sm["alpha"]),
            "best_iter": int(sm["best_iter"]),
            "threshold": float(sm["threshold"]),
            "n_features": int(n_features[side]),
            "test_start": LIVE_START,
            "test_end": LIVE_END,
        }
    return {
        "fold": fold,
        "version": str(meta.get("version") or ""),
        "source_scheme": meta.get("scheme"),
        "caliber": meta.get("caliber"),
        "plan": meta.get("plan"),
        "market": meta.get("market"),
        "data_source": meta.get("data_source"),
        "d_pct": float(meta["d_pct"]),
        "stop_variant": meta.get("stop_variant"),
        "stop_rule": meta.get("stop_rule"),
        "stop_params": meta.get("stop_params") or {},
        "rules": meta.get("rules") or {},
        "rule_layer": meta.get("rule_layer"),
        "threshold_q": meta.get("threshold_q"),
        "label_base": meta.get("label_base") or {},
        "execution": meta.get("execution") or {},
        "caliber_note": meta.get("caliber_note"),
        "train_start": str(split["train_start"]),
        "train_end": str(split["train_end"]),
        "valid_start": str(split["valid_start"]),
        "valid_end": str(split["valid_end"]),
        "buffer_end": str(split.get("buffer_end") or meta.get("buffer_end") or ""),
        "buffer_days": int(meta.get("buffer_days") or 0),
        "test_start": LIVE_START,
        "test_end": LIVE_END,
        "qlib_test_start": str(split["test_start"]),
        "qlib_test_end": str(split["test_end"]),
        "test_start_effective": meta.get("test_start_effective"),
        "data_last_date": meta.get("data_last_date"),
        "sides": sides,
    }


def _update_registry(registry: dict[str, Any], scheme: str, fold_entry: dict[str, Any],
                     style: str) -> str:
    old_live = registry.get("live") or {}
    old_desc = f"{old_live.get('scheme')}/{old_live.get('fold')}"

    registry["live"] = {"scheme": scheme, **fold_entry}

    scheme_rec = registry.setdefault("schemes", {}).setdefault(scheme, {"folds": []})
    folds = [f for f in scheme_rec.get("folds", []) if str(f.get("fold")) != str(fold_entry["fold"])]
    folds.append(fold_entry)
    folds.sort(key=lambda x: (str(x.get("test_start") or ""), str(x.get("fold") or "")))
    scheme_rec["folds"] = folds

    if style == "other":
        alternates = []
        for sc in sorted(registry.get("schemes", {})):
            for fe in registry["schemes"][sc].get("folds", []):
                if sc == scheme and str(fe.get("fold")) == str(fold_entry["fold"]):
                    continue
                alternates.append({
                    "scheme": sc,
                    "fold": fe.get("fold"),
                    "test_start": fe.get("test_start"),
                    "test_end": fe.get("test_end"),
                    "n_features": {
                        sd: ((fe.get("sides") or {}).get(sd) or {}).get("n_features")
                        for sd in ("long", "short")
                    },
                })
        registry["alternates"] = alternates

    registry["model_version"] = fold_entry.get("version")
    registry["buffer_days"] = fold_entry.get("buffer_days")
    registry["generated_at"] = datetime.now().isoformat(timespec="seconds")
    return old_desc


def import_coin(coin: str, qlib_root: Path, dry_run: bool = False) -> dict[str, Any]:
    tgt = TARGETS[coin]
    store = ROOT / tgt["store"]
    style = tgt["style"]

    src_dir, meta = _resolve_export(qlib_root, tgt["pointer"])
    _check_qmeta(coin, src_dir, meta)
    scheme = _v2_scheme(meta)
    split = meta["split"]
    fold = str(split["fold"])
    fold_dir = fold.replace("-", "_")
    try:
        src_rel = str(src_dir.relative_to(qlib_root)).replace("\\", "/")
    except ValueError:
        src_rel = str(src_dir)

    registry_path = store / "registry.json"
    if not registry_path.exists():
        raise FileNotFoundError(f"{coin}: registry 不存在: {registry_path}")
    registry = _load_json(registry_path)

    n_features: dict[str, int] = {}
    payloads: dict[str, tuple[bytes, bytes, bytes, dict[str, Any], str, str, str]] = {}
    for side in ("long", "short"):
        sm = meta["sides"][side]
        model_bytes = _lf_bytes(src_dir / str(sm["model_file"]))
        fl_bytes = _lf_bytes(src_dir / str(sm["feature_list_file"]))
        sc_bytes = _lf_bytes(src_dir / str(sm["scaler_file"]))
        model_sha = _sha256_lf(model_bytes)
        fl_sha = _sha256_lf(fl_bytes)
        sc_sha = _sha256_lf(sc_bytes)
        fl_data = json.loads(fl_bytes.decode("utf-8-sig"))
        feats = list(fl_data.get("features") or [])
        if len(feats) != int(sm["n_features"]):
            raise RuntimeError(
                f"{coin}/{side}: 特征数与 meta 不一致 ({len(feats)} != {sm['n_features']})")
        n_features[side] = len(feats)
        payloads[side] = (model_bytes, fl_bytes, sc_bytes, meta, model_sha, fl_sha, sc_sha)

    fold_entry = _build_fold_entry(scheme, meta, n_features)
    for side in ("long", "short"):
        model_bytes, fl_bytes, sc_bytes, _, model_sha, fl_sha, sc_sha = payloads[side]
        side_meta = _side_meta(
            scheme, fold, side, meta, src_rel, model_sha, fl_sha, sc_sha, n_features[side])
        dst = store / "schemes" / scheme / fold_dir / side
        if not dry_run:
            dst.mkdir(parents=True, exist_ok=True)
            (dst / "model.txt").write_bytes(model_bytes)
            (dst / "feature_list.json").write_bytes(fl_bytes)
            (dst / "scaler.json").write_bytes(sc_bytes)
            _dump_json(dst / "meta.json", side_meta)

    old_live = _update_registry(registry, scheme, fold_entry, style)
    if not dry_run:
        _dump_json(registry_path, registry)

    return {
        "coin": coin,
        "store": str(store.relative_to(ROOT)).replace("\\", "/"),
        "scheme": scheme,
        "fold": fold,
        "version": meta.get("version"),
        "d_pct": meta.get("d_pct"),
        "stop_variant": meta.get("stop_variant"),
        "old_live": old_live,
        "new_live": f"{scheme}/{fold}",
        "test_start": LIVE_START,
        "test_end": LIVE_END,
        "qlib_test_start": str(split["test_start"]),
        "qlib_test_end": str(split["test_end"]),
        "sides": {
            sd: {
                "n_features": n_features[sd],
                "alpha": fold_entry["sides"][sd]["alpha"],
                "best_iter": fold_entry["sides"][sd]["best_iter"],
                "threshold": fold_entry["sides"][sd]["threshold"],
                "dir": fold_entry["sides"][sd]["dir"],
            }
            for sd in ("long", "short")
        },
    }


def verify_coin(coin: str) -> dict[str, Any]:
    import sys

    sys.path.insert(0, str(ROOT))
    from user_data.btc_dynamic_sell.models import ModelStore as BtcStore
    from user_data.other_dynamic_sell.models import ModelStore as OtherStore

    tgt = TARGETS[coin]
    store_root = ROOT / tgt["store"]
    store_cls = BtcStore if tgt["style"] == "btc" else OtherStore
    store = store_cls(store_root)
    live = store.live_entry
    scheme = str(live.get("scheme") or "")
    if not scheme.startswith("v2maker_"):
        raise AssertionError(f"{coin}: live.scheme={scheme} 不是 v2maker 方案")
    if not live.get("stop_variant") or live.get("d_pct") is None:
        raise AssertionError(f"{coin}: live 缺少 stop_variant/d_pct")
    if str(live.get("test_start")) != LIVE_START or str(live.get("test_end")) != LIVE_END:
        raise AssertionError(f"{coin}: live 有效期不符: {live.get('test_start')}~{live.get('test_end')}")

    result: dict[str, Any] = {
        "coin": coin,
        "scheme": scheme,
        "fold": live.get("fold"),
        "version": live.get("version"),
        "d_pct": live.get("d_pct"),
        "stop_variant": live.get("stop_variant"),
        "rules": live.get("rules"),
        "test_start": live.get("test_start"),
        "test_end": live.get("test_end"),
        "sides": {},
    }
    for side in ("long", "short"):
        smeta = live["sides"][side]
        m = store.get_side_model(smeta["dir"], side)
        if abs(m.threshold - float(smeta["threshold"])) > 1e-12:
            raise AssertionError(f"{coin}/{side}: threshold 不一致")
        if len(m.features) != int(smeta["n_features"]):
            raise AssertionError(f"{coin}/{side}: 特征数不一致")
        side_dir = store_root / smeta["dir"]
        for fn, want in (smeta.get("files_sha256") or {}).items():
            got = _sha256_lf((side_dir / fn).read_bytes())
            if got.lower() != str(want).lower():
                raise AssertionError(f"{coin}/{side}: {fn} sha256 不一致")
        result["sides"][side] = {
            "dir": smeta["dir"],
            "n_features": len(m.features),
            "alpha": m.alpha,
            "best_iter": m.best_iter,
            "threshold": m.threshold,
            "model_sha256": _sha256_lf((side_dir / "model.txt").read_bytes()),
        }
    return result


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--qlib-root", default="E:/git/qlib")
    ap.add_argument("--coins", default="btc,eth,bnb,sol")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--verify-only", action="store_true")
    args = ap.parse_args()

    coins = [c.strip().lower() for c in args.coins.split(",") if c.strip()]
    for coin in coins:
        if coin not in TARGETS:
            raise SystemExit(f"未知币种: {coin}")

    if args.verify_only:
        for coin in coins:
            print(json.dumps(verify_coin(coin), ensure_ascii=False, indent=2))
        print("VERIFY OK")
        return 0

    qlib_root = Path(args.qlib_root).resolve()
    for coin in coins:
        info = import_coin(coin, qlib_root, dry_run=args.dry_run)
        tag = "[dry-run]" if args.dry_run else "[import]"
        print(
            f"{tag} {coin}: live {info['old_live']} -> {info['new_live']} "
            f"version={info['version']} d={info['d_pct']}% stop={info['stop_variant']} "
            f"live={info['test_start'][:10]}~{info['test_end'][:10]} "
            f"qlib_test={info['qlib_test_start'][:10]}~{info['qlib_test_end'][:10]}"
        )
        for sd, sm in info["sides"].items():
            print(
                f"        {sd}: {sm['dir']} nfeat={sm['n_features']} alpha={sm['alpha']} "
                f"iter={sm['best_iter']} thr={sm['threshold']:.10f}"
            )
    if not args.dry_run:
        for coin in coins:
            verify_coin(coin)
        print("IMPORT + VERIFY OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
