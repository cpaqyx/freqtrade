"""Maker v2（合约版方案 B）公共逻辑：执行参数、止损棘轮重放、Binance 永续日线 CSV。

与 qlib `user/dynamic_sell_btc/src/maker_exec.py::simulate_maker` 的止损/棘轮语义逐行一致：
- 初始止损：空 max(MA6*(1+ma_buffer), E*(1+init_dist))；多 min(MA6*(1-ma_buffer), E*(1-init_dist))；
- 持仓期每根已收盘日线：极值更新 -> 浮盈达到 loose_profit 后切换到 loose 参数
  （可选 loose_atr_*_k × ATR14%，ATR% 固定取信号日 T 的值）-> 满足台阶条件时
  stop = extreme*(1+trail_eff)（只收紧），trigger = extreme（无条件更新）；
- 止损位随 EMA 等无关，仅依赖已收盘日线与入场价 E。
"""
from __future__ import annotations

import json
import math
import os
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

BINANCE_FAPI = "https://fapi.binance.com"
CSV_COLUMNS = ["date", "open", "high", "low", "close", "volume"]
ATR_KEYS = (
    "atr_stop_k", "atr_ratchet_k", "atr_trail_k", "entry_guard_atr_k",
    "loose_atr_ratchet_k", "loose_atr_trail_k",
)


# ====================================================================== 配置
@dataclass(frozen=True)
class V2Config:
    """来自 registry fold entry（或 live entry）的 Maker v2 执行口径。"""

    d_pct: float
    stop_variant: str
    stop_params: dict = field(default_factory=dict)
    rules: dict = field(default_factory=dict)
    label_base: dict = field(default_factory=dict)
    scheme: str = ""
    fold: str = ""
    version: str = ""
    threshold_q: float | None = None

    @classmethod
    def from_entry(cls, entry: dict | None) -> "V2Config | None":
        if not entry or not isinstance(entry, dict):
            return None
        if entry.get("caliber") != "maker_v2" and not entry.get("stop_variant"):
            return None
        if entry.get("d_pct") is None or not entry.get("stop_variant"):
            return None
        try:
            return cls(
                d_pct=float(entry["d_pct"]),
                stop_variant=str(entry["stop_variant"]),
                stop_params=dict(entry.get("stop_params") or {}),
                rules=dict(entry.get("rules") or {}),
                label_base=dict(entry.get("label_base") or {}),
                scheme=str(entry.get("scheme") or ""),
                fold=str(entry.get("fold") or ""),
                version=str(entry.get("version") or ""),
                threshold_q=(float(entry["threshold_q"]) if entry.get("threshold_q") is not None else None),
            )
        except (TypeError, ValueError):
            return None

    @property
    def d(self) -> float:
        """入场限价偏差小数（meta d_pct=0.15 表示 0.15%）。"""
        return self.d_pct / 100.0

    @property
    def gate_skip(self) -> bool:
        return "gate_skip" in self.rules

    @property
    def ma_period(self) -> int:
        return int(self.label_base.get("ma_period", 6))

    @property
    def ma_buffer(self) -> float:
        return float(self.label_base.get("ma_buffer", 0.0001))

    @property
    def initial_stop_pct(self) -> float:
        return float(self.label_base.get("initial_stop_pct", 0.04))

    @property
    def ratchet_step(self) -> float:
        return float(self.stop_params.get("ratchet_step", self.label_base.get("ratchet_step", 0.02)))

    @property
    def trail_pct(self) -> float:
        return float(self.stop_params.get("trail_pct", self.label_base.get("trail_pct", 0.01)))

    @property
    def atr_window(self) -> int:
        return int(self.stop_params.get("atr_window", 14))

    @property
    def uses_atr(self) -> bool:
        return any(self.stop_params.get(k) for k in ATR_KEYS)

    @property
    def loose_profit(self) -> float | None:
        lp = self.stop_params.get("loose_profit")
        return float(lp) if lp is not None else None

    @property
    def loose_step(self) -> float:
        return float(self.stop_params.get("loose_ratchet_step", self.ratchet_step))

    @property
    def loose_trail(self) -> float:
        return float(self.stop_params.get("loose_trail_pct", self.trail_pct))


