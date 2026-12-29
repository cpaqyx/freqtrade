"""导入 qlib 2026-12-28 导出的 buffer10 推荐模型到 freqtrade 模型库，并更新 registry.live。

推荐映射（见 qlib reports/2026-12-28_各币种推荐策略与模型路径.md）：
    BTC  annual/2026       -> user_data/models/btc_dynamic_sell_btc
    ETH  quarter_v6/2026-Q4 -> user_data/models/other_dynamic_sell_eth
    BNB  annual/2026       -> user_data/models/other_dynamic_sell_bnb
    SOL  quarter_v6/2026-Q4 -> user_data/models/other_dynamic_sell_sol

输入为 qlib s16 --buffer 10 的新导出目录（每个方案一份手指针 JSON + 目录内
meta.json / model_{long,short}.txt / feature_list_{long,short}.json /
scaler_{long,short}.json）。

脚本会：
1. 逐文件核对 qlib meta.json 的 files_sha256（LF 规范化）；
2. 转换为 freqtrade 既有的逐方向目录布局：
   schemas/<scheme>/<fold_dir>/<side>/{model.txt,feature_list.json,scaler.json,meta.json}
3. 把该折写入 registry.schemes，并把 registry.live 指向推荐方案；
4. 写入 buffer10 窗口（test_start 为 buffer_end + 1 天）与版本信息。

用法：
    python scripts/import_qlib_buf10_models.py --qlib-root E:/git/qlib
    python scripts/import_qlib_buf10_models.py --qlib-root E:/git/qlib --dry-run
    python scripts/import_qlib_buf10_models.py --verify-only
"""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

TARGETS: dict[str, dict[str, str]] = {
    "btc": {
        "store": "user_data/models/btc_dynamic_sell_btc",
        "scheme": "annual",
        "pointer": ".qlib/freqtrade_export/latest_annual_buf10.json",
        "style": "btc",
    },
    "eth": {
        "store": "user_data/models/other_dynamic_sell_eth",
        "scheme": "quarter_v6",
        "pointer": ".qlib/other/eth/freqtrade_export/latest_quarter_v6_buf10.json",
        "style": "other",
    },
    "bnb": {
        "store": "user_data/models/other_dynamic_sell_bnb",
        "scheme": "annual",
        "pointer": ".qlib/other/bnb/freqtrade_export/latest_annual_buf10.json",
        "style": "other",
    },
    "sol": {
        "store": "user_data/models/other_dynamic_sell_sol",
        "scheme": "quarter_v6",
        "pointer": ".qlib/other/sol/freqtrade_export/latest_quarter_v6_buf10.json",
        "style": "other",
    },
}

# 已废弃/不再作为实盘候选的方案（保留磁盘文件，但不再暴露在 registry.schemes）
OBSOLETE_SCHEMES: dict[str, list[str]] = {
    "bnb": ["month"],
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


def _check_qmeta(coin: str, src_dir: Path, meta: dict[str, Any], expected_scheme: str) -> None:
    scheme = meta.get("scheme") or (meta.get("split") or {}).get("scheme")
    if scheme != expected_scheme:
        raise RuntimeError(f"{coin}: 导出方案 {scheme} != 目标方案 {expected_scheme} ({src_dir})")
    split = meta.get("split") or {}
    if not split.get("fold"):
        raise RuntimeError(f"{coin}: meta.json 缺少 split.fold")
    if int(meta.get("buffer_days") or 0) != 10:
        raise RuntimeError(f"{coin}: 不是 buffer10 导出（buffer_days={meta.get('buffer_days')}）")
    if str(split.get("test_start", ""))[:10] <= str(split.get("valid_end", ""))[:10]:
        raise RuntimeError(f"{coin}: buffer10 测试起点未后移: {split}")
    files_sha = meta.get("files_sha256") or {}
    if not files_sha:
        raise RuntimeError(f"{coin}: meta.json 缺少 files_sha256")
    for fn, want in files_sha.items():
        p = src_dir / fn
        if not p.exists():
            raise FileNotFoundError(f"{coin}: 缺少导出文件 {p}")
        # qlib 导出在 Windows 上通常为 CRLF，files_sha256 按导出原始字节计算；
        # 入库时统一转换为 LF，并另行记录 LF 版本的 sha256 供运行时校验。
        got = hashlib.sha256(p.read_bytes()).hexdigest()
        if got.lower() != str(want).lower():
            raise ValueError(f"{coin}: sha256 不一致 {fn}: qlib={want} 本地={got}")
    for side in ("long", "short"):
        sm = (meta.get("sides") or {}).get(side) or {}
        for key in ("model_file", "feature_list_file", "scaler_file", "alpha", "best_iter", "threshold"):
            if key not in sm:
                raise RuntimeError(f"{coin}/{side}: meta.json side 缺少 {key}")
        for key in ("model_file", "feature_list_file", "scaler_file"):
            fn = str(sm[key])
            if fn not in files_sha:
                raise RuntimeError(f"{coin}/{side}: {fn} 未列入 files_sha256")
            if not (src_dir / fn).exists():
                raise FileNotFoundError(f"{coin}/{side}: 缺少文件 {fn}")


def _build_fold_entry(coin: str, scheme: str, meta: dict[str, Any]) -> dict[str, Any]:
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
            "n_features": int(sm.get("n_features") or 0),
            "test_start": str(split["test_start"]),
            "test_end": str(split["test_end"]),
        }
    entry = {
        "fold": fold,
        "version": str(meta.get("version") or ""),
        "train_start": str(split["train_start"]),
        "train_end": str(split["train_end"]),
        "valid_start": str(split["valid_start"]),
        "valid_end": str(split["valid_end"]),
        "buffer_end": str(split.get("buffer_end") or meta.get("buffer_end") or ""),
        "buffer_days": int(meta.get("buffer_days") or 0),
        "test_start": str(split["test_start"]),
        "test_end": str(split["test_end"]),
        "sides": sides,
    }
    return entry


