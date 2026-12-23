"""关键事件日志（建仓 / 调整止损 / 平仓 / 非正常平仓 / 异常 / 未建仓）。

设计要点：
- 每个币种（交易对）写独立文件 ``logs/dynamic_sell/<file_prefix>_<coin>_live.log``
  （本仓 10 个实盘策略传 ``file_prefix='ds_binance'/'ds_htx'/'ds_bitget'``，即
  ``logs/dynamic_sell/ds_<exchange>_<coin>_live.log``；dry-run 为 ``..._dryrun.log``），
  写入时仍使用文件锁（Linux ``fcntl.flock`` / Windows ``msvcrt``），每条/每块日志一次性 O_APPEND 写入；
- 每个币种进程有独立的交易状态文件（上次止损价、已记录平仓 trade id、待成交建仓依据），
  存于各自数据目录；异常/未建仓的“一天一次”去重使用该币种日志文件旁的状态文件，跨重启有效；
- 每条关键日志同时通过 ``logger``（带 ``[KEY]`` 前缀）输出到普通日志，方便站点查看；
- 关键日志文件按“段”写入：每段前插入两个空行，再写分隔标题行
  ``-------------------------YYYY-MM-DD HH:MM:SS 事件类型-------------------------``，
  随后是原有格式的内容行（``YYYY-MM-DD HH:MM:SS（北京时间） | 币种 | [标签] | 内容``）；
- 普通日志 ERROR 及以上级别会由 :class:`KeyLogErrorHandler` 自动归类捕获为“异常”，
  同一类别（按北京时间自然日）只记录一次；自身输出（[KEY]）不会被再次捕获；
- 每个自然日首次写入时把前一天的 ``<file_prefix>_<coin>_live.log`` 轮转为 ``<file_prefix>_<coin>_live.<日期>.log``，保留 N 天。
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
KEYLOG_REL_DIR = Path("logs") / "dynamic_sell"
logger = logging.getLogger(__name__)
BJ_TZ = timezone(timedelta(hours=8))
KEY_PREFIX = "[KEY]"

try:  # pragma: no cover - 平台相关
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore
try:  # pragma: no cover
    import msvcrt  # type: ignore
except ImportError:  # pragma: no cover
    msvcrt = None  # type: ignore


def bj_time_str(dt: datetime | None = None) -> str:
    if dt is None:
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _truncate(text: str, limit: int = 600) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


class _FileLock:
    """跨进程 + 进程内可重入文件锁。"""

    _thread_locks: dict[str, threading.RLock] = {}
    _guard = threading.Lock()

    def __init__(self, path: Path):
        self.path = Path(path)
        with _FileLock._guard:
            self._tlock = _FileLock._thread_locks.setdefault(str(self.path), threading.RLock())
        self._f = None

    def __enter__(self):
        self._tlock.acquire()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._f = open(self.path, "a+b")
            if fcntl is not None:
                fcntl.flock(self._f.fileno(), fcntl.LOCK_EX)
            elif msvcrt is not None:  # pragma: no cover - Windows
                self._f.seek(0, os.SEEK_END)
                if self._f.tell() == 0:
                    self._f.write(b"0")
                    self._f.flush()
                self._f.seek(0)
                msvcrt.locking(self._f.fileno(), msvcrt.LK_LOCK, 1)
        except Exception:
            # 锁失败不阻断日志写入（退化为进程内锁）
            pass
        return self

    def __exit__(self, *exc):
        try:
            if self._f is not None:
                if fcntl is not None:
                    fcntl.flock(self._f.fileno(), fcntl.LOCK_UN)
                elif msvcrt is not None:  # pragma: no cover - Windows
                    self._f.seek(0)
                    msvcrt.locking(self._f.fileno(), msvcrt.LK_UNLCK, 1)
        except Exception:
            pass
        try:
            if self._f is not None:
                self._f.close()
        except Exception:
            pass
        self._tlock.release()
        return False


class KeyLogger:
    """关键事件日志器（按币种一个实例，输出到该币种独立的关键日志文件）。"""

    NORMAL_EXIT_REASONS = {"entry_day_stop", "stop", "gap_open", "data_end"}

    REASON_DESC = {
        "entry_day_stop": "建仓当日触及初始止损（按初始止损价/当日开盘价市价平仓）",
        "stop": "持仓期间触及动态止损价（止损价按已收盘日线极值 2% 步进、1% 回撤更新）",
        "gap_open": "开盘跳空穿越动态止损价，按开盘价市价平仓",
        "data_end": "数据末尾强平（仅回测/对齐模式）",
        "sold_on_exchange": "交易所侧已平仓（人工手动平仓或爆仓/强平），非策略止损触发",
        "liquidation": "交易所强制平仓（爆仓/强平），非策略止损触发",
        "force_exit": "强制平仓（force_exit），非策略止损触发",
        "emergency_exit": "紧急平仓（emergency_exit），非策略止损触发",
        "stop_loss": "触发硬止损线（-99%），非策略动态止损触发",
        "stoploss_on_exchange": "触发交易所侧止损单，非策略动态止损触发",
        "roi": "触发 ROI（策略已关闭，不应出现）",
        "exit_signal": "触发 exit_signal（策略已关闭，不应出现）",
        "trailing_stop_loss": "触发追踪止损（策略已关闭，不应出现）",
    }

    def __init__(
        self,
        config: dict,
        coin: str,
        *,
        prefix: str = "ds",
        file_prefix: str = "key",
        state_dir: Path | str | None = None,
        log_path: Path | str | None = None,
    ):
        self.config = config or {}
        self.coin = str(coin or "unknown").strip().lower()
        self.dry_run = bool(self.config.get("dry_run"))
        self.bot_label = self.coin + ("[模拟]" if self.dry_run else "")
        self.enabled = bool(self.config.get(f"{prefix}_keylog_enabled", True))
        cfg_log = self.config.get(f"{prefix}_keylog_file")
        cfg_file_prefix = str(self.config.get(f"{prefix}_keylog_prefix") or "").strip().lower()
        file_prefix = cfg_file_prefix or str(file_prefix or "key").strip().lower()
        if log_path is not None:
            lp = Path(log_path)
        elif cfg_log:
            lp = Path(str(cfg_log))
            if not lp.is_absolute():
                lp = ROOT / lp
        else:
            suffix = "dryrun" if self.dry_run else "live"
            lp = ROOT / KEYLOG_REL_DIR / f"{file_prefix}_{self.coin}_{suffix}.log"
        self.log_path = lp
        self.lock_path = self.log_path.with_name(self.log_path.name + ".lock")
        self.shared_state_path = self.log_path.with_name(self.log_path.name + ".state.json")
        self.keep_days = int(self.config.get(f"{prefix}_keylog_keep_days", 90) or 90)
        cfg_state = self.config.get(f"{prefix}_keylog_state_file")
        if cfg_state:
            sp = Path(str(cfg_state))
            sp = sp if sp.is_absolute() else ROOT / sp
        elif state_dir is not None:
            sp = Path(state_dir) / ("keylog_state_dryrun.json" if self.dry_run else "keylog_state.json")
        else:
            sp = ROOT / "user_data" / "data_other_live" / self.coin / (
                "keylog_state_dryrun.json" if self.dry_run else "keylog_state.json"
            )
        self.state_path = sp
        self._state_lock = threading.RLock()
        self._once_cache: dict[tuple[str, str], bool] = {}
        self._once_cache_lock = threading.Lock()
        self._state = self._load_coin_state()
        self._error_handler: "KeyLogErrorHandler | None" = None
        if "watermark" not in self._state:
            self._state["watermark"] = datetime.now(timezone.utc).isoformat()
            self._save_coin_state()

    # ------------------------------------------------------------------ 平仓对账水位
    def watermark(self) -> datetime:
        """返回上次对账时间（UTC）；用于启动/定时补记断线期间错过的平仓。"""
        try:
            dt = datetime.fromisoformat(str(self._state.get("watermark")))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except Exception:
            return datetime.now(timezone.utc) - timedelta(days=1)

    def set_watermark(self, dt: datetime) -> None:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        try:
            with self._state_lock:
                self._state["watermark"] = dt.astimezone(timezone.utc).isoformat()
                self._save_coin_state()
        except Exception:
            pass

    # ------------------------------------------------------------------ 状态读写
    def _load_coin_state(self) -> dict:
        default = {"stops": {}, "closed": {}, "pending_entry": {}}
        try:
            if self.state_path.exists():
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    for k, v in default.items():
                        if not isinstance(data.get(k), type(v)):
                            data[k] = {}
                    default.update(data)
        except Exception:
            pass
        return default

    def _save_coin_state(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_name(f"{self.state_path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(self._state, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.state_path)
        except Exception as exc:
            logger.warning("[KEY] 写入关键日志状态失败(%s): %s", self.state_path, exc)

    def _shared_once(self, key: str) -> bool:
        """当天（北京时间）本币种首次遇到 key 返回 True，并持久化到该币种去重状态。"""
        day = datetime.now(BJ_TZ).date().isoformat()
        cache_key = (day, key)
        with self._once_cache_lock:
            if cache_key in self._once_cache:
                return False
        result = False
        try:
            with _FileLock(self.lock_path):
                data: dict = {}
                if self.shared_state_path.exists():
                    try:
                        data = json.loads(self.shared_state_path.read_text(encoding="utf-8"))
                    except Exception:
                        data = {}
                if not isinstance(data, dict) or data.get("date") != day:
                    data = {"date": day, "keys": []}
                keys = set(str(x) for x in (data.get("keys") or []))
                if key not in keys:
                    keys.add(key)
                    data["keys"] = sorted(keys)[-2000:]
                    tmp = self.shared_state_path.with_name(
                        f"{self.shared_state_path.name}.{os.getpid()}.tmp"
                    )
                    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                    os.replace(tmp, self.shared_state_path)
                    result = True
        except Exception:
            result = True
        with self._once_cache_lock:
            # 只保留当日缓存，避免跨日膨胀；记录“已处理过”即可（再次调用一律返回 False）
            if len(self._once_cache) > 500:
                self._once_cache = {k: v for k, v in self._once_cache.items() if k[0] == day}
            self._once_cache[cache_key] = True
        return result if result else False

    # ------------------------------------------------------------------ 文件写入 / 轮转
    def _prune_locked(self) -> None:
        try:
            stem, suffix = self.log_path.stem, self.log_path.suffix
            cutoff = datetime.now(BJ_TZ).date() - timedelta(days=max(1, self.keep_days))
            for p in self.log_path.parent.glob(f"{stem}.*{suffix}"):
                part = p.name[len(stem) + 1 : -len(suffix)] if suffix else p.name[len(stem) + 1 :]
                try:
                    d = datetime.strptime(part, "%Y-%m-%d").date()
                except ValueError:
                    continue
                if d < cutoff:
                    p.unlink(missing_ok=True)
        except Exception:
            pass

    def _rotate_locked(self) -> None:
        if not self.log_path.exists():
            return
        try:
            st = self.log_path.stat()
            if st.st_size == 0:
                return
            mtime_day = datetime.fromtimestamp(st.st_mtime, BJ_TZ).date()
        except OSError:
            return
        today = datetime.now(BJ_TZ).date()
        if mtime_day >= today:
            return
        stem, suffix = self.log_path.stem, self.log_path.suffix
        target = self.log_path.with_name(f"{stem}.{mtime_day.isoformat()}{suffix}")
        try:
            if target.exists():
                with open(target, "ab") as dst, open(self.log_path, "rb") as src:
                    dst.write(src.read())
                self.log_path.unlink()
            else:
                os.replace(self.log_path, target)
        except OSError:
            return
        self._prune_locked()

    @staticmethod
    def _event_title(entries: list[tuple[str, str]]) -> str:
        """由本段条目的 tag 归并出标题事件类型（如 [建仓·止损] → 建仓）。"""
        labels: list[str] = []
        for tag, _ in entries:
            label = str(tag or "").strip().strip("[]").strip()
            if "·" in label:
                label = label.split("·", 1)[0].strip()
            if not label:
                label = "事件"
            if label not in labels:
                labels.append(label)
        return "|".join(labels) if labels else "事件"

    def emit(self, entries: list[tuple[str, str]], level: str = "info") -> bool:
        """entries: [(tag, text), ...]；写入关键日志文件并同步输出到普通日志。"""
        if not self.enabled:
            return False
        if not entries:
            return True
        ts = bj_time_str()
        lines = [f"{ts}（北京时间） | {self.bot_label} | {tag} | {text}" for tag, text in entries]
        header = f"{'-' * 25}{ts} {self._event_title(entries)}{'-' * 25}"
        try:
            with _FileLock(self.lock_path):
                self._rotate_locked()
                payload = ("\n\n" + header + "\n" + "\n".join(lines) + "\n").encode("utf-8")
                fd = os.open(str(self.log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
                try:
                    os.write(fd, payload)
                finally:
                    os.close(fd)
        except Exception as exc:
            logger.warning("[KEY] 写入关键日志文件失败(%s): %s", self.log_path, exc)
        fn = {"error": logger.error, "warning": logger.warning}.get(level, logger.info)
        for ln in lines:
            fn("%s %s", KEY_PREFIX, ln)
        return True

    # ------------------------------------------------------------------ 建仓
    def log_entry(
        self,
        *,
        trade_id: int,
        pair: str,
        is_short: bool,
        leverage: float,
        stake: float,
        notional: float,
        amount: float,
        price: float,
        fee: float,
        stop: float,
        basis_lines: list[str],
        stop_formula: str = "",
        event_time: datetime | None = None,
    ) -> bool:
        if not self.enabled:
            return False
        ts = bj_time_str(event_time)
        direction = "空头(做空)" if is_short else "多头(做多)"
        lev = float(leverage or 1.0)
        entry_lines: list[tuple[str, str]] = [
            (
                "[建仓]",
                f"建仓时间={ts} 交易对={pair} 方向={direction} 杠杆={lev:g}x 保证金={stake:.2f} USDT "
                f"名义金额={notional:.2f} USDT 数量={amount:.6f} 成交价={price:.4f} 手续费={fee:.4f} USDT",
            )
        ]
        if stop is not None and math.isfinite(float(stop)) and price:
            stop = float(stop)
            price_dev = (stop - price) / price if is_short else (price - stop) / price
            margin_loss = price_dev * lev
            extra = f" 公式={stop_formula}" if stop_formula else ""
            entry_lines.append(
                (
                    "[建仓·止损]",
                    f"初始止损价={stop:.4f} 止损价格偏离={-price_dev * 100:+.2f}% "
                    f"止损保证金亏损={-margin_loss * 100:+.2f}%（杠杆 {lev:g}x）{extra}",
                )
            )
        for line in basis_lines or []:
            entry_lines.append(("[建仓·依据]", str(line)))
        ok = self.emit(entry_lines)
        if stop is not None and math.isfinite(float(stop)):
            with self._state_lock:
                self._state["stops"][str(trade_id)] = {"stop": float(stop), "since": ts}
                self._state["pending_entry"].pop(str(trade_id), None)
                self._prune_stops_locked()
                self._save_coin_state()
        return ok

    def _prune_stops_locked(self) -> None:
        stops = self._state.get("stops") or {}
        if len(stops) <= 300:
            return
        # 仅保留最近 300 条（按插入顺序删除最旧）
        for k in list(stops.keys())[: len(stops) - 300]:
            stops.pop(k, None)

    # ------------------------------------------------------------------ 待成交建仓依据（跨重启）
    def save_pending_entry(self, pair: str, info: dict) -> None:
        if not self.enabled:
            return
        try:
            with self._state_lock:
                pend = self._state.setdefault("pending_entry", {})
                pend[str(pair)] = info
                if len(pend) > 20:
                    for k in list(pend.keys())[: len(pend) - 20]:
                        pend.pop(k, None)
                self._save_coin_state()
        except Exception:
            pass

    def pop_pending_entry(self, pair: str) -> dict | None:
        if not self.enabled:
            return None
        try:
            with self._state_lock:
                pend = self._state.get("pending_entry") or {}
                info = pend.pop(str(pair), None)
                if info is not None:
                    self._save_coin_state()
                return info if isinstance(info, dict) else None
        except Exception:
            return None

    # ------------------------------------------------------------------ 调整止损
    def get_stop(self, trade_id: int) -> float | None:
        with self._state_lock:
            rec = (self._state.get("stops") or {}).get(str(trade_id))
            try:
                return float(rec["stop"]) if rec else None
            except Exception:
                return None

    def maybe_log_stop_adjust(
        self,
        *,
        trade_id: int,
        pair: str,
        stop: float | None,
        price: float,
        profit_ratio: float | None,
        profit_abs: float | None,
        trigger_day: str = "",
    ) -> bool:
        if not self.enabled or stop is None or not math.isfinite(float(stop)):
            return False
        stop = float(stop)
        with self._state_lock:
            stops = self._state.setdefault("stops", {})
            rec = stops.get(str(trade_id)) or {}
            prev = rec.get("stop")
            if prev is None:
                stops[str(trade_id)] = {"stop": stop, "since": bj_time_str()}
                self._save_coin_state()
                return False
            prev = float(prev)
            if abs(stop - prev) <= max(1e-9, abs(prev) * 1e-9):
                return False
            stops[str(trade_id)] = {"stop": stop, "since": bj_time_str()}
            self._prune_stops_locked()
            self._save_coin_state()
        delta_pct = (stop - prev) / prev * 100.0 if prev else 0.0
        pct_txt = f"{profit_ratio * 100:+.2f}%" if profit_ratio is not None else "-"
        amt_txt = f"{profit_abs:+.2f} USDT" if profit_abs is not None else "-"
        return self.emit(
            [
                (
                    "[调整止损]",
                    f"调整时间={bj_time_str()} 交易对={pair} 触发参照日线={trigger_day or '-'} "
                    f"当前价={price:.4f} 当前浮盈={pct_txt}（{amt_txt}） "
                    f"调整前止损价={prev:.4f} 调整后止损价={stop:.4f} 止损移动={delta_pct:+.2f}%",
                )
            ]
        )

    # ------------------------------------------------------------------ 平仓 / 非正常平仓
    def is_close_logged(self, trade_id: int) -> bool:
        with self._state_lock:
            return str(trade_id) in (self._state.get("closed") or {})

    def log_close(
        self,
        *,
        trade_id: int,
        pair: str,
        is_short: bool,
        reason: str,
        profit_ratio: float | None,
        profit_abs: float | None,
        exit_price: float | None,
        amount: float | None,
        source: str = "order_filled",
        stop_price: float | None = None,
    ) -> bool:
        if not self.enabled:
            return False
        reason_key = str(reason or "").strip()
        abnormal = reason_key not in self.NORMAL_EXIT_REASONS
        with self._state_lock:
            closed = self._state.setdefault("closed", {})
            if str(trade_id) in closed:
                return False
            closed[str(trade_id)] = {
                "reason": reason_key,
                "abnormal": abnormal,
                "ts": bj_time_str(),
            }
            if len(closed) > 500:
                for k in list(closed.keys())[: len(closed) - 500]:
                    closed.pop(k, None)
            self._save_coin_state()
        ts = bj_time_str()
        direction = "空头(做空)" if is_short else "多头(做多)"
        pct_txt = f"{profit_ratio * 100:+.2f}%" if profit_ratio is not None else "-"
        amt_txt = f"{profit_abs:+.2f} USDT" if profit_abs is not None else "-"
        price_txt = f"{exit_price:.4f}" if exit_price is not None else "-"
        amt_size = f"{amount:.6f}" if amount is not None else "-"
        stop_txt = f" 最近止损价={float(stop_price):.4f}" if stop_price is not None else ""
        if stop_price is None:
            maybe = self.get_stop(trade_id)
            if maybe is not None:
                stop_txt = f" 最近止损价={maybe:.4f}"

        if abnormal:
            desc = self.REASON_DESC.get(
                reason_key, "非策略触发的平仓（外部/未知原因）"
            )
            text = (
                f"发现时间={ts} 交易对={pair} 方向={direction} 盈利百分比={pct_txt} 盈利金额={amt_txt} "
                f"原因={reason_key or '未知'} 成交价={price_txt} 数量={amt_size}{stop_txt} "
                f"说明={desc}；本地 sqlite 由 freqtrade 自动对账同步（exit_reason={reason_key or '未知'}），"
                "关键日志仅记录一次"
            )
            if source != "order_filled":
                text += f" 记录来源={source}"
            return self.emit([("[非正常平仓]", text)], level="warning")

        desc = self.REASON_DESC.get(reason_key, "策略触发平仓")
        text = (
            f"平仓时间={ts} 交易对={pair} 方向={direction} 盈利百分比={pct_txt} 盈利金额={amt_txt} "
            f"原因={reason_key or '未知'} 成交价={price_txt} 数量={amt_size} 平仓依据={desc}{stop_txt}"
        )
        if stop_price is not None and exit_price is not None:
            text += f" 成交价相对止损价滑点={float(exit_price) - float(stop_price):+.4f}"
        if source != "order_filled":
            text += f" 记录来源={source}"
        return self.emit([("[平仓]", text)])

    # ------------------------------------------------------------------ 异常（同类一天一次）
    def exception(self, category: str, message: str, coin: str | None = None) -> bool:
        if not self.enabled:
            return False
        cat = re.sub(r"[^a-zA-Z0-9_]+", "_", str(category or "other")).strip("_") or "other"
        if not self._shared_once(f"exception:{cat}"):
            return False
        text = (
            f"类别={cat} 币种={coin or self.coin} 说明={_truncate(message)}"
            "（同一类问题当日仅记录一次）"
        )
        return self.emit([("[异常]", text)], level="error")

    def once_per_day(self, key: str, tag: str, text: str, level: str = "info") -> bool:
        """通用的同类事件一天一次记录（如未建仓原因）。"""
        if not self.enabled:
            return False
        if not self._shared_once(f"{tag}:{key}"):
            return False
        return self.emit([(tag, text)], level=level)

    # ------------------------------------------------------------------ 自动捕获 ERROR 日志
    def install_error_capture(self) -> None:
        if self._error_handler is not None or not self.enabled:
            return
        handler = KeyLogErrorHandler(self)
        logging.getLogger().addHandler(handler)
        self._error_handler = handler

    def remove_error_capture(self) -> None:
        if self._error_handler is None:
            return
        try:
            logging.getLogger().removeHandler(self._error_handler)
        except Exception:
            pass
        self._error_handler = None


_CAT_RULES: list[tuple[str, re.Pattern]] = [
    (
        "network",
        re.compile(
            r"(networkerror|requesttimeout|exchangenotavailable|ddosprotection|timeout|timed out|"
            r"connection|proxy|ssl|econn|temporarily unavailable|remotedisconnected|readerror|"
            r"网络|代理|连接失败|连接超时|断网)",
            re.I,
        ),
    ),
    (
        "exchange_api",
        re.compile(
            r"(binance|exchange|insufficient|余额不足|invalid api|api-key|signature|"
            r"order|订单|margin|position|杠杆|拒单|429|-1021|-2019|-2015|reduceonly)",
            re.I,
        ),
    ),
    (
        "database",
        re.compile(r"(sqlite|sqlalchemy|database|operationalerror|database is locked|锁库)", re.I),
    ),
    ("model", re.compile(r"(模型|model|sha256|registry|特征)", re.I)),
    ("data", re.compile(r"(数据|csv|kline|ohlcv|funding|fear|greed|行情)", re.I)),
    (
        "strategy",
        re.compile(r"(策略|strategy|stoploss|止损|custom_exit|replay|平仓|成交|信号|滚仓|建仓|对账|闸门|账户)", re.I),
    ),
]


def categorize_error(message: str) -> str:
    text = str(message or "")
    for name, pat in _CAT_RULES:
        if pat.search(text):
            return name
    return "other"


class KeyLogErrorHandler(logging.Handler):
    """把普通日志里的 ERROR/CRITICAL（框架或自身未预期报错）归类记录到关键日志（同类一天一次）。"""

    def __init__(self, keylog: KeyLogger):
        super().__init__(level=logging.ERROR)
        self.keylog = keylog

    def emit(self, record: logging.LogRecord) -> None:  # pragma: no cover - 由日志系统调用
        try:
            if record.name == logger.name or record.name.startswith("user_data.common.keylog"):
                return
            msg = record.getMessage()
            if KEY_PREFIX in msg or "[ALERT]" in msg:
                return
            if record.exc_info:
                try:
                    exc_tail = logging.Formatter().formatException(record.exc_info).strip().splitlines()
                    if exc_tail:
                        msg = f"{msg} | {exc_tail[-1]}"
                except Exception:
                    pass
            self.keylog.exception(categorize_error(msg), msg)
        except Exception:
            pass
