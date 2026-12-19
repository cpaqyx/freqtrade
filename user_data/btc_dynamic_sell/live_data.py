"""实盘辅助数据（资金费率、恐慌贪婪指数）增量更新与后台定时刷新。

- 资金费率：按 8h 结算记录（00/08/16 UTC）增量追加；到期条件 now >= 最后一条时间 + 8h + 10min
- 恐慌贪婪指数：每日 00:00 UTC 更新；到期条件 now >= 最后日期次日 00:10 UTC
  （未到期时跳过 HTTP 请求，仅读取本地 CSV 打“已最新”日志；force=True 可强制刷新）
- 写入采用临时文件 + os.replace 原子替换，策略侧按文件 mtime 失效特征缓存
- AuxDataUpdater 在实盘进程内启动后台线程：启动时强制刷新一次，此后每 interval 秒检查，
  到期才真正请求接口；并在每天 UTC 00:01 之后额外执行一次检查
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Callable

import pandas as pd
import requests

logger = logging.getLogger(__name__)

DEFAULT_FUNDING_START = "2019-09-01"
BINANCE_FUNDING_URL = "https://fapi.binance.com/fapi/v1/fundingRate"
FNG_URL = "https://api.alternative.me/fng/"
FUNDING_COLS = ["date", "symbol", "funding_rate", "mark_price"]
FG_COLS = ["date", "value", "classification"]
FUNDING_INTERVAL_HOURS = 8
FUNDING_GRACE_MIN = 10
FG_GRACE_MIN = 10
BJ_TZ = timezone(timedelta(hours=8))


def _proxies(proxy: str | None) -> dict[str, str] | None:
    if not proxy:
        return None
    return {"http": proxy, "https": proxy}


def _get(url: str, proxy: str | None, params: dict | None = None, timeout: int = 15):
    return requests.get(url, params=params, timeout=timeout, proxies=_proxies(proxy))


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def bj_now_str(ts: datetime | None = None, fmt: str = "%Y-%m-%d %H:%M:%S 北京") -> str:
    """把 UTC/naive 时间转成北京时间字符串（仅用于日志/告警展示）。"""
    t = ts or datetime.now(timezone.utc)
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(BJ_TZ).strftime(fmt)


def _bj_from_utc_str(s: str) -> str:
    try:
        t = datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        return bj_now_str(t, "%Y-%m-%d %H:%M 北京")
    except Exception:
        return ""


def _fmt_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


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


def _read_existing_csv(path: Path, columns: list[str], name: str) -> pd.DataFrame:
    if path.exists() and path.stat().st_size > 0:
        try:
            df = pd.read_csv(path, dtype={"date": str})
            if "date" in df.columns and len(df):
                return df
        except Exception as exc:  # 文件损坏时回退全量拉取
            logger.warning("读取已有%s CSV 失败，将全量重拉: %s", name, exc)
    return pd.DataFrame(columns=columns)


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
    if not rows:
        return pd.DataFrame(columns=FUNDING_COLS)
    df = pd.DataFrame(rows)
    df["date"] = (
        pd.to_datetime(df["fundingTime"], unit="ms", utc=True)
        .dt.tz_convert(None)
        .dt.strftime("%Y-%m-%d %H:%M:%S")
    )
    df["symbol"] = "BTCUSDT"
    df["funding_rate"] = df["fundingRate"].astype(float)
    df["mark_price"] = df["markPrice"].astype(float) if "markPrice" in df.columns else ""
    df = df[FUNDING_COLS].drop_duplicates("date", keep="last")
    return df.sort_values("date").reset_index(drop=True)


def _funding_next_due(last_date: str | None) -> datetime | None:
    if not last_date:
        return None
    try:
        last = datetime.strptime(str(last_date)[:19], "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return None
    return last + timedelta(hours=FUNDING_INTERVAL_HOURS, minutes=FUNDING_GRACE_MIN)


def _fear_greed_next_due(last_date: str | None) -> datetime | None:
    if not last_date:
        return None
    try:
        last_day = datetime.strptime(str(last_date)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None
    return datetime.combine(
        last_day + timedelta(days=1), dtime(0, FG_GRACE_MIN), tzinfo=timezone.utc
    )


def _funding_summary(df: pd.DataFrame, action: str, new_rows: int = 0,
                     error: str | None = None) -> dict:
    out: dict = {
        "action": action,
        "rows": int(len(df)),
        "new_rows": int(new_rows),
        "first": str(df["date"].iloc[0]) if len(df) else None,
        "last": str(df["date"].iloc[-1]) if len(df) else None,
    }
    if len(df) and "funding_rate" in df.columns:
        try:
            out["last_funding_rate"] = float(df["funding_rate"].iloc[-1])
        except (TypeError, ValueError):
            pass
    nd = _funding_next_due(out["last"])
    out["next_due_utc"] = _fmt_utc(nd) if nd else None
    if error:
        out["error"] = str(error)
    return out


def _fear_greed_summary(df: pd.DataFrame, action: str, new_rows: int = 0,
                        error: str | None = None) -> dict:
    out: dict = {
        "action": action,
        "rows": int(len(df)),
        "new_rows": int(new_rows),
        "first": str(df["date"].iloc[0]) if len(df) else None,
        "last": str(df["date"].iloc[-1]) if len(df) else None,
    }
    if len(df):
        try:
            out["last_value"] = int(df["value"].iloc[-1])
        except (TypeError, ValueError):
            pass
        if "classification" in df.columns:
            cls = df["classification"].iloc[-1]
            if isinstance(cls, str):
                out["last_classification"] = cls
    nd = _fear_greed_next_due(out["last"])
    out["next_due_utc"] = _fmt_utc(nd) if nd else None
    if error:
        out["error"] = str(error)
    return out


def update_funding_csv(path: Path, proxy: str | None,
                       start_default: str = DEFAULT_FUNDING_START,
                       existing: pd.DataFrame | None = None) -> dict:
    if existing is None:
        existing = _read_existing_csv(path, FUNDING_COLS, "资金费率")
    if len(existing) and "date" in existing.columns:
        existing["date"] = pd.to_datetime(existing["date"]).dt.strftime("%Y-%m-%d %H:%M:%S")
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
        merged = pd.concat([existing[FUNDING_COLS], new[FUNDING_COLS]], ignore_index=True)
    elif len(new):
        merged = new[FUNDING_COLS]
    else:
        merged = existing[FUNDING_COLS] if len(existing) else pd.DataFrame(columns=FUNDING_COLS)
    if not len(merged):
        raise RuntimeError("未获取到资金费率数据")
    merged = (merged.drop_duplicates("date", keep="last")
              .sort_values("date").reset_index(drop=True))
    _atomic_write_csv(merged, path)
    new_rows = int(sum(1 for d in merged["date"] if d not in before))
    return _funding_summary(merged, "updated", new_rows)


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


def update_fear_greed_csv(path: Path, proxy: str | None,
                          existing: pd.DataFrame | None = None) -> dict:
    if existing is None:
        existing = _read_existing_csv(path, FG_COLS, "恐慌贪婪")
    new = fetch_fear_greed(proxy)
    before = set(existing["date"]) if len(existing) else set()
    if len(existing) and len(new):
        merged = pd.concat([existing[FG_COLS], new[FG_COLS]], ignore_index=True)
    elif len(new):
        merged = new[FG_COLS]
    else:
        merged = existing[FG_COLS] if len(existing) else pd.DataFrame(columns=FG_COLS)
    if not len(merged):
        raise RuntimeError("未获取到恐慌贪婪指数数据")
    merged = (merged.drop_duplicates("date", keep="last")
              .sort_values("date").reset_index(drop=True))
    _atomic_write_csv(merged, path)
    new_rows = int(sum(1 for d in merged["date"] if d not in before))
    return _fear_greed_summary(merged, "updated", new_rows)


def format_aux_status_lines(status: dict) -> list[str]:
    """把 update_aux_data 的 status 格式化为可读日志行（每类一行）。"""
    lines: list[str] = []
    fr = status.get("funding_rate") or {}
    if fr:
        last = fr.get("last")
        base = f"资金费率: 最新 {last + ' UTC' if last else '无数据'}，{fr.get('rows', 0)} 行"
        act = fr.get("action")
        if act == "updated":
            base += f"；本次已更新(+{fr.get('new_rows', 0)} 行，最新 {last} UTC)"
        elif act == "skipped":
            base += "；本次跳过请求（已最新，未到下次结算+10min）"
        elif act == "error":
            base += f"；本次更新失败: {fr.get('error')}（沿用旧数据）"
        nd = fr.get("next_due_utc")
        if nd:
            base += f"；下次到期 {nd} UTC（{_bj_from_utc_str(nd)}）"
        lines.append(base)
    fg = status.get("fear_greed") or {}
    if fg:
        last = fg.get("last")
        val = fg.get("last_value")
        cls = fg.get("last_classification")
        if last:
            last_txt = f"{last}={val}" + (f"({cls})" if cls else "")
        else:
            last_txt = "无数据"
        base = f"恐慌贪婪指数: 最新 {last_txt}，{fg.get('rows', 0)} 行"
        act = fg.get("action")
        if act == "updated":
            base += f"；本次已更新(+{fg.get('new_rows', 0)} 行，最新 {last})"
        elif act == "skipped":
            base += "；本次跳过请求（已最新，未到次日00:10 UTC）"
        elif act == "error":
            base += f"；本次更新失败: {fg.get('error')}（沿用旧数据）"
        nd = fg.get("next_due_utc")
        if nd:
            base += f"；下次到期 {nd} UTC（{_bj_from_utc_str(nd)}）"
        lines.append(base)
    if not lines:
        lines.append("辅助数据状态: 尚未执行检查")
    return lines


def update_aux_data(data_dir: str | Path, proxy: str | None = None,
                    force: bool = False) -> dict:
    """增量更新资金费率与恐慌贪婪指数；未到期且 force=False 时跳过 HTTP 请求。

    单源失败不阻塞另一源；各源状态含 action=updated/skipped/error。
    """
    out = Path(data_dir)
    out.mkdir(parents=True, exist_ok=True)
    funding_path = out / "funding_rate_BTCUSDT.csv"
    fg_path = out / "fear_greed_index.csv"
    now = datetime.now(timezone.utc)
    status: dict = {
        "updated_at": _now_iso(),
        "checked_at_bj": bj_now_str(now),
        "proxy": proxy or "",
        "ok": True,
        "errors": [],
    }

    # ---- 资金费率
    existing_fr = _read_existing_csv(funding_path, FUNDING_COLS, "资金费率")
    if len(existing_fr) and "date" in existing_fr.columns:
        existing_fr["date"] = pd.to_datetime(existing_fr["date"]).dt.strftime("%Y-%m-%d %H:%M:%S")
    last_fr = str(existing_fr["date"].max()) if len(existing_fr) else None
    fr_due_at = _funding_next_due(last_fr)
    fr_due = force or last_fr is None or fr_due_at is None or now >= fr_due_at
    if not fr_due:
        status["funding_rate"] = _funding_summary(existing_fr, "skipped")
    else:
        try:
            status["funding_rate"] = update_funding_csv(
                funding_path, proxy, existing=existing_fr
            )
        except Exception as exc:
            status["ok"] = False
            status["errors"].append(f"funding_rate: {exc}")
            logger.warning("更新 funding_rate 失败: %s", exc)
            status["funding_rate"] = _funding_summary(
                existing_fr, "error", error=str(exc)
            )

    # ---- 恐慌贪婪指数
    existing_fg = _read_existing_csv(fg_path, FG_COLS, "恐慌贪婪")
    last_fg = str(existing_fg["date"].max()) if len(existing_fg) else None
    fg_due_at = _fear_greed_next_due(last_fg)
    fg_due = force or last_fg is None or fg_due_at is None or now >= fg_due_at
    if not fg_due:
        status["fear_greed"] = _fear_greed_summary(existing_fg, "skipped")
    else:
        try:
            status["fear_greed"] = update_fear_greed_csv(
                fg_path, proxy, existing=existing_fg
            )
        except Exception as exc:
            status["ok"] = False
            status["errors"].append(f"fear_greed: {exc}")
            logger.warning("更新 fear_greed 失败: %s", exc)
            status["fear_greed"] = _fear_greed_summary(
                existing_fg, "error", error=str(exc)
            )

    try:
        _atomic_write_json(status, out / "update_status.json")
    except Exception as exc:
        logger.warning("写入 update_status.json 失败: %s", exc)
    return status


class AuxDataUpdater:
    """实盘后台自动刷新器（线程）；到期才请求，未到期仅检查并输出“已最新”日志。"""

    def __init__(self, data_dir: str | Path, proxy: str | None = None,
                 interval_sec: float = 900.0,
                 on_status: Callable[[dict], None] | None = None):
        self.data_dir = Path(data_dir)
        self.proxy = proxy
        self.interval_sec = float(interval_sec)
        self.on_status = on_status
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._next_run = 0.0
        self._last_utc_day = None
        self.last_status: dict | None = None
        self._lock = threading.Lock()

    def run_once(self, force: bool = False) -> dict:
        with self._lock:
            status = update_aux_data(self.data_dir, self.proxy, force=force)
            self.last_status = status
            now = datetime.now(timezone.utc)
            self._last_utc_day = now.date()
            self._next_run = time.time() + (self.interval_sec if status.get("ok") else 60.0)
        if self.on_status is not None:
            try:
                self.on_status(status)
            except Exception:
                logger.exception("辅助数据状态回调异常")
        else:
            for line in format_aux_status_lines(status):
                logger.info("[DATA] 辅助数据检查 %s | %s", bj_now_str(), line)
            if not status.get("ok"):
                logger.warning("[DATA] 辅助数据更新失败: %s", status.get("errors"))
        return status

    def sync_once(self, force: bool = True) -> dict | None:
        """启动时同步刷新一次（失败不影响后续，由后台线程重试）。"""
        try:
            return self.run_once(force=force)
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
            self._stop.wait(1.0)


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
