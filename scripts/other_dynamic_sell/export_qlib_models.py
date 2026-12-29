"""把 qlib 已导出的多币种模型转换为 freqtrade OtherDynamicSell 标准模型目录。

输入（qlib 项目预导出产物，每个币种每个方案两个目录/或兼容旧版无 scheme 字段）：
    <qlib-root>/.qlib/other/<coin>/freqtrade_export/<version>/
        meta.json
        model_long.txt / model_short.txt
        feature_list_long.json / feature_list_short.json
        scaler_long.json / scaler_short.json

输出：
    user_data/models/other_dynamic_sell_<coin>/
        registry.json
        schemes/<scheme>/<fold_dir>/{long,short}/{model.txt,feature_list.json,scaler.json,meta.json}

默认导出 ETH/SOL/BNB：
- ETH 主推 quarter_v6/2026-Q4，备选 annual/2026
- SOL 主推 quarter_v6/2026-Q4，备选 annual/2026
- BNB 主推 annual/2026（2026-12-28 buffer10 推荐；旧 month/2026-12 已废弃）

用法：
    python scripts/other_dynamic_sell/export_qlib_models.py \
        --qlib-root E:/git/qlib --coins eth,sol,bnb
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from datetime import datetime
from pathlib import Path

FREQTRADE_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_QLIB_ROOT = Path("E:/git/qlib")
DEFAULT_LIVE = {"eth": "quarter_v6", "sol": "quarter_v6", "bnb": "annual"}
DEFAULT_SCHEMES = ["annual", "quarter_v6"]


def _lf_bytes(path: Path) -> bytes:
    return path.read_bytes().replace(b"\r\n", b"\n")


def _write_lf(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.replace(b"\r\n", b"\n"))


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _parse_live_map(raw: str | None) -> dict[str, str]:
    if not raw:
        return dict(DEFAULT_LIVE)
    out: dict[str, str] = {}
    for part in raw.split(","):
        if "=" not in part:
            continue
        coin, scheme = part.split("=", 1)
        out[coin.strip().lower()] = scheme.strip()
    return out


def _collect_exports(export_root: Path) -> dict[str, dict]:
    """按方案挑选最新导出版本：{scheme: (dir, meta)}。"""
    found: dict[str, tuple[str, Path, dict]] = {}
    if not export_root.exists():
        return {}
    for d in sorted(export_root.iterdir()):
        meta_path = d / "meta.json"
        if not d.is_dir() or not meta_path.exists():
            continue
        meta = _load_json(meta_path)
        split = meta.get("split") or {}
        scheme = meta.get("scheme") or split.get("scheme")
        if not scheme:
            continue
        stamp = str(meta.get("generated_at") or "") + "|" + str(meta.get("version") or d.name)
        prev = found.get(str(scheme))
        if prev is None or stamp > prev[0]:
            found[str(scheme)] = (stamp, d, meta)
    return {k: (v[1], v[2]) for k, v in found.items()}


def export_coin(qlib_root: Path, coin: str, live_scheme: str,
                out_parent: Path, schemes_wanted: list[str]) -> dict:
    coin = coin.lower()
    src_root = qlib_root / ".qlib" / "other" / coin / "freqtrade_export"
    exports = _collect_exports(src_root)
    if not exports:
        raise RuntimeError(f"未找到 {coin} 的 qlib 导出目录: {src_root}")

    out_root = out_parent / f"other_dynamic_sell_{coin}"
    if out_root.exists():
        shutil.rmtree(out_root)
    (out_root / "schemes").mkdir(parents=True, exist_ok=True)

    schemes_out: dict[str, dict] = {}
    summary: list[str] = []
    for scheme in schemes_wanted:
        if scheme not in exports:
            continue
        src_dir, qmeta = exports[scheme]
        split = qmeta.get("split") or {}
        fold = str(split.get("fold") or "")
        fold_dir_name = fold.replace("-", "_")
        if not fold:
            raise RuntimeError(f"{coin}/{scheme} 缺少 fold: {src_dir}")
        fold_entry: dict = {
            "fold": fold,
            "train_start": str(split.get("train_start") or ""),
            "train_end": str(split.get("train_end") or ""),
            "valid_start": str(split.get("valid_start") or ""),
            "valid_end": str(split.get("valid_end") or ""),
            "test_start": str(split.get("test_start") or ""),
            "test_end": str(split.get("test_end") or ""),
            "sides": {},
        }
        for side in ("long", "short"):
            side_meta = dict((qmeta.get("sides") or {}).get(side) or {})
            model_src = src_dir / f"model_{side}.txt"
            fl_src = src_dir / f"feature_list_{side}.json"
            sc_src = src_dir / f"scaler_{side}.json"
            for need in (model_src, fl_src, sc_src):
                if not need.exists():
                    raise RuntimeError(f"{coin}/{scheme}/{side} 缺少导出文件: {need}")
            rel_dir = f"schemes/{scheme}/{fold_dir_name}/{side}"
            dst = out_root / rel_dir
            dst.mkdir(parents=True, exist_ok=True)
            model_bytes = _lf_bytes(model_src)
            _write_lf(dst / "model.txt", model_bytes)
            _write_lf(dst / "feature_list.json", _lf_bytes(fl_src))
            _write_lf(dst / "scaler.json", _lf_bytes(sc_src))
            fl_data = _load_json(fl_src)
            sc_data = _load_json(sc_src)
            n_features = len(fl_data.get("features") or [])
            di = {
                "scheme": scheme,
                "fold": fold,
                "side": side,
                "symbol": qmeta.get("symbol") or f"{coin.upper()}USDT",
                "alpha": float(side_meta.get("alpha")),
                "best_iter": int(side_meta.get("best_iter")),
                "threshold": float(side_meta.get("threshold")),
                "n_features": n_features,
                "n_train": side_meta.get("n_train"),
                "n_valid": side_meta.get("n_valid"),
                "valid_rank_ic": side_meta.get("valid_rank_ic"),
                "train_start": fold_entry["train_start"],
                "train_end": fold_entry["train_end"],
                "valid_start": fold_entry["valid_start"],
                "valid_end": fold_entry["valid_end"],
                "test_start": fold_entry["test_start"],
                "test_end": fold_entry["test_end"],
                "model_file": "model.txt",
                "feature_list_file": "feature_list.json",
                "scaler_file": "scaler.json",
                "sha256": {"model.txt": hashlib.sha256(model_bytes).hexdigest()},
                "source_version": qmeta.get("version"),
                "source_git_commit": qmeta.get("git_commit"),
                "source_dir": str(src_dir),
            }
            (dst / "meta.json").write_text(
                json.dumps(di, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
            )
            fold_entry["sides"][side] = {
                "dir": rel_dir,
                "alpha": di["alpha"],
                "best_iter": di["best_iter"],
                "threshold": di["threshold"],
                "n_features": n_features,
                "test_start": fold_entry["test_start"],
                "test_end": fold_entry["test_end"],
            }
        schemes_out[scheme] = {"folds": [fold_entry]}
        summary.append(
            f"{coin}/{scheme}/{fold}: long={fold_entry['sides']['long']['n_features']}feat "
            f"short={fold_entry['sides']['short']['n_features']}feat "
            f"test={fold_entry['test_start'][:10]}~{fold_entry['test_end'][:10]}"
        )

    if not schemes_out:
        raise RuntimeError(f"{coin} 没有可导出的方案（候选 {schemes_wanted}）")
    if live_scheme not in schemes_out:
        raise RuntimeError(
            f"{coin} 主推方案 {live_scheme} 不存在，可用: {sorted(schemes_out)}"
        )

    def _entry(scheme: str) -> dict:
        folds = schemes_out[scheme]["folds"]
        fe = sorted(folds, key=lambda x: (str(x["test_end"]), str(x["fold"])))[-1]
        return {"scheme": scheme, **fe}

    live_entry = _entry(live_scheme)
    alternates = []
    for scheme in sorted(schemes_out):
        for fe in schemes_out[scheme]["folds"]:
            if scheme == live_scheme and fe["fold"] == live_entry["fold"]:
                continue
            alternates.append({
                "scheme": scheme,
                "fold": fe["fold"],
                "test_start": fe["test_start"],
                "test_end": fe["test_end"],
                "n_features": {
                    sd: fe["sides"][sd]["n_features"] for sd in ("long", "short")
                },
            })
    registry = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "coin": coin,
        "symbol": str(live_entry and (qmeta.get("symbol") or f"{coin.upper()}USDT")),
        "live": live_entry,
        "alternates": alternates,
        "schemes": schemes_out,
    }
    (out_root / "registry.json").write_text(
        json.dumps(registry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    print(f"[export] {coin}: live={live_scheme} -> {out_root}")
    for line in summary:
        print(f"  - {line}")
    return {"coin": coin, "live": live_scheme, "out": str(out_root), "schemes": sorted(schemes_out)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--qlib-root", default=str(DEFAULT_QLIB_ROOT))
    ap.add_argument("--coins", default="eth,sol,bnb")
    ap.add_argument("--live-schemes", default=None,
                    help="如 eth=quarter_v6,sol=quarter_v6,bnb=annual")
    ap.add_argument("--schemes", default=",".join(DEFAULT_SCHEMES))
    ap.add_argument("--out-parent", default=str(FREQTRADE_ROOT / "user_data/models"))
    args = ap.parse_args()

    qlib_root = Path(args.qlib_root).resolve()
    out_parent = Path(args.out_parent).resolve()
    live_map = _parse_live_map(args.live_schemes)
    schemes_wanted = [x.strip() for x in args.schemes.split(",") if x.strip()]
    coins = [x.strip().lower() for x in args.coins.split(",") if x.strip()]
    for coin in coins:
        export_coin(qlib_root, coin, live_map.get(coin, "annual"), out_parent, schemes_wanted)


if __name__ == "__main__":
    main()
