"""实盘辅助数据（资金费率、恐慌贪婪指数）增量更新与后台定时刷新。

- 资金费率：按 8h 结算记录增量追加（已有文件则从上一条记录前 1 天开始补，避免漏记录）
- 恐慌贪婪指数：每日 00:00 UTC 更新，拉取全量后按日期合并保留历史
- 写入采用临时文件 + os.replace 原子替换，策略侧按文件 mtime 失效特征缓存
- AuxDataUpdater 在实盘进程内启动后台线程：启动时同步刷新一次，此后每 interval 秒刷新，
  并在每天 UTC 00:01 之后额外执行一次“天维度”刷新（新一日恐慌贪婪 + 资金费/日线数据对齐）

点此模块同时被 scripts/btc_dynamic_sell/update_aux_data.py 与 update_live_data.py 复用。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests

logger = logging.getLogger(__name__)

DEFAULT_FUNDING_START = "2019-09-01"
BINANCE_FUNDING_URL = "https://fapi.binance.com/fapi/v1/fundingRate"
FNG_URL = "https://api.alternative.me/fng/"


def _proxies(proxy: str | None) -> dict[str, str] | None:
    if not proxy:
        return None
    return {"http": proxy, "https": proxy}


def _get(url: str, proxy: str | None, params: dict | None = None, timeout: int = 15):
    return requests.get(url, params=params, timeout=timeout, proxies=_proxies(proxy))


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _atomic_write_csv(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    df.to_csv(tmp, index=False, encoding="utf-8-sig")
    os.replace(tmp, path)


def _atomic_write_json(obj: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def fetch_funding(proxy: str | None, start_ms: int, end_ms: int | None = None) -> pd.DataFrame:
    """从币安 U 本位合约接口分页拉取资金费率，返回空 DataFrame 表示没有新记录。"""
    rows: list[dict] = []
    cursor = int(start_ms)
    while True:
        params: dict = {"symbol": "BTCUSDT", "startTime": cursor, "limit": 1000}
        if end_ms is not None:
            params["endTime"] = int(end_ms)
        r = _get(BINANCE_FUNDING_URL, proxy, params=params)
        r.raise_for_status()
        batch = r.json()
        if not batch:
            break
        rows.extend(batch)
        last = int(batch[-1]["fundingTime"])
        if len(batch) < 1000:
            break
        cursor = last + 1
        time.sleep(0.1)
    cols = ["date", "symbol", "funding_rate", "mark_price"]
    if not rows:
        return pd.DataFrame(columns=cols)
    df = pd.DataFrame(rows)
    df["date"] = (
        pd.to_datetime(df["fundingTime"], unit="ms", utc=True)
        .dt.tz_convert(None)
        .dt.strftime("%Y-%m-%d %H:%M:%S")
    )
    df["symbol"] = "BTCUSDT"
    df["funding_rate"] = df["fundingRate"].astype(float)
    df["mark_price"] = df["markPrice"].astype(float) if "markPrice" in df.columns else ""
    df = df[cols].drop_duplicates("date", keep="last")
    return df.sort_values("date").reset_index(drop=True)


def update_funding_csv(path: Path, proxy: str | None,
                       start_default: str = DEFAULT_FUNDING_START) -> dict:
    existing = pd.DataFrame(columns=["date", "symbol", "funding_rate", "mark_price"])
    if path.exists() and path.stat().st_size > 0:
        try:
            existing = pd.read_csv(path, dtype={"date": str})
            if "date" in existing.columns and len(existing):
                existing["date"] = pd.to_datetime(existing["date"]).dt.strftime("%Y-%m-%d %H:%M:%S")
        except Exception as exc:  # 文件损坏时回退全量拉取
            logger.warning("读取已有资金费率 CSV 失败，将全量重拉: %s", exc)
            existing = pd.DataFrame(columns=["date", "symbol", "funding_rate", "mark_price"])

    default_ms = int(datetime.strptime(start_default, "%Y-%m-%d")
                     .replace(tzinfo=timezone.utc).timestamp() * 1000)
    if len(existing):
        last_ts = pd.to_datetime(existing["date"]).max()
        last_ms = int(last_ts.timestamp() * 1000)
        start_ms = max(default_ms, last_ms - 24 * 3600 * 1000)
    else:
        start_ms = default_ms

    new = fetch_funding(proxy, start_ms)
    before = set(existing["date"]) if len(existing) else set()
    if len(existing) and len(new):
        merged = pd.concat([existing[new.columns], new], ignore_index=True)
    elif len(new):
        merged = new
    else:
        merged = existing
    if not len(merged):
        raise RuntimeError("未获取到资金费率数据")
    merged = (merged.drop_duplicates("date", keep="last")
              .sort_values("date").reset_index(drop=True))
    _atomic_write_csv(merged, path)
    last_row = merged.iloc[-1]
    return {
        "rows": int(len(merged)),
        "new_rows": int(sum(1 for d in merged["date"] if d not in before)),
        "first": str(merged["date"].iloc[0]),
        "last": str(last_row["date"]),
        "last_funding_rate": float(last_row["funding_rate"]),
    }


def fetch_fear_greed(proxy: str | None) -> pd.DataFrame:
    r = _get(FNG_URL, proxy, params={"limit": "0", "format": "json"})
    r.raise_for_status()
    data = r.json()["data"]
    df = pd.DataFrame(
        {
            "date": pd.to_datetime([int(x["timestamp"]) for x in data], unit="s", utc=True)
            .tz_convert(None).strftime("%Y-%m-%d"),
            "value": [int(x["value"]) for x in data],
            "classification": [x["value_classification"] for x in data],
        }
    )
    return df.sort_values("date").drop_duplicates("date", keep="last").reset_index(drop=True)


def update_fear_greed_csv(path: Path, proxy: str | None) -> dict:
    existing = pd.DataFrame(columns=["date", "value", "classification"])
    if path.exists() and path.stat().st_size > 0:
        try:
            existing = pd.read_csv(path, dtype={"date": str})
        except Exception as exc:
            logger.warning("读取已有恐慌贪婪 CSV 失败，将全量重拉: %s", exc)
            existing = pd.DataFrame(columns=["date", "value", "classification"])
    new = fetch_fear_greed(proxy)
    before = set(existing["date"]) if len(existing) else set()
    if len(existing) and len(new):
        merged = pd.concat([existing[new.columns], new], ignore_index=True)
    elif len(new):
        merged = new
    else:
        merged = existing
    merged = (merged.drop_duplicates("date", keep="last")
              .sort_values("date").reset_index(drop=True))
    _atomic_write_csv(merged, path)
    last_row = merged.iloc[-1]
    return {
        "rows": int(len(merged)),
        "new_rows": int(sum(1 for d in merged["date"] if d not in before)),
        "first": str(merged["date"].iloc[0]),
        "last": str(last_row["date"]),
        "last_value": int(last_row["value"]),
    }


def update_aux_data(data_dir: str | Path, proxy: str | None = None) -> dict:
    """增量更新资金费率与恐慌贪婪指数，返回并落盘状态信息。单源失败不阻塞另一源。"""
    out = Path(data_dir)
    out.mkdir(parents=True, exist_ok=True)
    funding_path = out / "funding_rate_BTCUSDT.csv"
    fg_path = out / "fear_greed_index.csv"
    status: dict = {"updated_at": _now_iso(), "proxy": proxy or "", "ok": True, "errors": []}
    for key, fn in (
        ("funding_rate", lambda: update_funding_csv(funding_path, proxy)),
        ("fear_greed", lambda: update_fear_greed_csv(fg_path, proxy)),
    ):
        try:
            status[key] = fn()
        except Exception as exc:
            status["ok"] = False
            status["errors"].append(f"{key}: {exc}")
            logger.warning("更新 %s 失败: %s", key, exc)
    try:
        _atomic_write_json(status, out / "update_status.json")
    except Exception as exc:
        logger.warning("写入 update_status.json 失败: %s", exc)
    return status


class AuxDataUpdater:
    """实盘后台自动刷新器（线程）。"""

    def __init__(self, data_dir: str | Path, proxy: str | None = None,
                 interval_sec: float = 900.0):
        self.data_dir = Path(data_dir)
        self.proxy = proxy
        self.interval_sec = float(interval_sec)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._next_run = 0.0
        self._last_utc_day = None
        self.last_status: dict | None = None
        self._lock = threading.Lock()

    def run_once(self) -> dict:
        with self._lock:
            status = update_aux_data(self.data_dir, self.proxy)
            self.last_status = status
            now = datetime.now(timezone.utc)
            self._last_utc_day = now.date()
            self._next_run = time.time() + (self.interval_sec if status.get("ok") else 60.0)
            if status.get("ok"):
                fr = status.get("funding_rate", {})
                fg = status.get("fear_greed", {})
                logger.info("BTC 辅助数据已更新: funding %s ~ %s(%s行), fear_greed %s ~ %s(%s行)",
                            fr.get("first"), fr.get("last"), fr.get("rows"),
                            fg.get("first"), fg.get("last"), fg.get("rows"))
            else:
                logger.warning("BTC 辅助数据更新部分失败: %s", status.get("errors"))
            return status

    def sync_once(self) -> dict | None:
        """启动时同步刷新一次（失败不影响后续，由后台线程重试）。"""
        try:
            return self.run_once()
        except Exception as exc:
            logger.warning("BTC 辅助数据启动同步刷新失败: %s", exc)
            self._next_run = time.time() + 60.0
            return None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="btc-aux-updater", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            now_dt = datetime.now(timezone.utc)
            utc0_due = (
                self._last_utc_day is not None
                and now_dt.date() != self._last_utc_day
                and (now_dt.hour > 0 or now_dt.minute >= 1)
            )
            if time.time() >= self._next_run or utc0_due:
                try:
                    self.run_once()
                except Exception as exc:
                    logger.warning("BTC 辅助数据后台刷新异常: %s", exc)
                    self._next_run = time.time() + 60.0
            self._stop.wait(10.0)


def resolve_proxy(config: dict) -> str | None:
    """从 config 取代理：优先 btc_update_proxy，其次 http(s)_proxy 与 ccxt 配置。"""
    for key in ("btc_update_proxy", "https_proxy", "http_proxy"):
        val = config.get(key)
        if val:
            return str(val)
    ex = config.get("exchange") or {}
    for key in ("ccxt_async_config", "ccxt_config"):
        val = (ex.get(key) or {}).get("httpsProxy")
        if val:
            return str(val)
    return None
