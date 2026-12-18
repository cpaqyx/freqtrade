"""BTC 日线动态止损策略（qlib user/dynamic_sell_btc 迁移版）。

核心规则（与 qlib `s15_strategy_fixed50_avg2030.py` / `signals.py` / `s4_labels.py` 一致）：
1. 每个滚动折、每个方向用 LightGBM 对 LABEL0 打分（特征顺序、RobustZScore 标准化、best_iter
   均来自 qlib 导出模型）；
2. 固定 top50% 门槛：score >= 该折验证集分数中位数 threshold（可加 threshold_offset 供优化）；
3. 趋势过滤：trend = (ret20 + ret30) / 2，做多 trend > 0，做空 trend < 0；
4. T 日收盘出信号，T+1 开盘建仓；同一时间只持有一笔，持仓期间忽略新信号；1x 全额复利；
5. 平仓仅按 qlib base 动态止损（MA6 与 ±4% 取更优，有利方向每 2% 移动 1%）：
   由 custom_exit + custom_exit_price 精确重放；freqtrade 自带的 ROI/trailing/exit_signal/
   protection/stoploss_on_exchange 全部关闭，避免与 qlib 产生分歧。

回测模式（config: btc_alignment_mode=true）：
- exit 订单类型为 limit，custom_exit_price 可指定 qlib 的精确平仓价（开盘跳空价 / 止损价 / 收盘价）；
- 对齐回测使用合成的 qlib 同源数据（user_data/data_qlib_alignment）与 fee=0.00035。
实盘/dry-run：
- config: btc_model_mode="live"，使用 registry.live 最新模型（annual 2026）；
- exit 订单类型为 market（避免限价不成交）；实盘按真实交易所费率与永续数据运行。
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from freqtrade.enums import RunMode
from freqtrade.strategy import BooleanParameter, DecimalParameter, IStrategy, IntParameter

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from user_data.btc_dynamic_sell.exits import exit_decision  # noqa: E402
from user_data.btc_dynamic_sell.features import compute_all_features  # noqa: E402
from user_data.btc_dynamic_sell.live_data import AuxDataUpdater, resolve_proxy  # noqa: E402
from user_data.btc_dynamic_sell.models import ModelStore, fold_for_date  # noqa: E402

logger = logging.getLogger(__name__)
_FEATURE_CACHE: dict[tuple, dict] = {}


def _naive_utc(ts) -> pd.Timestamp:
    t = pd.Timestamp(ts)
    if t.tzinfo is not None:
        t = t.tz_convert("UTC").tz_localize(None)
    return t.normalize()


class BtcDynamicSell(IStrategy):
    INTERFACE_VERSION = 3

    timeframe = "1d"
    can_short = True
    startup_candle_count = 400

    # ---- 关闭 freqtrade 自带的自动平仓/加仓机制（全部由 qlib 规则接管）----
    use_exit_signal = True          # 必须为 True 才会调用 custom_exit
    exit_profit_only = False
    ignore_roi_if_entry_signal = False
    use_custom_stoploss = False
    trailing_stop = False
    minimal_roi = {"0": 100}        # 10000%，不触发 ROI
    stoploss = -0.99                # 硬止损 99%，仅作最后防线
    position_adjustment_enable = False
    # qlib 只在 T 日收盘产生 T+1 开盘的入场；日内止损后不允许当根 K 线反手/再入场
    allow_same_candle_reverse = False
    # 实盘/仿真需在辅助数据刷新后重新计算信号，故每轮都进入 populate_indicators；
    # 特征计算本身按缓存键（K线范围 + CSV mtime）复用，不会重复计算。
    process_only_new_candles = False
    order_types = {"entry": "market", "exit": "market", "stoploss": "market",
                   "stoploss_on_exchange": False, "emergency_exit": "market",
                   "force_exit": "market", "force_entry": "market"}
    order_time_in_force = {"entry": "GTC", "exit": "GTC"}

    # ---- 可优化参数（默认值 = qlib params.yaml，回测对齐时保持默认）----
    # 注意：ma_period / ma_buffer / initial_stop_pct / ratchet_step / trail_pct 直接进入 qlib
    # label 的模拟规则（s4_labels.simulate）；修改它们必须重新生成 label 并重训全部滚动折模型
    # （见 scripts/btc_dynamic_sell/optimize_label_params.py），不能只改本策略参数。
    # threshold_offset / trend_lookback_a/b / use_trend_filter 只作用于信号过滤，不改变 label。
    ma_period = IntParameter(3, 15, default=6, space="buy")
    ma_buffer = DecimalParameter(0.0, 0.001, default=0.0001, decimals=4, space="buy")
    initial_stop_pct = DecimalParameter(0.01, 0.10, default=0.04, decimals=3, space="buy")
    ratchet_step = DecimalParameter(0.01, 0.10, default=0.02, decimals=3, space="buy")
    trail_pct = DecimalParameter(0.005, 0.05, default=0.01, decimals=3, space="buy")
    threshold_offset = DecimalParameter(-0.01, 0.01, default=0.0, decimals=4, space="buy")
    trend_lookback_a = IntParameter(5, 60, default=20, space="buy")
    trend_lookback_b = IntParameter(5, 60, default=30, space="buy")
    use_trend_filter = BooleanParameter(default=True, space="buy")

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self._alignment = bool(config.get("btc_alignment_mode", False))
        self.order_types = dict(self.order_types)
        self.order_types["exit"] = "limit" if self._alignment else "market"
        self._store = ModelStore(config.get("btc_model_root"))
        self._scheme = str(config.get("btc_scheme", "annual"))
        self._model_mode = str(config.get("btc_model_mode", "rolling"))

        def _resolve(key: str, default: str) -> Path:
            val = Path(config.get(key, default))
            return val if val.is_absolute() else ROOT / val

        self._funding_csv = _resolve(
            "btc_funding_csv", "user_data/data_qlib/funding_rate_BTCUSDT.csv")
        self._fear_greed_csv = _resolve(
            "btc_fear_greed_csv", "user_data/data_qlib/fear_greed_index.csv")
        self._bt_data: dict[str, dict] = {}
        # 实盘辅助数据自动刷新（资金费/恐慌贪婪），默认开启；回测不会启动
        self._auto_update = bool(config.get("btc_auto_update", True))
        self._update_interval = float(config.get("btc_update_interval_sec", 900))
        self._update_proxy = resolve_proxy(config)
        self._aux_updater: AuxDataUpdater | None = None
        self._aux_updater_ready = False

    # ------------------------------------------------------------------ 实盘数据自动刷新
    def _ensure_live_updater(self) -> None:
        if self._aux_updater_ready or not self._auto_update:
            return
        self._aux_updater_ready = True
        data_dir = self._funding_csv.parent
        updater = AuxDataUpdater(data_dir, proxy=self._update_proxy,
                                 interval_sec=self._update_interval)
        try:
            status = updater.sync_once()
            if status is not None:
                logger.info("BtcDynamicSell 启动时辅助数据同步刷新完成: ok=%s", status.get("ok"))
        except Exception as exc:
            logger.warning("BtcDynamicSell 启动时辅助数据刷新失败，将后台重试: %s", exc)
        updater.start()
        self._aux_updater = updater

    @staticmethod
    def _file_sig(path: Path) -> tuple[int, int]:
        try:
            st = path.stat()
            return (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            return (0, 0)

    # ------------------------------------------------------------------ 指标/信号
    def _compute_scores(self, df: pd.DataFrame, features: pd.DataFrame) -> pd.DataFrame:
        """按日期选折（rolling）或固定最新模型（live），返回 score/threshold 列。"""
        out = pd.DataFrame(index=df.index)
        out["score_long"] = np.nan
        out["score_short"] = np.nan
        out["threshold_long"] = np.nan
        out["threshold_short"] = np.nan
        dates = pd.to_datetime(df["date"], utc=True).dt.tz_convert(None)

        if self._model_mode == "live":
            fe = self._store.live_entry
            for sd in ("long", "short"):
                m = self._store.get_side_model(fe["sides"][sd]["dir"], sd)
                out[f"score_{sd}"] = m.predict(features)
                out[f"threshold_{sd}"] = m.threshold
            return out

        folds = self._store.scheme_folds(self._scheme)
        # 按折分块预测，减少重复计算
        for fe in folds:
            mask = (dates >= pd.Timestamp(fe["test_start"])) & (
                dates <= pd.Timestamp(fe["test_end"]) + pd.Timedelta(hours=23, minutes=59))
            if not mask.any():
                continue
            idx = df.index[mask]
            sub = features.loc[idx]
            for sd in ("long", "short"):
                m = self._store.get_side_model(fe["sides"][sd]["dir"], sd)
                out.loc[idx, f"score_{sd}"] = m.predict(sub)
                out.loc[idx, f"threshold_{sd}"] = m.threshold
        return out

    def populate_indicators(self, dataframe: pd.DataFrame, metadata: dict) -> pd.DataFrame:
        pair = metadata["pair"]
        if self._is_live_mode():
            self._ensure_live_updater()
        df = dataframe.copy()
        cache_key = (
            pair, len(df), str(df["date"].iloc[0]), str(df["date"].iloc[-1]),
            self._model_mode, self._scheme,
            str(self._funding_csv), self._file_sig(self._funding_csv),
            str(self._fear_greed_csv), self._file_sig(self._fear_greed_csv),
        )
        cached = _FEATURE_CACHE.get(cache_key)
        if cached is None:
            dates_utc = pd.to_datetime(df["date"], utc=True)
            ohlcv = df[["open", "high", "low", "close", "volume"]].copy()
            ohlcv.index = dates_utc.dt.tz_convert(None)
            features = compute_all_features(ohlcv, self._funding_csv, self._fear_greed_csv)
            features.index = df.index
            scores = self._compute_scores(df, features)
            cached = {
                "features": features,
                "scores": scores,
                "close": df["close"].to_numpy(dtype=float),
                "dates_naive": dates_utc.dt.tz_convert(None).to_numpy(),
            }
            if len(_FEATURE_CACHE) > 6:
                _FEATURE_CACHE.clear()
            _FEATURE_CACHE[cache_key] = cached

        features = cached["features"]
        scores = cached["scores"]
        df = pd.concat([df, features], axis=1)
        df["score_long"] = scores["score_long"].to_numpy()
        df["score_short"] = scores["score_short"].to_numpy()
        df["threshold_long"] = scores["threshold_long"].to_numpy()
        df["threshold_short"] = scores["threshold_short"].to_numpy()

        close = df["close"].astype(float)
        la, lb = int(self.trend_lookback_a.value), int(self.trend_lookback_b.value)
        ret_a = close / close.shift(la) - 1.0
        ret_b = close / close.shift(lb) - 1.0
        trend = (ret_a + ret_b) / 2.0
        df["trend"] = trend

        off = float(self.threshold_offset.value)
        thr_long = df["threshold_long"] + off
        thr_short = df["threshold_short"] + off
        long_ok = (df["score_long"] >= thr_long) & df["score_long"].notna()
        short_ok = (df["score_short"] >= thr_short) & df["score_short"].notna()
        if bool(self.use_trend_filter.value):
            long_ok &= trend > 0
            short_ok &= trend < 0
        # 同一根 K 线多空都满足时按 strength = score - threshold 决胜（qlib tie=strength）
        both = long_ok & short_ok
        if both.any():
            s_long = df["score_long"] - thr_long
            s_short = df["score_short"] - thr_short
            long_ok = long_ok & (~both | (s_long >= s_short))
            short_ok = short_ok & (~both | (s_short > s_long))
        df["enter_long"] = long_ok.fillna(False).astype(int)
        df["enter_short"] = short_ok.fillna(False).astype(int)
        df["enter_tag"] = ""
        df.loc[df["enter_long"] == 1, "enter_tag"] = "qlib_long"
        df.loc[df["enter_short"] == 1, "enter_tag"] = "qlib_short"

        if self._is_live_mode() and len(df) >= 2:
            # 实盘/dry-run：freqtrade 不会像回测那样把信号后移一根 K 线。
            # 最新一行是刚开盘的未完成 K 线，信号应取上一根已收盘 K 线（T 日收盘）的结论。
            for col in ("enter_long", "enter_short", "enter_tag"):
                df.iloc[-1, df.columns.get_loc(col)] = df[col].iloc[-2]

        ma_period = int(self.ma_period.value)
        self._bt_data[pair] = {
            "open": df["open"].to_numpy(dtype=float),
            "high": df["high"].to_numpy(dtype=float),
            "low": df["low"].to_numpy(dtype=float),
            "close": df["close"].to_numpy(dtype=float),
            "ma": close.rolling(ma_period).mean().to_numpy(dtype=float),
            "date_to_idx": {pd.Timestamp(t): i for i, t in enumerate(cached["dates_naive"])},
        }
        return df

    def populate_entry_trend(self, dataframe: pd.DataFrame, metadata: dict) -> pd.DataFrame:
        # 信号已在 populate_indicators 中按 qlib 规则写好（enter_long/enter_short）
        return dataframe

    def populate_exit_trend(self, dataframe: pd.DataFrame, metadata: dict) -> pd.DataFrame:
        # 不使用 exit_signal；平仓全部由 custom_exit 精确控制
        return dataframe

    # ------------------------------------------------------------------ 杠杆
    def leverage(self, pair: str, current_time, current_rate: float, proposed_leverage: float,
                 max_leverage: float, side: str, **kwargs) -> float:
        # 本版本固定 1x（与 qlib 单边 1x 无杠杆一致）
        return 1.0

    # ------------------------------------------------------------------ 平仓（qlib base 止损）
    def _is_backtest(self) -> bool:
        if self._alignment:
            return True
        try:
            return self.dp.runmode == RunMode.BACKTEST
        except Exception:
            return False

    def _is_live_mode(self) -> bool:
        try:
            return self.dp.runmode in (RunMode.LIVE, RunMode.DRY_RUN)
        except Exception:
            return False

    def _stop_params(self) -> dict:
        return {
            "ma_buffer": float(self.ma_buffer.value),
            "initial_stop_pct": float(self.initial_stop_pct.value),
            "ratchet_step": float(self.ratchet_step.value),
            "trail_pct": float(self.trail_pct.value),
        }

    def _exit_plan(self, pair: str, trade, current_time, current_rate=None):
        data = self._bt_data.get(pair)
        if data is None:
            return None
        e = data["date_to_idx"].get(_naive_utc(trade.open_date_utc))
        k = data["date_to_idx"].get(_naive_utc(current_time))
        if e is None or k is None or e < 1 or k < e:
            return None
        backtest = self._is_backtest()
        try:
            return exit_decision(
                data, e, k, bool(trade.is_short), self._stop_params(), backtest,
                cur_rate=None if backtest else current_rate,
                entry_price=float(trade.open_rate))
        except (ValueError, ZeroDivisionError):
            return None

    def custom_exit(self, pair: str, trade, current_time, current_rate, current_profit, **kwargs):
        plan = self._exit_plan(pair, trade, current_time, current_rate)
        if plan is None:
            return None
        return plan[0]

    def custom_exit_price(self, pair: str, trade, current_time, proposed_rate, current_profit,
                          exit_tag, **kwargs):
        plan = self._exit_plan(pair, trade, current_time, proposed_rate)
        if plan is not None and plan[0] == exit_tag:
            return float(plan[1])
        return proposed_rate
