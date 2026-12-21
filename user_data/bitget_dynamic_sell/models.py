"""qlib 导出 LightGBM 模型加载、标准化与预测（通用多币种）。

registry.json 由 scripts/other_dynamic_sell/export_qlib_models.py 生成：
- live：主推方案/最新折
- schemes[scheme].folds[]：每折 test_start/test_end 与多空模型元数据
- 可通过 ModelStore.entry_for(scheme, fold) 选择其他方案/折（如 backup annual）
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import lightgbm as lgb
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]


class SideModel:
    def __init__(self, model_dir: Path):
        self.dir = Path(model_dir)
        self.meta = json.loads((self.dir / "meta.json").read_text(encoding="utf-8"))
        fl = json.loads((self.dir / "feature_list.json").read_text(encoding="utf-8"))
        self.features: list[str] = list(fl["features"])
        if not self.features:
            raise ValueError(f"模型特征列表为空: {self.dir / 'feature_list.json'}")
        self.groups: dict[str, str] = dict(fl.get("groups", {}))
        sc = json.loads((self.dir / "scaler.json").read_text(encoding="utf-8"))
        self.eps = float(sc.get("eps", 1e-7))
        self.clip = tuple(sc.get("clip", [-3.0, 3.0]))
        self.median = np.array([sc["median"][f] for f in self.features], dtype=float)
        self.scale = np.array([sc["scale"][f] for f in self.features], dtype=float)
        self.best_iter = int(self.meta["best_iter"])
        self.threshold = float(self.meta["threshold"])
        self.alpha = float(self.meta["alpha"])
        model_path = self.dir / self.meta.get("model_file", "model.txt")
        want = (self.meta.get("sha256") or {}).get(model_path.name)
        if want:
            # 按 LF 规范化后计算，避免 Windows(CRLF)/Linux(LF) 检出差异导致误报
            actual = hashlib.sha256(
                model_path.read_bytes().replace(b"\r\n", b"\n")
            ).hexdigest()
            if actual.lower() != str(want).lower():
                raise ValueError(
                    f"模型文件 sha256 校验失败: {model_path} "
                    f"期望={want} 实际={actual}"
                )
        self.booster = lgb.Booster(model_file=str(model_path))

    def predict(self, features_df: pd.DataFrame) -> np.ndarray:
        x = features_df[self.features].to_numpy(dtype=float)
        z = (x - self.median) / self.scale
        z = np.clip(z, self.clip[0], self.clip[1])
        return np.asarray(self.booster.predict(z, num_iteration=self.best_iter), dtype=float)


class ModelStore:
    """按币种模型根目录加载；支持 registry.live 与按方案/折覆盖选择。"""

    def __init__(self, root: str | Path | None = None):
        if not root:
            raise ValueError("ModelStore 需要显式模型根目录（配置 ds_model_root）")
        self.root = Path(root)
        if not self.root.is_absolute():
            self.root = ROOT / self.root
        self.registry = json.loads((self.root / "registry.json").read_text(encoding="utf-8"))
        self._cache: dict[Path, SideModel] = {}

    @property
    def live_entry(self) -> dict[str, Any]:
        return self.registry["live"]

    def scheme_folds(self, scheme: str) -> list[dict[str, Any]]:
        if scheme not in self.registry["schemes"]:
            raise KeyError(f"registry 中无方案 {scheme}")
        return self.registry["schemes"][scheme]["folds"]

    def entry_for(self, scheme: str | None = None,
                  fold: str | None = None) -> dict[str, Any]:
        """选择指定方案/折；两者都为空时返回 registry.live。"""
        if not scheme and not fold:
            return self.live_entry
        eff_scheme = str(scheme or self.live_entry.get("scheme") or "")
        folds = self.scheme_folds(eff_scheme)
        if not folds:
            raise KeyError(f"方案 {eff_scheme} 无可用折")
        if fold:
            want = str(fold)
            for fe in folds:
                if str(fe.get("fold")) == want:
                    return {"scheme": eff_scheme, **fe}
            raise KeyError(f"方案 {eff_scheme} 中无折 {fold}")
        picked = sorted(folds, key=lambda x: (str(x.get("test_end", "")), str(x.get("fold", ""))))[-1]
        return {"scheme": eff_scheme, **picked}

    def get_side_model(self, rel_dir: str, side: str | None = None) -> SideModel:
        d = self.root / rel_dir
        if d not in self._cache:
            self._cache[d] = SideModel(d)
        return self._cache[d]

    def side_meta(self, fold_entry: dict[str, Any], side: str) -> dict[str, Any]:
        return fold_entry["sides"][side]


def fold_for_date(folds: list[dict[str, Any]], date) -> dict[str, Any] | None:
    """按信号日期挑选测试窗口包含该日期的折（scheme 测试窗互不重叠）。"""
    ts = pd.Timestamp(date)
    if ts.tzinfo is not None:
        ts = ts.tz_convert("UTC").tz_localize(None)
    ts = ts.normalize()
    for fe in folds:
        if pd.Timestamp(fe["test_start"]).normalize() <= ts <= pd.Timestamp(fe["test_end"]).normalize():
            return fe
    return None
