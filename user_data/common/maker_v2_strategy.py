"""Maker v2（合约版方案 B）策略公共 Mixin。

为 4 个策略（Btc/Other/Htx/Bitget，覆盖 10 个 live 进程）提供统一的：
- 入场：T+1 00:00 UTC 以 Binance USDT-M 永续开盘价 × (1∓d) 挂 post-only 限价（custom_entry_price）；
  当日有效，次日 00:00 UTC 撤单（ft_check_timed_out 覆盖配置的短超时，未成交不补单）；
- 出场：交易所 stop_market 动态止损（stoploss_on_exchange），custom_stoploss 按
  maker_v2.target_stop_for_trade 计算绝对止损价并换算为负值相对距离；
- 规则层：gate_skip（ETH/BNB 按 BTC 日线 T 日 trend 过滤）；SOL threshold_q 已写入 meta 阈值；
- 信号数据源：HTX/Bitget 用各自交易所日线/资金费 CSV（按交易所自身时间划分，v2_signal_from_csv=False）；
- 日志：maker 挂单/成交、交易所止损单号与触发价（[ENTRY]/[STOP]）；
- 关键日志：入场依据/止损调整使用 v2 口径（初始止损、棘轮规则、限价挂单、gate_skip）。

策略类需实现 `_v2_entry()`（返回当前 live fold entry）与 `_v2_signal_symbol()`（Binance 永续 symbol）。
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from user_data.common import maker_v2

logger = logging.getLogger(__name__)


def _naive_day(ts) -> pd.Timestamp:
    t = pd.Timestamp(ts)
    if t.tzinfo is not None:
        t = t.tz_convert("UTC").tz_localize(None)
    return t.normalize()


class MakerV2Mixin:
    """与 IStrategy 混用：必须置于 IStrategy 之前（MRO）。"""

    # 是否用 Binance 日线 CSV 作为信号数据源（HTX/Bitget 策略置 True）
    v2_signal_from_csv: bool = False
    # 交易所止损触发价类型（Binance/Bitget 用 mark；HTX 无 mapping 不设置）
    v2_stoploss_price_type: str | None = None
    # 交易所止损单刷新检查间隔（秒）
    v2_stoploss_refresh_sec: int = 30
    # 入场限价单 time-in-force（Binance/Bitget 用 PO；HTX 仅 GTC）
    v2_entry_tif: str = "PO"
    # 止损单类型（market -> stop_market；HTX 不支持 stop_market，交易所层自动退化为 stop-limit）
    v2_stoploss_order_type: str = "market"
    # 会话日相对 UTC 偏移小时（Binance/Bitget=0；HTX 永续日界为北京时间 00:00 = UTC 16:00 → 8）
    v2_session_offset_hours: float = 0.0
    # 回测口径（与 qlib 对齐）：maker/taker 分开计费；严格穿越成交 + 出场 0.01% 滑点
    v2_fee_maker: float | None = None
    v2_fee_taker: float | None = None
    v2_backtest_parity: bool = False
    v2_exit_slippage: float = 0.0001

    # ------------------------------------------------------------ 初始化
    def _v2_entry(self) -> dict:  # pragma: no cover - 子类实现
        raise NotImplementedError

    def _v2_signal_symbol(self) -> str:  # pragma: no cover - 子类实现
        raise NotImplementedError

    def _v2_init(self, config: dict) -> None:
        self._v2 = maker_v2.V2Config.from_entry(self._v2_entry())
        self._v2_signal_ok = True
        self._v2_signal_msg = ""
        self._v2_open_ok = True
        self._v2_open_msg = ""
        self._v2_today_open_val: float | None = None
        self._v2_sync_ok_day: str | None = None
        self._v2_sync_fail_ts: float = 0.0
        self._v2_sync_msg: str = ""
        self._v2_exit_day: dict[str, str] = {}
        self._v2_last_state: dict[int, dict] = {}
        self._signal_ctx = getattr(self, "_signal_ctx", {}) or {}
        self._v2_order_sig: dict[tuple, tuple] = {}
        self._v2_stop_log_last: dict[int, float] = {}
        self._v2_funding_csv_override: Path | None = None
        self._v2_monitor = None
        self._v2_monitor_pause: str = ""
        self._v2_entry_window_min = float(
            config.get(
                "btc_v2_entry_window_min",
                config.get("ds_v2_entry_window_min",
                          config.get("v2_entry_window_min", 30.0)),
            )
            or 30.0
        )
        try:
            sym = str(self._v2_signal_symbol() or "").upper()
        except Exception:
            sym = ""
        base_dir = Path(getattr(self, "_funding_csv", config.get("ds_funding_csv", ""))).parent
        self._v2_btc_csv = base_dir / "binance_1d_BTCUSDT.csv"
        self._v2_coin_csv = base_dir / f"binance_1d_{sym}.csv" if sym else None
        self._v2_signal_from_csv = bool(self.v2_signal_from_csv)
        if self._v2 is not None and self._v2_signal_from_csv and sym:
            self._v2_funding_csv_override = base_dir / f"binance_funding_rate_{sym}.csv"
        if self._v2 is not None:
            # v2 关闭旧 exit_signal/custom_exit 逻辑，仅保留交易所止损
            self.use_exit_signal = False
            self.use_custom_stoploss = True
            legacy = dict(getattr(self, "order_types", {}) or {})
            legacy.update({
                "entry": "limit",
                "exit": "market",
                "stoploss": self.v2_stoploss_order_type,
                "stoploss_on_exchange": True,
                "stoploss_on_exchange_interval": int(self.v2_stoploss_refresh_sec),
                "emergency_exit": "market",
                "force_exit": "market",
                "force_entry": "market",
            })
            if self.v2_stoploss_price_type:
                legacy["stoploss_price_type"] = self.v2_stoploss_price_type
            else:
                legacy.pop("stoploss_price_type", None)
            self.order_types = legacy
            self.order_time_in_force = {"entry": self.v2_entry_tif, "exit": "GTC"}

    def _v2_funding_path(self) -> Path:
        """特征计算/新鲜度检查使用的资金费 CSV（HTX/Bitget v2 模式用 Binance 资金费）。"""
        ov = getattr(self, "_v2_funding_csv_override", None)
        if ov is not None and getattr(self, "_v2", None) is not None:
            return Path(ov)
        return Path(self._funding_csv)

    def _v2_monitor_obj(self):
        """懒加载 dry-run/实盘监控器（阈值见 2026-12-31_Maker执行_实盘配置与监控.md §5）。"""
        if self._v2_monitor is None:
            try:
                from user_data.common.v2_monitor import V2Monitor
                data_dir = Path(self._funding_csv).parent
                self._v2_monitor = V2Monitor(data_dir, dry_run=bool(self.config.get("dry_run", True)))
            except Exception:
                logger.debug("[V2MON] 监控器初始化失败", exc_info=True)
                return None
        return self._v2_monitor

    # ------------------------------------------------------------ 会话日/时区钩子（HTX/Bitget 覆盖）
    def _v2_day_of(self, ts):
        """时间戳 → 所属交易所会话日（date）。默认按 UTC 自然日。"""
        t = pd.Timestamp(ts)
        if t.tzinfo is None:
            t = t.tz_localize("UTC")
        else:
            t = t.tz_convert("UTC")
        return t.date()

    def _v2_day_start_utc(self, day) -> pd.Timestamp:
        """会话日 day 的起点（tz-aware UTC 时间戳）。默认 UTC 00:00。"""
        return pd.Timestamp(day, tz="UTC")

    def _v2_minutes_since_day_start(self, ts) -> float:
        """时间戳距所属会话日 00:00 的分钟数。"""
        t = pd.Timestamp(ts)
        if t.tzinfo is None:
            t = t.tz_localize("UTC")
        else:
            t = t.tz_convert("UTC")
        return t.hour * 60 + t.minute + t.second / 60.0

    def _v2_tz_name(self) -> str:
        return "UTC"

    def _v2_tz_label(self) -> str:
        return "UTC收盘"

    def _v2_exchange_label(self) -> str:
        return "Binance"

    def _v2_load_today_open(self, pair: str, day) -> float | None:
        """获取会话日 day 的日线开盘价（默认 Binance 永续 1d；HTX/Bitget 用各自交易所日线）。"""
        symbol = self._v2_pair_symbol(pair)
        px, _ = maker_v2.today_open_binance(symbol, proxy=self._update_proxy)
        return px

    def _v2_apply_backtest_fee(self, trade) -> None:
        """回测（与 qlib 对齐）：入场 maker 费率、出场 taker 费率分开计费。"""
        if self._v2 is None or not self._is_backtest():
            return
        mo, tk = self.v2_fee_maker, self.v2_fee_taker
        if mo is None or tk is None:
            return
        try:
            if float(getattr(trade, "fee_open", 0.0) or 0.0) == float(mo) and \
                    float(getattr(trade, "fee_close", 0.0) or 0.0) == float(tk):
                return
            trade.fee_open = float(mo)
            trade.fee_close = float(tk)
            trade.recalc_trade_from_orders()
        except Exception:
            logger.debug("[ENTRY] 回测费率覆盖失败", exc_info=True)

    # ------------------------------------------------------------ 数据同步（live）
    def _v2_sync_market_data(self) -> None:
        """确保 v2 信号所需 Binance 日线/资金费 CSV 就绪（每日一次；失败节流重试）。"""
        if self._v2 is None or self._is_backtest():
            return
        now = datetime.now(timezone.utc)
        today = now.date().isoformat()
        if self._v2_sync_ok_day == today:
            return
        if time.time() - self._v2_sync_fail_ts < 60:
            return
        expected = (now.date() - timedelta(days=1)).isoformat()
        base_dir = Path(self._funding_csv).parent
        own_sym = ""
        try:
            own_sym = str(self._v2_signal_symbol() or "").upper()
        except Exception:
            own_sym = ""
        symbols: list[str] = []
        if self._v2_signal_from_csv and own_sym:
            symbols.append(own_sym)
        if getattr(self._v2, "gate_skip", False):
            if "BTCUSDT" not in symbols:
                symbols.append("BTCUSDT")
        ok = True
        msgs: list[str] = []
        for sym in symbols:
            p = maker_v2.klines_csv_path(base_dir, sym)
            last = maker_v2.csv_last_date(p)
            if last is None or last < expected:
                try:
                    maker_v2.sync_klines_csv(p, sym, proxy=self._update_proxy)
                except Exception as exc:
                    ok = False
                    msgs.append(f"日线 {sym} 同步失败: {type(exc).__name__}: {exc}")
                    continue
                last = maker_v2.csv_last_date(p)
                if last is None or last < expected:
                    ok = False
                    msgs.append(f"日线 {sym} 仍缺最新(最后={last}, 期望>={expected})")
                else:
                    logger.info("[DATA] Maker v2 已同步 Binance 永续日线 %s 至 %s（最后=%s）", sym, p, last)
        if ok and self._v2_funding_csv_override is not None and own_sym:
            fp = Path(self._v2_funding_csv_override)
            last = maker_v2.csv_last_date(fp)
            if last is None or last < expected:
                try:
                    maker_v2.sync_funding_csv(fp, own_sym, proxy=self._update_proxy)
                except Exception as exc:
                    ok = False
                    msgs.append(f"资金费 {own_sym} 同步失败: {type(exc).__name__}: {exc}")
                else:
                    last = maker_v2.csv_last_date(fp)
                    if last is None or last < expected:
                        ok = False
                        msgs.append(f"资金费 {own_sym} 仍缺最新(最后={last}, 期望>={expected})")
                    else:
                        logger.info("[DATA] Maker v2 已同步 Binance 资金费 %s 至 %s（最后=%s）",
                                    own_sym, fp, last)
        if ok:
            self._v2_sync_ok_day = today
            self._v2_sync_msg = ""
        else:
            self._v2_sync_fail_ts = time.time()
            self._v2_sync_msg = "；".join(msgs)
            self._warn_throttled(
                "v2_sync",
                "[DATA] Maker v2 信号数据同步未完成（将禁用新入场，持仓止损继续管理）: %s",
                self._v2_sync_msg, interval=120,
            )

    def _v2_prepare_df(self, pair: str, df: pd.DataFrame, live: bool) -> pd.DataFrame:
        """HTX/Bitget live：用 Binance 永续 1d CSV 替换信号数据源（UTC 日线）。"""
        if self._v2 is None or not self._v2_signal_from_csv or not live:
            self._v2_signal_ok = True
            return df
        csv = self._v2_coin_csv
        frame = maker_v2.klines_frame(csv, max_rows=1000) if csv is not None else None
        if frame is None or len(frame) < 400:
            self._v2_signal_ok = False
            self._v2_signal_msg = f"Binance 信号数据缺失或不足: {csv}"
            self._warn_throttled(
                "v2_signal_csv", "[SIGNAL] %s（将禁止新入场，持仓止损仍按已加载数据管理）",
                self._v2_signal_msg, interval=600,
            )
            return df
        expected = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
        last = maker_v2.csv_last_date(csv)
        if last is None or last < expected:
            self._v2_signal_ok = False
            self._v2_signal_msg = f"Binance 信号数据未更新: last={last} expect>={expected} ({csv})"
            self._warn_throttled(
                "v2_signal_stale", "[SIGNAL] %s（将禁止新入场）", self._v2_signal_msg, interval=300,
            )
        else:
            self._v2_signal_ok = True
            self._v2_signal_msg = ""
        return frame

    def _v2_apply_gate(self, df: pd.DataFrame, long_ok, short_ok, dates_n):
        """gate_skip：ETH/BNB 按 BTC 日线 T 日 trend 过滤信号（缺失/冲突跳过）。"""
        btc_tr = None
        if self._v2 is not None and self._v2.gate_skip:
            try:
                btc_tr = maker_v2.btc_trend_series(dates_n, self._v2_btc_csv)
            except Exception as exc:
                logger.warning("[SIGNAL] BTC 趋势数据读取失败（gate_skip 将跳过全部信号）: %s", exc)
                btc_tr = None
            if btc_tr is None:
                self._warn_throttled(
                    "v2_btc_csv", "[SIGNAL] 缺少 BTC 日线 CSV（%s），gate_skip 无法判定，跳过全部新信号",
                    self._v2_btc_csv, interval=600,
                )
                long_ok = long_ok & False
                short_ok = short_ok & False
                df["btc_trend"] = np.nan
            else:
                arr = np.asarray(btc_tr, dtype=float)
                finite = np.isfinite(arr)
                long_ok = long_ok & finite & (arr > 0)
                short_ok = short_ok & finite & (arr < 0)
                df["btc_trend"] = arr
        return df, long_ok, short_ok

    def _v2_bt_extra(self, df: pd.DataFrame, dates_naive) -> dict:
        """构建止损重放所需数组（dates_np / ma_stop / atr_pct / close）。"""
        cfg = self._v2
        ma_period = cfg.ma_period if cfg is not None else 6
        atr_window = cfg.atr_window if cfg is not None else 14
        close = df["close"].to_numpy(dtype=float)
        high = df["high"].to_numpy(dtype=float)
        low = df["low"].to_numpy(dtype=float)
        ma_stop = pd.Series(close).rolling(int(ma_period)).mean().to_numpy(dtype=float)
        atr_pct = maker_v2.atr_pct_series(high, low, close, window=int(atr_window))
        dates_np = pd.to_datetime(pd.Series(dates_naive)).to_numpy(dtype="datetime64[ns]")
        return {
            "dates_np": dates_np,
            "ma_stop": ma_stop,
            "atr_pct": atr_pct,
            "close": close,
        }

    # ------------------------------------------------------------ 入场价 / 超时 / 闸门
    def _v2_today_open(self, pair: str, today) -> float | None:
        key = f"v2|{pair}|{today.isoformat()}"
        if self._day_open_cache is not None and self._day_open_cache[0] == key:
            return self._day_open_cache[1]
        now_ts = time.time()
        if (
            self._day_open_last_try is not None
            and self._day_open_last_try[0] == key
            and now_ts - self._day_open_last_try[1] < 300
        ):
            return None
        self._day_open_last_try = (key, now_ts)
        try:
            symbol = self._v2_pair_symbol(pair)
            px = self._v2_load_today_open(pair, today)
            if px is not None:
                self._day_open_cache = (key, px)
                logger.info(
                    "[ENTRY] 已获取 %s %s 今日(%s %s) 日线开盘价 %.6f",
                    self._v2_exchange_label(), symbol, today.isoformat(),
                    self._v2_tz_name(), float(px),
                )
                return float(px)
            logger.warning(
                "[ENTRY] %s %s 今日(%s %s) 日线开盘价尚未就绪（5 分钟后重试）",
                self._v2_exchange_label(), symbol, today.isoformat(), self._v2_tz_name(),
            )
        except Exception as exc:
            logger.warning("[ENTRY] 获取 %s 今日开盘价失败（5 分钟后重试）: %s",
                           self._v2_exchange_label(), exc)
        return None

    def _v2_pair_symbol(self, pair: str) -> str:
        try:
            base, rest = str(pair).split("/", 1)
            quote = rest.split(":")[0]
            return f"{base}{quote}".upper()
        except Exception:
            return str(self._v2_signal_symbol() or "").upper()

    def custom_entry_price(self, pair: str, trade, current_time: datetime,
                           proposed_rate: float, entry_tag: str | None, side: str,
                           **kwargs) -> float:
        if self._v2 is None:
            return proposed_rate
        if trade is not None:
            # replace 模式不再重算价格
            return proposed_rate
        d = float(self._v2.d)
        if self._is_backtest():
            # 回测：proposed_rate 即 T+1 日线开盘价
            O = float(proposed_rate)
            price = O * (1.0 - d) if side == "long" else O * (1.0 + d)
            self._v2_open_ok = True
            return price
        ct = pd.Timestamp(current_time)
        if ct.tzinfo is None:
            ct = ct.tz_localize("UTC")
        today = self._v2_day_of(ct)
        O = self._v2_today_open(pair, today)
        if O is None or not np.isfinite(O) or O <= 0:
            self._v2_open_ok = False
            self._v2_open_msg = (
                f"未获取到 {self._v2_exchange_label()} {self._v2_pair_symbol(pair)} 今日开盘价"
            )
            self._warn_throttled(
                "v2_open_missing", "[ENTRY] %s 未能获取 T+1 开盘价（本次不挂单，等待重试）",
                pair, interval=300,
            )
            return float(proposed_rate)
        self._v2_open_ok = True
        self._v2_open_msg = ""
        self._v2_today_open_val = float(O)
        price = float(O) * (1.0 - d) if side == "long" else float(O) * (1.0 + d)
        logger.info(
            "[ENTRY] %s Maker v2 限价 %s：T+1 开盘价=%.6f × (1%s%.4g%%) = %.6f（post-only，当日有效至 24:00 %s）",
            pair, "做多" if side == "long" else "做空", float(O),
            "-" if side == "long" else "+", d * 100.0, price, self._v2_tz_name(),
        )
        return price

    def adjust_entry_price(self, trade, order, pair: str, current_time: datetime,
                           proposed_rate: float, current_order_rate: float,
                           entry_tag: str | None, side: str, **kwargs):
        if self._v2 is None:
            return current_order_rate
        # 未成交单在当日 24:00 由 check_entry_timeout 撤单，不追价重挂
        return current_order_rate

    def check_entry_timeout(self, pair: str, trade, order, current_time: datetime,
                            **kwargs) -> bool:
        if self._v2 is None:
            return False
        try:
            if order.ft_order_side != trade.entry_side:
                return False
            od = pd.Timestamp(order.order_date_utc)
            if od.tzinfo is None:
                od = od.tz_localize("UTC")
            deadline = self._v2_day_start_utc(self._v2_day_of(od)) + pd.Timedelta(days=1)
            ct = pd.Timestamp(current_time)
            if ct.tzinfo is None:
                ct = ct.tz_localize("UTC")
            if ct >= deadline:
                logger.info(
                    "[ENTRY] %s 限价单已过当日有效截止(%s %s)，触发撤单（未成交不补单）",
                    pair, deadline.strftime("%Y-%m-%d %H:%M"), self._v2_tz_name(),
                )
                mon = self._v2_monitor_obj()
                if mon is not None:
                    mon.record_entry_unfilled(self, order)
                return True
        except Exception as exc:
            logger.warning("[ENTRY] 判断限价单超时失败: %s", exc)
        return False

    def ft_check_timed_out(self, trade, order, current_time: datetime) -> bool:
        """v2 模式忽略配置的短 unfilledtimeout.entry，统一按当日 24:00 UTC 失效。"""
        if self._v2 is not None and order.ft_order_side == trade.entry_side:
            return self.check_entry_timeout(
                pair=trade.pair, trade=trade, order=order, current_time=current_time)
        return super().ft_check_timed_out(trade, order, current_time)

    def _v2_exited_today(self, pair: str, today) -> bool:
        day_s = today.isoformat()
        if self._v2_exit_day.get(pair) == day_s:
            return True
        try:
            from freqtrade.persistence import Trade
            start = self._v2_day_start_utc(today).tz_localize(None).to_pydatetime()
            for tr in Trade.get_trades_proxy(is_open=False, close_date=start):
                cd = getattr(tr, "close_date", None)
                if cd is not None and self._v2_day_of(cd) == today:
                    return True
        except Exception as exc:
            logger.debug("[ENTRY] 查询当日已平仓交易失败（仅用内存记录）: %s", exc)
        return False

    def _v2_confirm_trade_entry(self, pair: str, rate: float, current_time: datetime,
                                side: str, amount: float) -> bool:
        """Maker v2 入场闸门：信号生效日=T+1、开盘价已取得、挂单时间窗、当日平仓不再入场。"""
        try:
            ct = pd.Timestamp(current_time)
            if ct.tzinfo is None:
                ct = ct.tz_localize("UTC")
            else:
                ct = ct.tz_convert("UTC")
            today = self._v2_day_of(ct)
            today_str = today.isoformat()
            ctx = self._signal_ctx or {}
            if not self._v2_signal_ok:
                return self._v2_reject_entry(pair, side, rate, f"信号数据未就绪: {self._v2_signal_msg}")
            eff_day = str(ctx.get("eff_day") or "")
            if eff_day != today_str:
                return self._v2_reject_entry(
                    pair, side, rate,
                    f"信号生效日不匹配（eff_day={eff_day or '缺失'} 今日={today_str}，等待 T 日收盘后再挂单）",
                )
            if not self._v2_open_ok:
                return self._v2_reject_entry(pair, side, rate, f"入场开盘价缺失: {self._v2_open_msg}")
            mon = self._v2_monitor_obj()
            if mon is not None:
                mon.record_signal(self, ctx)
            if getattr(self, "_v2_monitor_pause", ""):
                return self._v2_reject_entry(
                    pair, side, rate, f"监控暂停开新仓: {self._v2_monitor_pause}")
            mins = self._v2_minutes_since_day_start(ct)
            if self._v2_entry_window_min > 0 and mins > self._v2_entry_window_min:
                return self._v2_reject_entry(
                    pair, side, rate,
                    f"超过 T+1 00:00 {self._v2_tz_name()} 挂单窗口（当前 00:00 后 {mins:.1f} 分钟 > "
                    f"{self._v2_entry_window_min:g} 分钟），不追单",
                )
            if self._v2_exited_today(pair, today):
                return self._v2_reject_entry(pair, side, rate, "当日已平仓（按 qlib 规则当日不再入场）")
            self._last_gate_info = {
                "allow": True,
                "action": "v2_limit",
                "reason": (
                    f"Maker v2 T+1 限价挂单：多 O×(1-{self._v2.d_pct:g}%)/空 O×(1+{self._v2.d_pct:g}%)，"
                    f"当日有效至 24:00 {self._v2_tz_name()}"
                ),
                "today_open": self._v2_today_open_val,
            }
            try:
                self._save_pending_entry(pair, rate, side, amount, current_time)
            except Exception:
                pass
            return True
        except Exception as exc:
            logger.warning("[ENTRY] Maker v2 入场确认异常（拒绝本次入场）: %s", exc)
            return False

    def _v2_reject_entry(self, pair: str, side: str, rate: float, reason: str) -> bool:
        self._warn_throttled(
            f"v2_reject_{reason[:24]}", "[ENTRY] 拒绝入场 %s %s 价格=%.6f：%s",
            pair, side, float(rate), reason, interval=120,
        )
        try:
            self._log_not_entered(f"v2_{side}_{reason[:16]}", pair, side, rate, reason,
                                  self._v2_today_open_val)
        except Exception:
            pass
        return False

    # ------------------------------------------------------------ 止损（交易所 stop_market）
    def _v2_target_state(self, pair: str, trade, upto_idx: int | None = None) -> dict | None:
        if self._v2 is None:
            return None
        data = self._bt_data.get(pair)
        if not data:
            return None
        try:
            st = maker_v2.target_stop_for_trade(
                data, trade, self._v2, upto_idx=upto_idx,
                session_offset_hours=float(self.v2_session_offset_hours or 0.0),
            )
        except Exception as exc:
            self._warn_throttled(
                f"v2_stop_err_{trade.id}", "[STOP] 止损重放失败（保持原止损）: %s", exc,
            )
            if getattr(self, "_keylog", None) is not None:
                self._keylog.exception(
                    "strategy", f"止损重放失败(trade={trade.id}): {type(exc).__name__}: {exc}")
            return None
        if st is not None:
            self._v2_last_state[int(trade.id)] = st
        return st

    def custom_stoploss(self, pair: str, trade, current_time: datetime, current_rate: float,
                        current_profit: float, after_fill: bool = False, **kwargs):
        if self._v2 is None:
            return None
        upto = None
        if self._is_backtest():
            data = self._bt_data.get(pair)
            if data is not None and data.get("dates_np") is not None:
                cur_day = np.datetime64(_naive_day(current_time).to_datetime64(), "ns")
                upto = int(np.searchsorted(data["dates_np"], cur_day, side="left")) - 1
                if upto < 0:
                    upto = 0
        st = self._v2_target_state(pair, trade, upto_idx=upto)
        if st is None:
            return None
        S = float(st["stop"])
        lev = float(trade.leverage or getattr(self, "_leverage", 1.0) or 1.0)
        val = maker_v2.stop_ratio_for_custom_stoploss(S, current_rate, bool(trade.is_short), lev)
        if val is None:
            # 价格已穿越目标止损（交易所止损单应已触发），不改止损
            return None
        return val

    # ------------------------------------------------------------ 日志：挂单/止损委托/止损调整
    def _v2_sync_open_trades(self) -> None:
        """每轮循环：输出 Maker 挂单/交易所止损单（单号、触发价）变化，并记录关键日志“调整止损”。"""
        if self._v2 is None or self._is_backtest():
            return
        try:
            from freqtrade.persistence import Trade
            trades = Trade.get_trades_proxy(is_open=True)
        except Exception:
            return
        mon = self._v2_monitor_obj()
        active_ids = set()
        for tr in trades:
            tid = int(tr.id)
            active_ids.add(tid)
            pair = tr.pair
            side_cn = "空头" if tr.is_short else "多头"
            # 1) 未成交 Maker 入场限价单
            try:
                for od in (tr.open_orders or []):
                    sig = ("entry", str(od.order_id), od.safe_price, od.status)
                    if self._v2_order_sig.get((tid, "entry")) != sig:
                        self._v2_order_sig[(tid, "entry")] = sig
                        logger.info(
                            "[ENTRY] %s Maker 限价挂单 trade=%s %s 单号=%s 方向=%s 限价=%.6f 数量=%.6f "
                            "状态=%s（当日有效至 24:00 UTC，未成交撤单不补单）",
                            pair, tid, side_cn, od.order_id, od.side,
                            float(od.safe_price or 0.0), float(od.amount or 0.0), od.status,
                        )
            except Exception as exc:
                logger.debug("[ENTRY] 扫描挂单失败: %s", exc)
            # 2) 交易所止损委托
            try:
                for slo in (tr.open_sl_orders or []):
                    sig = ("stop", str(slo.order_id), slo.safe_price, slo.status)
                    if self._v2_order_sig.get((tid, "stop")) != sig:
                        self._v2_order_sig[(tid, "stop")] = sig
                        logger.info(
                            "[STOP] %s 交易所止损委托 trade=%s %s 单号=%s 触发价=%.6f 数量=%.6f "
                            "类型=stop_market(%s) 规则=%s",
                            pair, tid, side_cn, slo.order_id, float(slo.safe_price or 0.0),
                            float(slo.amount or 0.0),
                            (self.order_types.get("stoploss_price_type") or "last"),
                            self._v2.stop_variant,
                        )
            except Exception as exc:
                logger.debug("[STOP] 扫描止损委托失败: %s", exc)
            # 3) 关键日志：止损价变化（调整止损）
            if tr.has_open_position and getattr(self, "_keylog", None) is not None:
                st = self._v2_target_state(pair, tr)
                if st is not None:
                    try:
                        data = self._bt_data.get(pair) or {}
                        close = data.get("close")
                        px = float(close[-1]) if close is not None and len(close) else float(tr.open_rate)
                        dates = data.get("dates") or []
                        j = min(int(st.get("upto_idx", len(dates) - 1)), len(dates) - 1)
                        trig_day = pd.Timestamp(dates[j]).strftime("%Y-%m-%d") if j >= 0 and dates else ""
                        self._keylog.maybe_log_stop_adjust(
                            trade_id=tid, pair=pair, stop=float(st["stop"]), price=px,
                            profit_ratio=float(tr.calc_profit_ratio(px)),
                            profit_abs=float(tr.calc_profit(px)),
                            trigger_day=trig_day,
                        )
                    except Exception as exc:
                        self._keylog.exception(
                            "strategy", f"调整止损关键日志失败(trade={tid}): {type(exc).__name__}: {exc}")
                    if mon is not None:
                        mon.check_stop_consistency(self._alert, tr, float(st["stop"]))
        mon = self._v2_monitor_obj()
        if mon is not None:
            mon.observe(self, getattr(self, "_alert", None))
        # 清理已平仓 trade 的缓存
        for key in list(self._v2_order_sig.keys()):
            if key[0] not in active_ids:
                self._v2_order_sig.pop(key, None)
        for tid in list(self._v2_last_state.keys()):
            if tid not in active_ids:
                self._v2_last_state.pop(tid, None)
                self._v2_stop_log_last.pop(tid, None)

    def _v2_log_fill(self, pair: str, trade, order, current_time: datetime) -> None:
        """成交回报补充日志：Maker 限价成交 / 交易所止损成交（含单号、触发价、滑点）。"""
        if self._v2 is None:
            return
        try:
            side_cn = "空头" if trade.is_short else "多头"
            mon = self._v2_monitor_obj()
            if order.ft_order_side == trade.entry_side:
                if mon is not None:
                    mon.record_entry_filled(self, trade, current_time)
                px = float(order.safe_price or order.safe_placement_price or 0.0)
                logger.info(
                    "[ENTRY] %s Maker 限价成交 trade=%s %s 单号=%s 成交价=%.6f 数量=%.6f "
                    "限价=%.6f 成交额=%.2f USDT",
                    pair, int(trade.id), side_cn, order.order_id, px,
                    float(order.safe_filled or order.filled or 0.0),
                    float(order.safe_placement_price or 0.0),
                    float(order.safe_cost or 0.0),
                )
            elif order.ft_order_side == "stoploss":
                st = self._v2_last_state.get(int(trade.id)) or {}
                trig = float(order.safe_price or order.price or st.get("stop") or 0.0)
                fill = float(order.safe_price or 0.0)
                if mon is not None:
                    mon.record_exit(int(trade.id), float(st.get("stop") or trig), fill)
                logger.info(
                    "[STOP] ===== 交易所止损成交 %s =====",
                    current_time.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                )
                logger.info(
                    "[STOP] %s %s trade=%s 单号=%s 触发价=%.6f 成交价=%.6f 数量=%.6f "
                    "原因=%s 规则=%s",
                    pair, side_cn, int(trade.id), order.order_id, trig, fill,
                    float(order.safe_filled or order.filled or 0.0),
                    trade.exit_reason or "-", self._v2.stop_variant,
                )
            if not trade.is_open:
                try:
                    ct = pd.Timestamp(current_time)
                    self._v2_exit_day[pair] = self._v2_day_of(ct).isoformat()
                except Exception:
                    pass
        except Exception:
            logger.exception("[ENTRY]/[STOP] 成交补充日志输出失败")

    # ------------------------------------------------------------ 止损文案 / 关键日志
    def _v2_stop_text(self) -> str:
        cfg = self._v2
        if cfg is None:
            return ""
        sp = cfg.stop_params
        txt = (f"{cfg.stop_variant}（步进 {cfg.ratchet_step * 100:g}% / 回撤 {cfg.trail_pct * 100:g}%")
        lp = sp.get("loose_profit")
        if lp is not None:
            txt += f"；浮盈≥{float(lp) * 100:g}% 后步进 {cfg.loose_step * 100:g}% / 回撤 {cfg.loose_trail * 100:g}%"
            rk = sp.get("loose_atr_ratchet_k")
            tk = sp.get("loose_atr_trail_k")
            if rk or tk:
                txt += (f"（与 {float(rk or 0) * 100:g}%/{float(tk or 0) * 100:g}% × "
                        f"ATR{cfg.atr_window}% 取大）")
        txt += "）"
        return txt

    def _entry_basis_lines(self, trade, pend: dict, ctx: dict, price: float,
                           stake: float, lev: float) -> list[str]:
        """覆盖策略原 _entry_basis_lines；v2 生效时输出 Maker v2 依据。"""
        if self._v2 is None:
            return [f"旧版入场依据（无 Maker v2 配置）；方向={'空头' if trade.is_short else '多头'}；"
                    f"模型={ctx.get('model') or '-'}"]
        return self._v2_build_entry_basis(trade, pend, ctx, price, stake, lev)

    def _initial_stop_for_entry(self, trade, ctx: dict, price: float) -> tuple[float, str]:
        """覆盖策略原 _initial_stop_for_entry；v2 生效时按 maker_v2.initial_stop 计算 S0。"""
        if self._v2 is None:
            raise RuntimeError("Maker v2 配置缺失，无法计算初始止损")
        cfg = self._v2
        short = bool(trade.is_short)
        E = float(price or trade.open_rate)
        ma6 = ctx.get("ma6") if isinstance(ctx, dict) else None
        try:
            ma6 = float(ma6) if ma6 is not None and np.isfinite(float(ma6)) else float("nan")
        except (TypeError, ValueError):
            ma6 = float("nan")
        ap = ctx.get("atr_pct") if isinstance(ctx, dict) else None
        try:
            ap = float(ap) if ap is not None and np.isfinite(float(ap)) else float("nan")
        except (TypeError, ValueError):
            ap = float("nan")
        stop, init_dist = maker_v2.initial_stop(ma6, E, short, cfg, ap=ap)
        if np.isfinite(ma6):
            if short:
                formula = (f"max(MA{cfg.ma_period} {ma6:.4f}×(1+{cfg.ma_buffer:g}), "
                           f"开仓价 {E:.4f}×(1+{init_dist:g}))")
            else:
                formula = (f"min(MA{cfg.ma_period} {ma6:.4f}×(1-{cfg.ma_buffer:g}), "
                           f"开仓价 {E:.4f}×(1-{init_dist:g}))")
        else:
            formula = f"开仓价 {E:.4f}×({'1+' if short else '1-'}{init_dist:g})（MA 不可用）"
        return float(stop), formula

    def _v2_build_entry_basis(self, trade, pend: dict, ctx: dict, price: float,
                              stake: float, lev: float) -> list[str]:
        """Maker v2 建仓关键日志依据（信号/得分/趋势/规则/挂单/止损/滚仓）。"""
        import math as _math
        lines: list[str] = []
        model = ctx.get("model") or self._model_label()
        signal_day = ctx.get("signal_day") or "-"
        eff_day = ctx.get("eff_day") or "-"
        side_cn = "空头" if trade.is_short else "多头"
        lines.append(
            f"信号日={signal_day}({self._v2_tz_label()}) → 生效日={eff_day}；判定方向={side_cn}；模型={model}；"
            f"入场标签={trade.enter_tag or '-'}；口径=Maker v2(方案{self._v2_plan_text()})"
        )

        def _side(name: str, s_key: str, t_key: str) -> str:
            s, th = ctx.get(s_key), ctx.get(t_key)
            if s is None or th is None:
                return f"{name}: score/门槛缺失（重启后依据快照为空，请参考 [SIGNAL] 日志）"
            try:
                s_f, th_f = float(s), float(th)
                if not (_math.isfinite(s_f) and _math.isfinite(th_f)):
                    return f"{name}: score/门槛非有限值"
            except (TypeError, ValueError):
                return f"{name}: score/门槛异常"
            ok = s_f >= th_f
            return (
                f"{name}: score={s_f:.6f} 门槛={th_f:.6f} 差值={s_f - th_f:+.6f} → "
                f"{'达标' if ok else '未达标'}"
            )

        lines.append(_side("多头", "score_long", "threshold_long"))
        lines.append(_side("空头", "score_short", "threshold_short"))
        trend = ctx.get("trend")
        if trend is not None:
            try:
                tr = float(trend)
                need = "trend<0" if trade.is_short else "trend>0"
                satisfied = (tr < 0) if trade.is_short else (tr > 0)
                lines.append(
                    f"趋势过滤: trend=(ret20+ret30)/2={tr:+.6f}，要求 {need} → "
                    f"{'满足' if satisfied else '不满足'}"
                )
            except (TypeError, ValueError):
                pass
        lines.extend(self._v2_entry_basis_extra(trade, pend, ctx, price))
        if getattr(self, "_sleeve_enabled", False):
            try:
                st = self._sleeve.status()
                lines.append(
                    f"滚仓账本: balance={st.get('balance', '-')} floor={st.get('floor', '-')} "
                    f"cap={st.get('cap', '-')} reserve={st.get('reserve', '-')}；"
                    f"本次保证金={stake:.2f} USDT×{lev:g}x={stake * lev:.2f} USDT"
                )
            except Exception:
                lines.append(f"本次保证金={stake:.2f} USDT×{lev:g}x={stake * lev:.2f} USDT")
        else:
            lines.append(f"本次保证金={stake:.2f} USDT×{lev:g}x={stake * lev:.2f} USDT（未启用滚仓账本）")
        lines.append(
            f"入场原因: {side_cn}信号满足 score≥门槛且趋势条件满足"
            + ("且 BTC 趋势门禁放行" if self._v2.gate_skip else "")
            + f"；T+1 00:00 {self._v2_tz_name()} 挂限价 maker 单（仅挂单成交，未成交不补单、不追价）"
        )
        return lines

    def _v2_plan_text(self) -> str:
        try:
            entry = {}
            fe = self._v2_entry()
            if isinstance(fe, dict):
                entry = fe
            return str(entry.get("plan") or "B")
        except Exception:
            return "B"

    def _v2_entry_basis_extra(self, trade, pend: dict, ctx: dict, price: float) -> list[str]:
        """Maker v2 的入场依据补充行（d/限价/止损规则/gate_skip）。"""
        cfg = self._v2
        if cfg is None:
            return []
        lines: list[str] = []
        side_cn = "空头" if trade.is_short else "多头"
        if cfg.gate_skip:
            bt = ctx.get("btc_trend")
            try:
                btf = float(bt)
                need = "btc_trend<0" if trade.is_short else "btc_trend>0"
                ok = (btf < 0) if trade.is_short else (btf > 0)
                lines.append(
                    f"BTC 趋势门禁(gate_skip): btc_trend(T)=(BTC_ret20+BTC_ret30)/2={btf:+.6f}，"
                    f"要求 {need} → {'满足' if ok else '不满足'}"
                )
            except (TypeError, ValueError):
                lines.append("BTC 趋势门禁(gate_skip): btc_trend 缺失（快照为空，见 [SIGNAL] 日志）")
        elif "threshold_q" in (cfg.rules or {}):
            lines.append(f"规则层: threshold_q={cfg.threshold_q:g}（门槛已写入模型 meta.json）")
        else:
            lines.append("规则层: 无附加规则")
        limit_rate = pend.get("rate") if isinstance(pend, dict) else None
        today_open = ctx.get("today_open")
        lim_txt = f"{float(limit_rate):.6f}" if limit_rate else f"{float(price):.6f}"
        d = cfg.d * 100.0
        side_op = "-" if side_cn == "多头" else "+"
        lines.append(
            f"Maker v2 入场: T+1 00:00 {self._v2_tz_name()} 挂 post-only 限价单，限价={lim_txt}="
            f"{self._v2_exchange_label()} T+1 开盘价×(1{side_op}{d:g}%)，当日有效至 24:00 {self._v2_tz_name()}；"
            f"未成交=漏单撤单不补；日线严格穿越（{'low<限价' if side_cn == '多头' else 'high>限价'}）才成交"
        )
        lines.append(
            f"止损规则: {self._v2_stop_text()}；交易所 stop_market 止损单（reduce-only，"
            f"触发价类型={self.order_types.get('stoploss_price_type') or 'last'}）；"
            f"初始 S0={'max(MA6×(1+ma_buffer), E×(1+4%))' if side_cn == '空头' else 'min(MA6×(1-ma_buffer), E×(1-4%))'}"
            f"（按币种参数），之后仅按已收盘日线棘轮收紧"
        )
        _ = today_open
        return lines