# ====================================================================== 止损/棘轮
def atr_pct_series(high, low, close, window: int = 14) -> np.ndarray:
    """ATR% = mean(TrueRange, window) / close（与 qlib simulate_maker 一致）。"""
    h = np.asarray(high, dtype=float)
    l = np.asarray(low, dtype=float)
    c = np.asarray(close, dtype=float)
    prev = np.concatenate([[np.nan], c[:-1]])
    tr = np.nanmax(
        np.vstack([h - l, np.abs(h - prev), np.abs(l - prev)]),
        axis=0,
    )
    n = len(c)
    out = np.full(n, np.nan)
    w = int(window)
    if w <= 0 or n < w:
        return out
    # 简单滑动均值（窗口内无 NaN；pandas rolling(w).mean 默认 min_periods=w）
    s = pd.Series(tr).rolling(w).mean().to_numpy(dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        out = s / c
    return out


def _is_finite(v) -> bool:
    try:
        return v is not None and math.isfinite(float(v))
    except (TypeError, ValueError):
        return False


def _base_eff(cfg: V2Config, ap: float) -> tuple[float, float, float | None]:
    """返回 (step_eff, trail_eff, guard_stop_pct_or_None)；不含 loose 段。"""
    step = cfg.ratchet_step
    trail = cfg.trail_pct
    sp = cfg.stop_params
    ap_ok = _is_finite(ap)
    if (sp.get("atr_ratchet_k") or sp.get("atr_trail_k")) and ap_ok:
        if sp.get("atr_ratchet_k"):
            step = max(step, float(sp["atr_ratchet_k"]) * float(ap))
        if sp.get("atr_trail_k"):
            trail = max(trail, float(sp["atr_trail_k"]) * float(ap))
        else:
            trail = step * float(sp.get("trail_ratio", 0.5))
    guard_pct = None
    if sp.get("entry_guard_pct") or sp.get("entry_guard_atr_k"):
        gd = float(sp.get("entry_guard_pct") or 0.0)
        if sp.get("entry_guard_atr_k") and ap_ok:
            gd = max(gd, float(sp["entry_guard_atr_k"]) * float(ap))
        guard_pct = gd
    return float(step), float(trail), guard_pct


def initial_stop(ma_t: float | None, entry: float, short: bool, cfg: V2Config,
                 ap: float = float("nan")) -> tuple[float, float]:
    """返回 (S0, init_dist)。ma_t 为 nan 时退化为仅按初始止损%。"""
    init_dist = cfg.initial_stop_pct
    sp = cfg.stop_params
    if sp.get("atr_stop_k") and _is_finite(ap):
        init_dist = max(init_dist, float(sp["atr_stop_k"]) * float(ap))
    E = float(entry)
    ma_ok = _is_finite(ma_t)
    if short:
        base = max(float(ma_t) * (1.0 + cfg.ma_buffer), E * (1.0 + init_dist)) if ma_ok \
            else E * (1.0 + init_dist)
    else:
        base = min(float(ma_t) * (1.0 - cfg.ma_buffer), E * (1.0 - init_dist)) if ma_ok \
            else E * (1.0 - init_dist)
    return float(base), float(init_dist)


def replay_stop_state(close, entries, upto_idx: int, short: bool, cfg: V2Config,
                      entry: float, ma_t: float | None, ap: float = float("nan"),
                      stop0: float | None = None) -> dict:
    """重放 entries..upto_idx（含）的已收盘日线，返回止损状态。

    close: 序列（np.ndarray / list）；entries: 入场日下标（首根参与棘轮更新的 K 线）；
    upto_idx: 最后一根已收盘 K 线下标（< entries 时只返回初始止损）。
    """
    E = float(entry)
    if stop0 is None:
        stop0, _ = initial_stop(ma_t, E, short, cfg, ap=ap)
    stop = float(stop0)
    trigger = E
    extreme = E
    ratchets = 0
    if upto_idx < entries:
        return {"stop": stop, "trigger": trigger, "extreme": extreme,
                "ratchets": 0, "stop0": float(stop0), "active": False}
    step_t, trail_t, _ = _base_eff(cfg, ap)
    sp = cfg.stop_params
    lp = sp.get("loose_profit")
    loose_step = cfg.loose_step
    loose_trail = cfg.loose_trail
    atr_rk = sp.get("loose_atr_ratchet_k")
    atr_tk = sp.get("loose_atr_trail_k")
    ap_ok = _is_finite(ap)
    c_arr = close
    for k in range(int(entries), int(upto_idx) + 1):
        c = float(c_arr[k])
        if not math.isfinite(c):
            continue
        if short:
            if c < extreme:
                extreme = c
            pnl = (E - extreme) / E
            st_eff, tr_eff = step_t, trail_t
            if lp is not None and pnl >= float(lp):
                st_eff, tr_eff = loose_step, loose_trail
                if ap_ok:
                    if atr_rk:
                        st_eff = max(st_eff, float(atr_rk) * float(ap))
                    if atr_tk:
                        tr_eff = max(tr_eff, float(atr_tk) * float(ap))
            if extreme <= trigger * (1.0 - st_eff):
                new_stop = extreme * (1.0 + tr_eff)
                if new_stop < stop:
                    stop = new_stop
                trigger = extreme
                ratchets += 1
        else:
            if c > extreme:
                extreme = c
            pnl = (extreme - E) / E
            st_eff, tr_eff = step_t, trail_t
            if lp is not None and pnl >= float(lp):
                st_eff, tr_eff = loose_step, loose_trail
                if ap_ok:
                    if atr_rk:
                        st_eff = max(st_eff, float(atr_rk) * float(ap))
                    if atr_tk:
                        tr_eff = max(tr_eff, float(atr_tk) * float(ap))
            if extreme >= trigger * (1.0 + st_eff):
                new_stop = extreme * (1.0 - tr_eff)
                if new_stop > stop:
                    stop = new_stop
                trigger = extreme
                ratchets += 1
    return {"stop": float(stop), "trigger": float(trigger), "extreme": float(extreme),
            "ratchets": int(ratchets), "stop0": float(stop0), "active": True}


def target_stop_for_trade(data: dict, trade, cfg: V2Config,
                          upto_idx: int | None = None,
                          session_offset_hours: float = 0.0) -> dict | None:
    """按 trade（入场日/方向/开仓价）与已加载日线计算当前应设的止损状态。

    data 需包含: dates_np(datetime64[ns] 已收盘日线日期), close, ma_stop, atr_pct(可选)。
    upto_idx: 用于棘轮重放的最后一根已收盘 K 线下标；默认取数据末行。
    session_offset_hours: 交易所会话日相对 UTC 的偏移（Binance/Bitget=0，HTX=8），
    用于把 trade.open_date_utc 映射到对应会话日（HTX 会话日 D 从 UTC 16:00(D-1) 开始）。
    """
    dates_np = data.get("dates_np")
    close = data.get("close")
    if dates_np is None or close is None or len(dates_np) == 0:
        return None
    open_ts = pd.Timestamp(trade.open_date_utc)
    if open_ts.tzinfo is not None:
        open_ts = open_ts.tz_convert("UTC").tz_localize(None)
    if session_offset_hours:
        open_ts = open_ts + pd.Timedelta(hours=float(session_offset_hours))
    open_day = np.datetime64(open_ts.normalize().to_datetime64(), "ns")
    t_idx = int(np.searchsorted(dates_np, open_day, side="left")) - 1
    if t_idx < 0:
        return None
    e_idx = int(np.searchsorted(dates_np, open_day, side="left"))
    if upto_idx is None:
        upto = len(dates_np) - 1
    else:
        upto = max(0, min(int(upto_idx), len(dates_np) - 1))
    ma_arr = data.get("ma_stop")
    ma_t = float(ma_arr[t_idx]) if ma_arr is not None and len(ma_arr) > t_idx else float("nan")
    atr_arr = data.get("atr_pct")
    ap = float(atr_arr[t_idx]) if atr_arr is not None and len(atr_arr) > t_idx else float("nan")
    E = float(trade.open_rate)
    short = bool(trade.is_short)
    s0, _ = initial_stop(ma_t, E, short, cfg, ap=ap)
    st = replay_stop_state(close, e_idx, upto, short, cfg, E, ma_t, ap=ap, stop0=s0)
    st["t_idx"] = t_idx
    st["e_idx"] = e_idx
    st["upto_idx"] = upto
    st["ap"] = ap
    st["ma_t"] = ma_t
    return st


def stop_ratio_for_custom_stoploss(target_stop: float, current_rate: float, short: bool,
                                   leverage: float) -> float | None:
    """把绝对目标止损价 S 转为 custom_stoploss 返回值（负值；按杠杆换算距离）。

    adjust_stop_loss 中: 多 new_loss = cur*(1-|v|/lev)，空 new_loss = cur*(1+|v|/lev)。
    若止损已被价格穿越（方向不利）返回 None，保持原止损不变。
    """
    cur = float(current_rate)
    if cur <= 0 or leverage <= 0 or not _is_finite(target_stop):
        return None
    S = float(target_stop)
    if short:
        dist = (S - cur) / cur
    else:
        dist = (cur - S) / cur
    if dist <= 0:
        return None
    return -float(dist) * float(leverage)


# ====================================================================== Binance 永续日线 CSV
def klines_csv_path(data_dir: str | Path, symbol: str) -> Path:
    return Path(data_dir) / f"binance_1d_{str(symbol).upper()}.csv"


def _http_get_json(url: str, params: dict, proxy: str | None = None, timeout: int = 15):
    qs = urllib.parse.urlencode(params)
    req = urllib.request.Request(f"{url}?{qs}", headers={"User-Agent": "freqtrade-ds/1.0"})
    if proxy:
        handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        opener = urllib.request.build_opener(handler)
    else:
        opener = urllib.request.build_opener()
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_klines_1d(symbol: str, start_ms: int | None = None, end_ms: int | None = None,
                    proxy: str | None = None, limit: int = 1500,
                    max_pages: int = 10) -> list[list]:
    """分页拉取 Binance USDT-M 永续日线（仅返回已收盘日线，剔除当日进行中 K 线）。"""
    sym = str(symbol).upper()
    now_ms = int(time.time() * 1000)
    today_ms = int(datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
    end_limit = min(int(end_ms) if end_ms else today_ms, today_ms) - 1
    rows_all: list[list] = []
    cursor = int(start_ms) if start_ms else 0
    for _ in range(max_pages):
        params = {"symbol": sym, "interval": "1d", "limit": int(limit)}
        if cursor:
            params["startTime"] = cursor
        if end_limit:
            params["endTime"] = end_limit
        raw = _http_get_json(f"{BINANCE_FAPI}/fapi/v1/klines", params, proxy=proxy)
        if not raw:
            break
        rows_all.extend(raw)
        if len(raw) < limit:
            break
        last_open = int(raw[-1][0])
        nxt = last_open + 86400_000
        if nxt > end_limit or nxt <= cursor:
            break
        cursor = nxt
    # 仅保留已收盘日线
    out = []
    for r in rows_all:
        ot = int(r[0])
        if ot >= today_ms:
            continue
        if end_limit and ot > end_limit:
            continue
        out.append(r)
    return out


def load_klines_csv(csv_path: str | Path) -> pd.DataFrame | None:
    p = Path(csv_path)
    if not p.exists():
        return None
    try:
        df = pd.read_csv(p)
    except Exception:
        return None
    if df is None or df.empty or "date" not in df.columns:
        return None
    for c in ("open", "high", "low", "close", "volume"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    dates = pd.to_datetime(df["date"], utc=False, errors="coerce")
    if getattr(dates.dt, "tz", None) is not None:
        dates = dates.dt.tz_convert("UTC").dt.tz_localize(None)
    df["date"] = dates.dt.normalize()
    df = df.dropna(subset=["date"]).drop_duplicates(subset=["date"], keep="last")
    df = df.sort_values("date").reset_index(drop=True)
    return df


def sync_klines_csv(csv_path: str | Path, symbol: str, proxy: str | None = None,
                    start_date: str = "2016-01-01", overlap_days: int = 3) -> dict:
    """增量同步 Binance 永续 1d 到 CSV（只写已收盘日线；重叠回补最近若干天）。"""
    p = Path(csv_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    existing = load_klines_csv(p)
    rows: dict[str, dict] = {}
    if existing is not None and not existing.empty:
        for _, r in existing.iterrows():
            d = r["date"].strftime("%Y-%m-%d")
            rows[d] = {
                "date": d,
                "open": float(r["open"]), "high": float(r["high"]),
                "low": float(r["low"]), "close": float(r["close"]),
                "volume": float(r["volume"]),
            }
    if existing is not None and not existing.empty:
        last_dt = existing["date"].iloc[-1]
        start_dt = (last_dt - pd.Timedelta(days=int(overlap_days))).normalize()
        if start_dt < pd.Timestamp(start_date):
            start_dt = pd.Timestamp(start_date)
    else:
        start_dt = pd.Timestamp(start_date)
    start_ms = int(start_dt.tz_localize("UTC").timestamp() * 1000)
    raw = fetch_klines_1d(symbol, start_ms=start_ms, proxy=proxy)
    added = 0
    for r in raw:
        d = datetime.fromtimestamp(int(r[0]) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
        if d not in rows:
            added += 1
        rows[d] = {
            "date": d,
            "open": float(r[1]), "high": float(r[2]),
            "low": float(r[3]), "close": float(r[4]),
            "volume": float(r[5]),
        }
    ordered = [rows[k] for k in sorted(rows)]
    df = pd.DataFrame(ordered, columns=CSV_COLUMNS)
    tmp = p.with_name(p.name + ".tmp")
    df.to_csv(tmp, index=False, columns=CSV_COLUMNS)
    os.replace(tmp, p)
    return {
        "symbol": str(symbol).upper(),
        "path": str(p),
        "rows": len(df),
        "added": added,
        "first_date": df["date"].iloc[0] if len(df) else "",
        "last_date": df["date"].iloc[-1] if len(df) else "",
        "fetched": len(raw),
    }


def sync_binance_csvs(data_dir: str | Path, symbols: list[str],
                      proxy: str | None = None) -> list[dict]:
    """同步若干 Binance 永续 1d CSV 到 data_dir（去重、保持顺序）。"""
    results = []
    seen: set[str] = set()
    for s in symbols:
        sym = str(s or "").upper()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        try:
            results.append(sync_klines_csv(Path(data_dir) / f"binance_1d_{sym}.csv", sym, proxy=proxy))
        except Exception as exc:  # 单个 symbol 失败不影响其他
            results.append({"symbol": sym, "error": f"{type(exc).__name__}: {exc}"})
    return results


def csv_last_date(csv_path: str | Path) -> str | None:
    """读取 CSV 最后一行的日期（YYYY-MM-DD）；文件缺失/异常返回 None。"""
    p = Path(csv_path)
    if not p.exists() or p.stat().st_size <= 0:
        return None
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 4096))
            tail = f.read().decode("utf-8-sig", errors="ignore")
        lines = [ln for ln in tail.splitlines() if ln.strip()]
        if len(lines) < 2:
            return None
        first = lines[0].split(",")[0].strip().strip('"')
        last = lines[-1].split(",")[0].strip().strip('"')
        if last.lower() == "date" or not last:
            return None
        return last[:10] if len(last) >= 10 else None
    except Exception:
        return None


def csv_last_timestamp(csv_path: str | Path) -> str | None:
    """读取 CSV 最后一行的时间字符串（用于资金费 8h 粒度）。"""
    p = Path(csv_path)
    if not p.exists() or p.stat().st_size <= 0:
        return None
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 4096))
            tail = f.read().decode("utf-8-sig", errors="ignore")
        lines = [ln for ln in tail.splitlines() if ln.strip()]
        if len(lines) < 2:
            return None
        last = lines[-1].split(",")[0].strip().strip('"')
        if last.lower() == "date" or not last:
            return None
        return last
    except Exception:
        return None


def sync_funding_csv(csv_path: str | Path, symbol: str, proxy: str | None = None,
                     start_date: str = "2019-09-01", overlap_hours: int = 24) -> dict:
    """增量同步 Binance USDT-M 永续资金费历史到 CSV（列: date,symbol,funding_rate,mark_price）。"""
    p = Path(csv_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    rows: dict[str, dict] = {}
    if p.exists() and p.stat().st_size > 0:
        try:
            old = pd.read_csv(p, encoding="utf-8-sig", dtype={"date": str})
            for _, r in old.iterrows():
                d = str(r.get("date") or "").strip()
                if not d:
                    continue
                rows[d] = {
                    "date": d,
                    "symbol": str(r.get("symbol") or symbol).upper(),
                    "funding_rate": float(r.get("funding_rate") or 0.0),
                    "mark_price": (float(r["mark_price"])
                                   if pd.notna(r.get("mark_price")) and str(r.get("mark_price")) != ""
                                   else ""),
                }
        except Exception:
            rows = {}
    now_ms = int(time.time() * 1000)
    if rows:
        last_dt = max(pd.Timestamp(k) for k in rows.keys())
        start_dt = last_dt - pd.Timedelta(hours=int(overlap_hours))
        if start_dt < pd.Timestamp(start_date):
            start_dt = pd.Timestamp(start_date)
    else:
        start_dt = pd.Timestamp(start_date)
    cursor = int(start_dt.tz_localize("UTC").timestamp() * 1000)
    fetched = 0
    added = 0
    for _ in range(60):
        params = {"symbol": str(symbol).upper(), "limit": 1000, "startTime": cursor}
        raw = _http_get_json(f"{BINANCE_FAPI}/fapi/v1/fundingRate", params, proxy=proxy)
        if not raw:
            break
        fetched += len(raw)
        last_ms = cursor
        for it in raw:
            ms = int(it["fundingTime"])
            ts = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            if ts not in rows:
                added += 1
            mp = it.get("markPrice")
            rows[ts] = {
                "date": ts,
                "symbol": str(symbol).upper(),
                "funding_rate": float(it["fundingRate"]),
                "mark_price": (float(mp) if mp not in (None, "") else ""),
            }
            last_ms = max(last_ms, ms)
        if len(raw) < 1000 or last_ms >= now_ms - 1:
            break
        nxt = last_ms + 1
        if nxt <= cursor:
            break
        cursor = nxt
    ordered = [rows[k] for k in sorted(rows)]
    df = pd.DataFrame(ordered, columns=["date", "symbol", "funding_rate", "mark_price"])
    tmp = p.with_name(p.name + ".tmp")
    df.to_csv(tmp, index=False)
    os.replace(tmp, p)
    return {
        "symbol": str(symbol).upper(),
        "path": str(p),
        "rows": len(df),
        "added": added,
        "fetched": fetched,
        "last": df["date"].iloc[-1] if len(df) else "",
    }


def today_open_binance(symbol: str, proxy: str | None = None, timeout: int = 10) -> tuple[float | None, str]:
    """返回 (今日 UTC 日线开盘价, 交易日 YYYY-MM-DD)；使用当前（未收盘）日线 open。"""
    today = datetime.now(timezone.utc).date()
    raw = _http_get_json(
        f"{BINANCE_FAPI}/fapi/v1/klines",
        {"symbol": str(symbol).upper(), "interval": "1d", "limit": 1},
        proxy=proxy, timeout=timeout,
    )
    if not raw:
        return None, today.isoformat()
    ot = datetime.fromtimestamp(int(raw[0][0]) / 1000.0, tz=timezone.utc).date()
    if ot != today:
        return None, today.isoformat()
    return float(raw[0][1]), today.isoformat()


def btc_trend_series(index_dates, btc_csv: str | Path) -> np.ndarray | None:
    """按给定日期序列（naive，归一化到 00:00）对齐计算 BTC trend=(ret20+ret30)/2。"""
    df = load_klines_csv(btc_csv)
    if df is None or len(df) < 31:
        return None
    close = df.set_index("date")["close"].astype(float)
    ret20 = close / close.shift(20) - 1.0
    ret30 = close / close.shift(30) - 1.0
    trend = ((ret20 + ret30) / 2.0)
    idx = pd.DatetimeIndex(pd.to_datetime(pd.Series(index_dates)).dt.normalize())
    return trend.reindex(idx).to_numpy(dtype=float)


def klines_frame(csv_path: str | Path, max_rows: int | None = None) -> pd.DataFrame | None:
    """读取 Binance CSV 为策略用 DataFrame（date 为 tz-aware UTC，含 OHLCV）。"""
    df = load_klines_csv(csv_path)
    if df is None or df.empty:
        return None
    if max_rows and len(df) > max_rows:
        df = df.tail(int(max_rows)).reset_index(drop=True)
    out = df[["open", "high", "low", "close", "volume"]].astype(float).copy()
    out.insert(0, "date", df["date"].dt.tz_localize("UTC"))
    return out.reset_index(drop=True)