def _side_meta(scheme: str, fold: str, side: str, meta: dict[str, Any],
               model_sha: str, fl_sha: str, sc_sha: str, src_rel: str) -> dict[str, Any]:
    split = meta["split"]
    sm = meta["sides"][side]
    return {
        "scheme": scheme,
        "fold": fold,
        "side": side,
        "symbol": meta.get("symbol"),
        "version": meta.get("version"),
        "git_commit": meta.get("git_commit"),
        "generated_at": meta.get("generated_at"),
        "data_last_date": meta.get("data_last_date"),
        "buffer_days": int(meta.get("buffer_days") or 0),
        "buffer_end": split.get("buffer_end") or meta.get("buffer_end"),
        "valid_rule": meta.get("valid_rule"),
        "threshold_rule": meta.get("threshold_rule"),
        "alpha": float(sm["alpha"]),
        "best_iter": int(sm["best_iter"]),
        "threshold": float(sm["threshold"]),
        "n_features": len(_load_features_from_meta(meta, side)),
        "n_train": sm.get("n_train"),
        "n_valid": sm.get("n_valid"),
        "valid_rank_ic": sm.get("valid_rank_ic"),
        "train_start": str(split["train_start"]),
        "train_end": str(split["train_end"]),
        "valid_start": str(split["valid_start"]),
        "valid_end": str(split["valid_end"]),
        "test_start": str(split["test_start"]),
        "test_end": str(split["test_end"]),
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


def _load_features_from_meta(meta: dict[str, Any], side: str) -> list[str]:
    sm = meta["sides"][side]
    return list(sm.get("features") or [])


def _update_registry(registry: dict[str, Any], coin: str, scheme: str,
                     fold_entry: dict[str, Any], style: str) -> str:
    old_live = registry.get("live") or {}
    old_desc = f"{old_live.get('scheme')}/{old_live.get('fold')}"

    registry["live"] = {"scheme": scheme, **fold_entry}

    scheme_rec = registry.setdefault("schemes", {}).setdefault(scheme, {"folds": []})
    folds = [f for f in scheme_rec.get("folds", []) if str(f.get("fold")) != str(fold_entry["fold"])]
    folds.append(fold_entry)
    folds.sort(key=lambda x: (str(x.get("test_start") or ""), str(x.get("fold") or "")))
    scheme_rec["folds"] = folds

    for obs in OBSOLETE_SCHEMES.get(coin, []):
        registry.get("schemes", {}).pop(obs, None)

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
    scheme = tgt["scheme"]
    style = tgt["style"]

    src_dir, meta = _resolve_export(qlib_root, tgt["pointer"])
    _check_qmeta(coin, src_dir, meta, scheme)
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

    fold_entry = _build_fold_entry(coin, scheme, meta)

    for side in ("long", "short"):
        sm = meta["sides"][side]
        model_src = src_dir / str(sm["model_file"])
        fl_src = src_dir / str(sm["feature_list_file"])
        sc_src = src_dir / str(sm["scaler_file"])
        model_bytes = _lf_bytes(model_src)
        fl_bytes = _lf_bytes(fl_src)
        sc_bytes = _lf_bytes(sc_src)
        model_sha = _sha256_lf(model_bytes)
        fl_sha = _sha256_lf(fl_bytes)
        sc_sha = _sha256_lf(sc_bytes)

        # 用实际特征清单长度覆盖元数据中的 n_features
        fl_data = json.loads(fl_bytes.decode("utf-8-sig"))
        feats = list(fl_data.get("features") or [])
        if len(feats) != int(sm["n_features"]):
            raise RuntimeError(f"{coin}/{side}: 特征数与 meta 不一致 ({len(feats)} != {sm['n_features']})")
        fold_entry["sides"][side]["n_features"] = len(feats)

        side_meta = _side_meta(scheme, fold, side, meta, model_sha, fl_sha, sc_sha, src_rel)
        dst = store / "schemes" / scheme / fold_dir / side

        if not dry_run:
            dst.mkdir(parents=True, exist_ok=True)
            (dst / "model.txt").write_bytes(model_bytes)
            (dst / "feature_list.json").write_bytes(fl_bytes)
            (dst / "scaler.json").write_bytes(sc_bytes)
            _dump_json(dst / "meta.json", side_meta)

    old_live = _update_registry(registry, coin, scheme, fold_entry, style)
    if not dry_run:
        _dump_json(registry_path, registry)

    return {
        "coin": coin,
        "store": str(store.relative_to(ROOT)).replace("\\", "/"),
        "scheme": scheme,
        "fold": fold,
        "version": meta.get("version"),
        "old_live": old_live,
        "new_live": f"{scheme}/{fold}",
        "test_start": split["test_start"],
        "test_end": split["test_end"],
        "buffer_end": split.get("buffer_end"),
        "sides": {
            sd: {
                "n_features": fold_entry["sides"][sd]["n_features"],
                "alpha": fold_entry["sides"][sd]["alpha"],
                "best_iter": fold_entry["sides"][sd]["best_iter"],
                "threshold": fold_entry["sides"][sd]["threshold"],
                "dir": fold_entry["sides"][sd]["dir"],
            }
            for sd in ("long", "short")
        },
    }


def verify_coin(coin: str) -> dict[str, Any]:
    """仅基于本地模型库校验推荐模型是否已按 buffer10 导入且可加载。"""
    import sys

    sys.path.insert(0, str(ROOT))
    from user_data.btc_dynamic_sell.models import ModelStore as BtcStore
    from user_data.other_dynamic_sell.models import ModelStore as OtherStore

    tgt = TARGETS[coin]
    store_root = ROOT / tgt["store"]
    store_cls = BtcStore if tgt["style"] == "btc" else OtherStore
    store = store_cls(store_root)
    live = store.live_entry
    if live.get("scheme") != tgt["scheme"]:
        raise AssertionError(f"{coin}: live.scheme={live.get('scheme')} != {tgt['scheme']}")
    if not live.get("buffer_days"):
        raise AssertionError(f"{coin}: live 缺少 buffer_days")

    result: dict[str, Any] = {
        "coin": coin,
        "scheme": live.get("scheme"),
        "fold": live.get("fold"),
        "test_start": live.get("test_start"),
        "test_end": live.get("test_end"),
        "buffer_end": live.get("buffer_end"),
        "sides": {},
    }
    for side in ("long", "short"):
        smeta = live["sides"][side]
        m = store.get_side_model(smeta["dir"], side)
        if abs(m.threshold - float(smeta["threshold"])) > 1e-12:
            raise AssertionError(f"{coin}/{side}: threshold 不一致")
        result["sides"][side] = {
            "dir": smeta["dir"],
            "n_features": len(m.features),
            "alpha": m.alpha,
            "best_iter": m.best_iter,
            "threshold": m.threshold,
            "model_sha256": _sha256_lf((store_root / smeta["dir"] / "model.txt").read_bytes()),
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
            f"version={info['version']} test={info['test_start'][:10]}~{info['test_end'][:10]}"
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
