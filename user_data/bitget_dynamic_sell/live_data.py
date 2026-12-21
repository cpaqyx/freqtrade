"""Bitget 实盘辅助数据（资金费率、恐慌贪婪指数）增量更新与后台定时刷新。

- 资金费率来自 Bitget USDT 本位永续 `mix/market/history-fund-rate`（8h 结算，00/08/16 UTC），
  接口单页最多 100 条、按时间倒序返回且只保留近约 3 个月（pageNo 从 1 递增），
  因此每次按 pageNo 翻页拉全可用区间再与本地 CSV 合并（本地更早历史保留不动）；
- 日线口径：Bitget 1d 默认 `1Dutc`（UTC 00:00 开盘，= 北京 08:00），
  因此 CSV 中 `date` 与恐慌贪婪指数日期统一存 UTC 日期/时间（day = UTC 自然日）；
- 到期判断：最后一条资金费（UTC）+ 8h + 10min；恐慌贪婪最后日期次日 00:10 UTC。
- 写入采用临时文件 + os.replace 原子替换，策略侧按文件 mtime 失效特征缓存。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Callable

import pandas as pd
import requests

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_FUNDING_START = "2020-09-01"
FNG_URL = "https://api.alternative.me/fng/"
FUNDING_COLS = ["date", "symbol", "funding_rate", "mark_price"]
FG_COLS = ["date", "value", "classification"]
FUNDING_INTERVAL_HOURS = 8
FUNDING_GRACE_MIN = 10
FG_GRACE_MIN = 10
BJ_TZ = timezone(timedelta(hours=8))
BITGET_FUNDING_PAGE_LIMIT = 100
BITGET_API_BASE = "https://api.bitget.com"
BITGET_FUNDING_HISTORY_PATH = "/api/v2/mix/market/history-fund-rate"
BITGET_PRODUCT_TYPE = "USDT-FUTURES"


def resolve_aux_paths(config: dict) -> tuple[Path, Path]:
    """从 freqtrade 配置解析资金费/恐慌贪婪 CSV 路径（相对路径按仓库根目录解析）。

    优先使用 ds_funding_csv / ds_fear_greed_csv；未配置时按 ds_coin / ds_symbol
    推导到 user_data/data_bitget_live/<coin>/ 下。
    """
    coin = str(config.get("ds_coin") or "btc").strip().lower()
    symbol = str(config.get("ds_symbol") or f"{coin.upper()}USDT").strip().upper()
    default_dir = ROOT / "user_data" / "data_bitget_live" / coin

    def _resolve(key: str, default: Path) -> Path:
        raw = config.get(key)
        if not raw:
            return default
        p = Path(str(raw))
        return p if p.is_absolute() else ROOT / p

    return (
        _resolve("ds_funding_csv", default_dir / f"funding_rate_{symbol}.csv"),
        _resolve("ds_fear_greed_csv", default_dir / "fear_greed_index.csv"),
    )


def contract_code_from_symbol(symbol: str, contract_code: str | None = None) -> str:
    """Bitget 公共接口合约标识即 `BTCUSDT` 这类 symbol（去掉分隔符）。"""
    s = str(contract_code or symbol).strip().upper()
    return s.replace("-", "").replace("/", "").replace(":", "").replace("_", "")


@contextmanager
def _file_lock(lock_path: Path, timeout: float = 120.0):
    """跨进程文件锁（POSIX flock / Windows msvcrt），防止多个更新者并发读写 CSV。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    f = open(lock_path, "a+b")
    acquired = False
    try:
        try:
            if f.tell() == 0 and os.path.getsize(lock_path) == 0:
                f.write(b"0")
                f.flush()
        except OSError:
            pass
        if os.name == "nt":
            import msvcrt

            start = time.time()
            while True:
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    acquired = True
                    break
                except OSError:
                    if time.time() - start >= timeout:
                        raise TimeoutError(f"等待辅助数据文件锁超时({timeout:g}s): {lock_path}")
                    time.sleep(0.2)
        else:
            import fcntl

            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            acquired = True
        yield
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt

                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        f.close()


def check_aux_freshness(funding_path: Path, fg_path: Path,
                        now_utc: datetime | None = None,
                        max_funding_age_hours: float = 24.0,
                        max_fg_age_days: int = 2) -> tuple[bool, list[str]]:
    """检查辅助数据是否过期；返回 (ok, 消息列表)。缺失或读取失败按不通过处理。"""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    msgs: list[str] = []
    ok = True

    try:
        df = pd.read_csv(funding_path, usecols=["date"], dtype={"date": str})
        last = str(df["date"].dropna().max()) if len(df) else ""
    except Exception as exc:
        last = ""
        msgs.append(f"资金费率 {funding_path} 读取失败: {exc}")
        ok = False
    if not last:
        if not msgs:
            msgs.append(f"资金费率 {funding_path} 无数据")
        ok = False
    else:
        try:
            last_ts = datetime.strptime(last[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            age_h = (now - last_ts).total_seconds() / 3600.0
            if age_h > float(max_funding_age_hours):
                ok = False
                msgs.append(
                    f"资金费率最新记录 {last} UTC 距今 {age_h:.1f} 小时，"
                    f"超过阈值 {float(max_funding_age_hours):g} 小时（数据过期）"
                )
        except ValueError:
            ok = False
            msgs.append(f"资金费率日期格式异常: {last}")

    try:
        df = pd.read_csv(fg_path, usecols=["date"], dtype={"date": str})
        last_fg = str(df["date"].dropna().max()) if len(df) else ""
    except Exception as exc:
        last_fg = ""
        msgs.append(f"恐慌贪婪 {fg_path} 读取失败: {exc}")
        ok = False
    if not last_fg:
        if not any("恐慌贪婪" in m for m in msgs):
            msgs.append(f"恐慌贪婪 {fg_path} 无数据")
        ok = False
    else:
        try:
            last_day = datetime.strptime(last_fg[:10], "%Y-%m-%d").date()
            today_utc = now.astimezone(timezone.utc).date()
            days = (today_utc - last_day).days
            if days > int(max_fg_age_days):
                ok = False
                msgs.append(
                    f"恐慌贪婪最新日期 {last_fg}（UTC日）距今 {days} 天，"
                    f"超过阈值 {int(max_fg_age_days)} 天（数据过期）"
                )
        except ValueError:
            ok = False
            msgs.append(f"恐慌贪婪日期格式异常: {last_fg}")

    return ok, msgs


def _proxies(proxy: str | None) -> dict[str, str] | None:
    if not proxy:
        return None
    return {"http": proxy, "https": proxy}


def _get(url: str, proxy: str | None, params: dict | None = None, timeout: int = 15):
    return requests.get(url, params=params, timeout=timeout, proxies=_proxies(proxy))


def _bitget_exchange(proxy: str | None):
    import ccxt

    ex = ccxt.bitget({
        "enableRateLimit": True,
        "timeout": 20000,
        "options": {"defaultType": "swap"},
    })
    if proxy:
        ex.httpsProxy = proxy
        ex.wsProxy = proxy
    return ex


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


def fetch_funding(proxy: str | None, start_ms: int, symbol: str,
                  end_ms: int | None = None,
                  contract_code: str | None = None) -> pd.DataFrame:
    """从 Bitget `history-fund-rate` 接口翻页拉取资金费率（UTC 毫秒）。

    接口按时间倒序分页（pageNo 从 1 递增，pageSize 最大 100），仅保留近约 3 个月；
    返回列的 `date` 为 UTC 字符串；无记录时返回空 DataFrame。
    """
    sym = contract_code_from_symbol(symbol, contract_code)
    start_ms = int(start_ms)
    end_limit = int(end_ms) if end_ms is not None else None
    rows: dict[int, float] = {}
    page = 1
    while page <= 50:
        params = {
            "symbol": sym,
            "productType": BITGET_PRODUCT_TYPE,
            "pageSize": str(BITGET_FUNDING_PAGE_LIMIT),
            "pageNo": str(page),
        }
        raw = None
        last_err = None
        for attempt in range(3):
            try:
                resp = _get(
                    BITGET_API_BASE + BITGET_FUNDING_HISTORY_PATH,
                    proxy, params=params, timeout=20,
                )
                resp.raise_for_status()
                raw = resp.json()
                break
            except Exception as exc:
                last_err = exc
                time.sleep(1.0 + attempt)
        if raw is None:
            raise RuntimeError(
                f"Bitget history-fund-rate 请求失败: {type(last_err).__name__}: {last_err}"
            )
        if str(raw.get("code")) != "00000":
            raise RuntimeError(
                f"Bitget history-fund-rate 返回错误: {raw.get('code')} {raw.get('msg')}"
            )
        data = raw.get("data") or []
        if not data:
            break
        added = 0
        oldest = None
        for item in data:
            try:
                ts = int(item["fundingTime"])
                rate = float(item["fundingRate"])
            except (KeyError, TypeError, ValueError):
                continue
            if oldest is None or ts < oldest:
                oldest = ts
            if ts < start_ms:
                continue
            if end_limit is not None and ts > end_limit:
                continue
            if ts not in rows:
                rows[ts] = rate
                added += 1
        if len(data) < BITGET_FUNDING_PAGE_LIMIT:
            break
        if oldest is not None and oldest < start_ms and not added:
            break
        page += 1
        time.sleep(0.12)
    if not rows:
        return pd.DataFrame(columns=FUNDING_COLS)
    ts_sorted = sorted(rows)
    dates = pd.to_datetime(ts_sorted, unit="ms", utc=True).strftime("%Y-%m-%d %H:%M:%S")
    df = pd.DataFrame({
        "date": dates,
        "symbol": sym,
        "funding_rate": [rows[t] for t in ts_sorted],
        "mark_price": pd.NA,
    })
    df = df[FUNDING_COLS].drop_duplicates("date", keep="last")
    return df.sort_values("date").reset_index(drop=True)


def _funding_next_due(last_date: str | None) -> datetime | None:
    if not last_date:
        return None
    try:
        # CSV 中 date 为 UTC 时间
        last = datetime.strptime(str(last_date)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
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


def update_funding_csv(path: Path, proxy: str | None, symbol: str,
                       start_default: str = DEFAULT_FUNDING_START,
                       existing: pd.DataFrame | None = None,
                       full: bool = False,
                       contract_code: str | None = None) -> dict:
    if full:
        existing = pd.DataFrame(columns=FUNDING_COLS)
    elif existing is None:
        existing = _read_existing_csv(path, FUNDING_COLS, "资金费率")
    if len(existing) and "date" in existing.columns:
        existing["date"] = pd.to_datetime(existing["date"]).dt.strftime("%Y-%m-%d %H:%M:%S")
    default_ms = int(datetime.strptime(start_default, "%Y-%m-%d")
                     .replace(tzinfo=timezone.utc).timestamp() * 1000)
    if len(existing):
        # CSV 中 date 为 UTC
        last_ts = pd.Timestamp(str(existing["date"].max()), tz="UTC")
        last_ms = int(last_ts.timestamp() * 1000)
        start_ms = max(default_ms, last_ms - 24 * 3600 * 1000)
    else:
        start_ms = default_ms

    new = fetch_funding(proxy, start_ms, symbol, contract_code=contract_code)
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
            .strftime("%Y-%m-%d"),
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


def update_aux_data(data_dir: str | Path | None = None, proxy: str | None = None,
                    force: bool = False,
                    funding_path: str | Path | None = None,
                    fg_path: str | Path | None = None,
                    symbol: str | None = None,
                    full: bool = False,
                    start_default: str = DEFAULT_FUNDING_START,
                    contract_code: str | None = None) -> dict:
    """增量更新 Bitget 资金费率与恐慌贪婪指数；未到期且 force=False 时跳过 HTTP 请求。"""
    if funding_path is not None:
        funding_path = Path(funding_path)
        out = Path(data_dir) if data_dir is not None else funding_path.parent
    else:
        if data_dir is None or not symbol:
            raise ValueError("update_aux_data 需要 funding_path 或 (data_dir + symbol)")
        out = Path(data_dir)
        funding_path = out / f"funding_rate_{str(symbol).strip().upper()}.csv"
    if symbol is None:
        symbol = str(funding_path.name).replace("funding_rate_", "").replace(".csv", "").upper()
    symbol = str(symbol).strip().upper()
    fg_path = Path(fg_path) if fg_path else out / "fear_greed_index.csv"
    out = funding_path.parent
    out.mkdir(parents=True, exist_ok=True)
    fg_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        with _file_lock(out / ".aux_update.lock", timeout=120.0):
            return _update_aux_data_locked(
                out, proxy, force, funding_path, fg_path, symbol, full, start_default,
                contract_code=contract_code,
            )
    except Exception as exc:
        logger.warning("辅助数据更新获取文件锁失败: %s", exc)
        return {
            "updated_at": _now_iso(),
            "checked_at_bj": bj_now_str(),
            "proxy": proxy or "",
            "ok": False,
            "errors": [f"lock: {exc}"],
        }


def _update_aux_data_locked(out: Path, proxy: str | None, force: bool,
                            funding_path: Path, fg_path: Path,
                            symbol: str, full: bool = False,
                            start_default: str = DEFAULT_FUNDING_START,
                            contract_code: str | None = None) -> dict:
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
                funding_path, proxy, symbol, start_default=start_default,
                existing=existing_fr, full=full, contract_code=contract_code,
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

    def __init__(self, data_dir: str | Path | None = None, proxy: str | None = None,
                 interval_sec: float = 900.0,
                 on_status: Callable[[dict], None] | None = None,
                 funding_path: str | Path | None = None,
                 fg_path: str | Path | None = None,
                 symbol: str | None = None,
                 contract_code: str | None = None):
        base = Path(data_dir) if data_dir is not None else None
        if funding_path is not None:
            self.funding_path = Path(funding_path)
            self.data_dir = self.funding_path.parent
        elif base is not None and symbol:
            self.data_dir = base
            self.funding_path = base / f"funding_rate_{str(symbol).strip().upper()}.csv"
        else:
            raise ValueError("AuxDataUpdater 需要 funding_path 或 (data_dir + symbol)")
        self.symbol = (
            str(symbol).strip().upper() if symbol else
            str(self.funding_path.name).replace("funding_rate_", "").replace(".csv", "").upper()
        )
        self.contract_code = contract_code_from_symbol(self.symbol, contract_code)
        self.fg_path = Path(fg_path) if fg_path else self.data_dir / "fear_greed_index.csv"
        self.proxy = proxy
        self.interval_sec = float(interval_sec)
        self.on_status = on_status
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._next_run = 0.0
        self._last_utc_day = None
        self.last_status: dict | None = None
        self._lock = threading.Lock()

    def run_once(self, force: bool = False, full: bool = False) -> dict:
        with self._lock:
            status = update_aux_data(
                self.data_dir, self.proxy, force=force,
                funding_path=self.funding_path, fg_path=self.fg_path,
                symbol=self.symbol, full=full, contract_code=self.contract_code,
            )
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

    def sync_once(self, force: bool = True, full: bool = False) -> dict | None:
        """启动时同步刷新一次（失败不影响后续，由后台线程重试）。"""
        try:
            return self.run_once(force=force, full=full)
        except Exception as exc:
            logger.warning("辅助数据启动同步刷新失败: %s", exc)
            self._next_run = time.time() + 60.0
            return None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="bitget-aux-updater", daemon=True)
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
                    logger.warning("辅助数据后台刷新异常: %s", exc)
                    self._next_run = time.time() + 60.0
            self._stop.wait(1.0)


def resolve_proxy(config: dict) -> str | None:
    """从 config 取代理：优先 ds_update_proxy，其次 http(s)_proxy 与 ccxt 配置。"""
    for key in ("ds_update_proxy", "https_proxy", "http_proxy"):
        val = config.get(key)
        if val:
            return str(val)
    ex = config.get("exchange") or {}
    for key in ("ccxt_async_config", "ccxt_config"):
        val = (ex.get(key) or {}).get("httpsProxy")
        if val:
            return str(val)
    return None
