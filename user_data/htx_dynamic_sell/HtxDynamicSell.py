"""HTX 通用多币种日线动态止损策略（由 qlib dynamic_sell 迁移；币种只由配置决定）。

运行于 HTX USDT 本位永续（全仓 cross）；模型沿用 qlib 导出的 Binance 训练模型（特征定义不变），
仅时间轴改为 HTX 原生 UTC+8 日界（北京时间 00:00 开盘/收盘，对应 UTC 16:00）：
- 策略内部统一使用“会话日标签” = 北京自然日（以 00:00 naive 时间表示）；
- 适配层（freqtrade/exchange/htx.py）把 HTX 1d K 线时间戳平移 +8h 到会话日 00:00；
- 资金费 CSV 按北京时间归属自然日，恐慌贪婪指数按北京时间日期映射；
- 入场闸门/状态文件的“今日”均为北京自然日，日线开盘 = 北京 00:00 = UTC 16:00。

核心规则（与 qlib `s15_strategy_fixed50_avg2030.py` / `signals.py` / `s4_labels.py` 一致）：
1. 每个滚动折、每个方向用 LightGBM 对 LABEL0 打分（特征顺序、RobustZScore 标准化、best_iter
   均来自 qlib 导出模型）；
2. 固定 top50% 门槛：score >= 该折验证集分数中位数 threshold（可加 threshold_offset 供优化）；
3. 趋势过滤：trend = (ret20 + ret30) / 2，做多 trend > 0，做空 trend < 0；
4. T 日收盘出信号，T+1 开盘建仓；同一时间只持有一笔，持仓期间忽略新信号；1x 全额复利；
5. 平仓仅按 qlib base 动态止损（MA6 与 ±4% 取更优，有利方向每 2% 移动 1%）：
   由 custom_exit + custom_exit_price 精确重放；freqtrade 自带的 ROI/trailing/exit_signal/
   protection/stoploss_on_exchange 全部关闭，避免与 qlib 产生分歧。

回测模式（config: ds_alignment_mode=true）：
- exit 订单类型为 limit，custom_exit_price 可指定 qlib 的精确平仓价（开盘跳空价 / 止损价 / 收盘价）；
- 对齐回测使用合成的 qlib 同源数据（user_data/data_qlib_alignment）与 fee=0.00035。
实盘/dry-run：
- config: ds_model_mode="live"，使用 registry.live 最新模型（annual 2026）；
- exit 订单类型为 market（避免限价不成交）；实盘按真实交易所费率与永续数据运行。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
from freqtrade.enums import RunMode
from freqtrade.persistence import Order, Trade
from freqtrade.strategy import BooleanParameter, DecimalParameter, IStrategy, IntParameter

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from user_data.common.keylog import KeyLogger, bj_time_str  # noqa: E402
from user_data.common.sleeve import RollingSleeve  # noqa: E402
from user_data.common import maker_v2  # noqa: E402
from user_data.common.maker_v2_strategy import MakerV2Mixin  # noqa: E402
from user_data.htx_dynamic_sell.alerting import AlertManager, AlertWatcher  # noqa: E402
from user_data.htx_dynamic_sell.entry_gate import evaluate_entry_gate  # noqa: E402
from user_data.htx_dynamic_sell.exits import (  # noqa: E402
    current_stop,
    exit_decision,
    find_first_exit,
)
from user_data.htx_dynamic_sell.features import compute_all_features  # noqa: E402
from user_data.htx_dynamic_sell.live_data import (  # noqa: E402
    AuxDataUpdater,
    bj_now_str,
    check_aux_freshness,
    format_aux_status_lines,
    _htx_exchange,
    resolve_proxy,
)
from user_data.htx_dynamic_sell.models import ModelStore, fold_for_date  # noqa: E402

logger = logging.getLogger(__name__)
_FEATURE_CACHE: dict[tuple, dict] = {}


SESSION_OFFSET = timedelta(hours=8)
_SESSION_OFFSET_TD = pd.Timedelta(hours=8)


def _session_day(ts) -> pd.Timestamp:
    """把任意时间/时间戳映射为 HTX 会话日标签（北京自然日 00:00 naive）。

    兼容两类输入：
    - 原始 HTX 1d K 线时间戳（UTC 16:00 开盘，北京日 D 对应 UTC D-1 16:00）：+8h 后 normalize -> D；
    - 适配层平移后的会话日标签（D 00:00 UTC）：+8h 后 normalize -> 仍为 D。
    """
    t = pd.Timestamp(ts)
    if t.tzinfo is not None:
        t = t.tz_convert("UTC").tz_localize(None)
    return (t + _SESSION_OFFSET_TD).normalize()


def _session_clock(dt: datetime) -> datetime:
    """把真实 UTC 时间转为“会话时钟”（UTC+8 北京墙上时间，仍以 UTC tzinfo 承载）。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc) + SESSION_OFFSET


def _session_days_from_dates(series: pd.Series) -> pd.Series:
    dates_utc = pd.to_datetime(series, utc=True)
    return (dates_utc.dt.tz_convert(None) + _SESSION_OFFSET_TD).dt.normalize()


class HtxDynamicSell(MakerV2Mixin, IStrategy):
    INTERFACE_VERSION = 3

    timeframe = "1d"
    can_short = True
    startup_candle_count = 400
    # Maker v2（合约版方案 B）：HTX 无 mark 触发价映射，止损按最新价触发
    v2_stoploss_price_type = None
    # HTX 永续日界为北京时间 00:00（UTC+8）
    v2_session_offset_hours = 8.0
    # 信号仍用 HTX 本交易所日线/资金费（按交易所自身时间划分）
    v2_signal_from_csv = False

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
    # （见 scripts/other_dynamic_sell/optimize_label_params.py），不能只改本策略参数。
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
        self._alignment = bool(config.get("ds_alignment_mode", False))
        self.order_types = dict(self.order_types)
        self.order_types["exit"] = "limit" if self._alignment else "market"
        self._coin = str(config.get("ds_coin") or "btc").strip().lower()
        self._symbol = str(config.get("ds_symbol") or f"{self._coin.upper()}USDT").strip().upper()
        default_contract = (
            f"{self._symbol[:-4]}-USDT" if self._symbol.endswith("USDT") else self._symbol
        )
        self._contract_code = str(
            config.get("ds_contract_code") or default_contract
        ).strip().upper()
        default_model = (
            "user_data/models/btc_dynamic_sell_btc"
            if self._coin == "btc"
            else f"user_data/models/other_dynamic_sell_{self._coin}"
        )
        model_root = config.get("ds_model_root") or default_model
        self._store = ModelStore(model_root)
        # 方案/折为空时使用 models/<coin>/registry.json 的 live；非空时按配置覆盖（便于切换备选）
        self._scheme = str(config.get("ds_scheme") or "")
        self._fold = str(config.get("ds_fold") or "")
        self._model_mode = str(config.get("ds_model_mode", "rolling"))
        try:
            self._leverage = max(1.0, float(config.get("ds_leverage", 1.0) or 1.0))
        except (TypeError, ValueError):
            self._leverage = 1.0

        def _resolve(key: str, default: str) -> Path:
            val = Path(config.get(key, default))
            return val if val.is_absolute() else ROOT / val

        data_dir = f"user_data/data_htx_live/{self._coin}"
        self._funding_csv = _resolve(
            "ds_funding_csv", f"{data_dir}/funding_rate_{self._symbol}.csv")
        self._fear_greed_csv = _resolve(
            "ds_fear_greed_csv", f"{data_dir}/fear_greed_index.csv")
        self._bt_data: dict[str, dict] = {}
        # 实盘辅助数据自动刷新（资金费/恐慌贪婪），默认开启；回测不会启动
        self._auto_update = bool(config.get("ds_auto_update", True))
        self._update_interval = float(config.get("ds_update_interval_sec", 900))
        self._update_proxy = resolve_proxy(config)
        self._aux_updater: AuxDataUpdater | None = None
        self._aux_updater_ready = False

        # ---- 日志/告警/入场闸门运行时状态 ----
        self._cfg = config
        state_cfg = config.get("ds_live_state_file")
        if state_cfg:
            sp = Path(str(state_cfg))
            self._state_path = sp if sp.is_absolute() else ROOT / sp
        else:
            self._state_path = self._funding_csv.parent / (
                "live_state_dryrun.json" if bool(config.get("dry_run")) else "live_state.json"
            )
        self._alert: AlertManager | None = None
        self._watcher: AlertWatcher | None = None
        self._alert_ready = False
        # ---- 关键事件日志（建仓/调整止损/平仓/非正常平仓/异常/未建仓）----
        self._keylog: KeyLogger | None = None
        self._keylog_ready = False
        self._signal_ctx: dict = {}
        self._last_gate_info: dict = {
            "allow": False, "action": "", "reason": "", "today_open": None,
        }
        self._last_reconcile_ts = 0.0
        self._data_snapshot: dict | None = None
        self._last_data_log_ts = 0.0
        self._last_signal_key: str | None = None
        self._last_account_log_ts = 0.0
        self._account_interval = float(config.get("ds_account_log_interval_sec", 3600))
        self._entry_gate = bool(config.get("ds_entry_gate", True))
        self._gate_max_hours = float(config.get("ds_entry_gate_max_hours", 2.0))
        self._gate_max_deviation = float(config.get("ds_entry_gate_max_deviation", 0.02))
        self._reentry_cooldown_min = float(config.get("ds_reentry_cooldown_min", 30.0))
        self._reentry_max_per_day = int(config.get("ds_reentry_max_per_day", 1))
        self._gate_log_last: tuple[str | None, float] = (None, 0.0)
        self._day_open_cache: tuple[str, float] | None = None
        self._day_open_last_try: tuple[str, float] | None = None
        # ---- 模型有效期/数据质量 ----
        self._model_valid = True
        self._model_expired = False
        self._model_msg = ""
        self._model_check_day = None
        self._model_check_ts = 0.0
        self._aux_fresh_ok = True
        self._aux_fresh_msgs: list[str] = []
        self._aux_check_ts = 0.0
        self._aux_check_sig = None
        self._max_funding_age_hours = float(config.get("ds_max_funding_age_hours", 24.0))
        self._max_fg_age_days = int(config.get("ds_max_fg_age_days", 2))
        self._data_ok = True
        self._data_msg = ""
        self._exit_replay_log_key: str | None = None
        self._warn_log_last: dict[str, float] = {}

        # ---- 按币种独立滚仓保证金账本（live/dry-run；回测不启用）----
        self._sleeve_enabled = bool(config.get("ds_sleeve_enabled", False))
        raw_stake = config.get("stake_amount")
        try:
            sleeve_initial = (
                float(raw_stake)
                if raw_stake is not None and str(raw_stake).strip().lower() != "unlimited"
                else 0.0
            )
        except (TypeError, ValueError):
            sleeve_initial = 0.0
        sleeve_cfg = config.get("ds_sleeve_file")
        if sleeve_cfg:
            sp = Path(str(sleeve_cfg))
            sleeve_path = sp if sp.is_absolute() else ROOT / sp
        else:
            sleeve_path = self._funding_csv.parent / (
                "sleeve_dryrun.json" if bool(config.get("dry_run")) else "sleeve.json"
            )
        self._sleeve = RollingSleeve(
            sleeve_path,
            enabled=self._sleeve_enabled,
            initial=sleeve_initial,
            floor=float(config.get("ds_sleeve_floor", 20.0) or 20.0),
            cap_mult=float(config.get("ds_sleeve_cap_mult", 1.5) or 1.5),
        )
        if self._sleeve_enabled:
            try:
                self._sleeve.ensure()
            except Exception as exc:
                logger.warning("[SLEEVE] 初始化失败: %s", exc)
        # ---- Maker v2（合约版方案 B）执行口径 ----
        self._v2_init(config)

    # ------------------------------------------------------------------ Maker v2 入口 / 会话日钩子
    def _v2_entry(self) -> dict:
        return self._live_entry()

    def _v2_signal_symbol(self) -> str:
        return self._symbol

    def _v2_day_of(self, ts):
        t = pd.Timestamp(ts)
        if t.tzinfo is None:
            t = t.tz_localize("UTC")
        return _session_clock(t.to_pydatetime()).date()

    def _v2_day_start_utc(self, day) -> pd.Timestamp:
        return (pd.Timestamp(day) - SESSION_OFFSET).tz_localize("UTC")

    def _v2_minutes_since_day_start(self, ts) -> float:
        t = pd.Timestamp(ts)
        if t.tzinfo is None:
            t = t.tz_localize("UTC")
        sc = _session_clock(t.to_pydatetime())
        return sc.hour * 60 + sc.minute + sc.second / 60.0

    def _v2_tz_name(self) -> str:
        return "北京时间"

    def _v2_tz_label(self) -> str:
        return "北京日收盘"

    def _v2_exchange_label(self) -> str:
        return "HTX"

    def _v2_load_today_open(self, pair: str, day) -> float | None:
        return self._today_open(pair, day)

    # ------------------------------------------------------------------ 实盘数据自动刷新
    def _ensure_live_updater(self) -> None:
        if self._aux_updater_ready or not self._auto_update:
            return
        self._aux_updater_ready = True
        data_dir = self._funding_csv.parent
        updater = AuxDataUpdater(
            self._funding_csv.parent, proxy=self._update_proxy,
            interval_sec=self._update_interval, on_status=self._on_aux_status,
            funding_path=self._funding_csv, fg_path=self._fear_greed_csv,
            contract_code=self._contract_code,
        )
        self._aux_updater = updater
        try:
            status = updater.sync_once(force=False)
            if status is not None:
                logger.info("HtxDynamicSell 启动时辅助数据检查完成: ok=%s", status.get("ok"))
        except Exception as exc:
            logger.warning("HtxDynamicSell 启动时辅助数据刷新失败，将后台重试: %s", exc)
        updater.start()

    def _ensure_keylog(self) -> None:
        """实盘/dry-run 进程内初始化关键事件日志（幂等；回测不启用）。"""
        if self._keylog_ready or self._is_backtest():
            return
        self._keylog_ready = True
        try:
            self._keylog = KeyLogger(
                self._cfg,
                self._coin,
                prefix="ds",
                file_prefix="ds_htx",
                state_dir=self._funding_csv.parent,
            )
            self._keylog.install_error_capture()
        except Exception as exc:
            logger.warning("[KEY] 关键事件日志初始化失败（不影响交易）: %s", exc)

    def _ensure_alerting(self) -> None:
        """实盘/dry-run 进程内启动告警模块与连通性监控（幂等）。"""
        if self._alert_ready or self._is_backtest():
            return
        self._alert_ready = True
        try:
            self._alert = AlertManager(self._cfg)
            self._watcher = AlertWatcher(self._alert, self._cfg)
            self._watcher.keylog = self._keylog
            self._watcher.install_log_capture()
            self._watcher.start()
        except Exception as exc:
            logger.warning("告警模块初始化失败（不影响交易）: %s", exc)
            if self._keylog is not None:
                self._keylog.exception("other", f"告警模块初始化失败: {type(exc).__name__}: {exc}")

    def _on_aux_status(self, status: dict) -> None:
        """辅助数据检查/更新回调（后台线程）：输出完整 [DATA] 报告。"""
        if self._is_backtest() or self._data_snapshot is None:
            return
        if time.time() - self._last_data_log_ts < 30:
            return
        self._log_data_report(status=status, trigger="数据定时检查")

    def _log_data_report(self, status: dict | None = None, trigger: str = "") -> None:
        snap = self._data_snapshot
        self._last_data_log_ts = time.time()
        if status is None and self._aux_updater is not None:
            status = self._aux_updater.last_status
        logger.info("[DATA] ===== 数据就绪报告 %s（%s）=====", bj_now_str(), trigger or "定时")
        if snap:
            logger.info(
                "[DATA] 日线K线: 最新已收盘 %s（北京日） close=%.2f；当前 %s（北京日）进行中（实时未收盘K线不入数据帧，由实时价跟踪）",
                snap["last_closed"], snap["last_close"], snap["forming"],
            )
            logger.info(
                "[DATA] TA-Lib 指标: %d 列已就绪（%s，末行日期 %s 北京日）",
                snap.get("n_talib", 0), snap.get("feature_state", ""), snap["last_closed"],
            )
        else:
            logger.info("[DATA] 日线K线/TA-Lib: 等待首次特征计算")
        if status:
            for line in format_aux_status_lines(status):
                logger.info("[DATA] %s", line)
        else:
            logger.info("[DATA] 辅助数据(资金费/恐贪): 尚未执行检查")
        logger.info("[DATA] kotecharts 链上数据 / Coin Metrics: 未启用（本策略不使用）")
        if snap:
            g = snap.get("groups") or {}
            logger.info(
                "[DATA] 派生特征: %d 列已全部计算完成（TA-Lib %d + 资金费 %d + 恐慌贪婪 %d）；"
                "模型特征数: long=%s / short=%s；状态=%s",
                snap.get("n_features", 0), g.get("talib", 0), g.get("funding", 0),
                g.get("fear_greed", 0), snap.get("feat_long", "-"),
                snap.get("feat_short", "-"), snap.get("feature_state", ""),
            )
        else:
            logger.info("[DATA] 派生特征: 等待首次特征计算")
        if snap and "data_ok" in snap:
            q_txt = "通过" if snap.get("data_ok") else f"未通过（禁止新入场）: {snap.get('data_msg') or '-'}"
            logger.info("[DATA] 数据质量检查: %s", q_txt)
            if not snap.get("model_valid", True):
                m_txt = f"无效（禁止新入场）: {snap.get('model_msg') or '-'}"
            elif snap.get("model_expired"):
                m_txt = f"已过期（仅告警不拦截，策略继续正常运行）: {snap.get('model_msg') or '-'}"
            else:
                m_txt = "有效"
            logger.info("[DATA] 模型有效期检查: %s", m_txt)

        if self._alert is not None and status:
            if not status.get("ok"):
                errs = "; ".join(status.get("errors") or [])
                self._alert.notify(
                    "aux_update_error",
                    "辅助数据更新失败",
                    f"资金费率/恐慌贪婪数据更新失败，策略将沿用旧数据并自动重试。\n错误: {errs}",
                )
            else:
                self._alert.resolve(
                    "aux_update_error",
                    "辅助数据更新已恢复",
                    "资金费率/恐慌贪婪数据已恢复正常更新。",
                )

    def _live_entry(self) -> dict:
        """当前实盘使用的模型折：配置 ds_scheme/ds_fold 优先，否则 registry.live。"""
        if self._scheme or self._fold:
            return self._store.entry_for(self._scheme or None, self._fold or None)
        return self._store.live_entry

    def _model_feature_counts(self) -> dict:
        try:
            if self._model_mode == "live":
                fe = self._live_entry()
                return {
                    "long": len(self._store.get_side_model(fe["sides"]["long"]["dir"], "long").features),
                    "short": len(self._store.get_side_model(fe["sides"]["short"]["dir"], "short").features),
                }
        except Exception:
            pass
        return {"long": "-", "short": "-"}

    @staticmethod
    def _file_sig(path: Path) -> tuple[int, int]:
        try:
            st = path.stat()
            return (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            return (0, 0)

    def _warn_throttled(self, key: str, msg: str, *args, interval: float = 600.0,
                        level: str = "warning") -> None:
        now = time.time()
        if now - self._warn_log_last.get(key, 0.0) < interval:
            return
        self._warn_log_last[key] = now
        getattr(logger, level)(msg, *args)

    def _model_sig(self) -> tuple:
        """模型/注册表指纹，用于特征缓存 key。"""
        root = self._store.root
        parts: list = [str(root), self._file_sig(root / "registry.json")]
        try:
            if self._model_mode == "live":
                fe = self._live_entry()
                for sd in ("long", "short"):
                    d = root / fe["sides"][sd]["dir"]
                    parts.append((
                        fe["sides"][sd]["dir"],
                        self._file_sig(d / "model.txt"),
                        self._file_sig(d / "meta.json"),
                    ))
            else:
                parts.append(self._scheme or "annual")
        except Exception:
            pass
        return tuple(parts)

    @staticmethod
    def _ohlcv_sig(df: pd.DataFrame, n: int = 60) -> str:
        try:
            arr = df[["open", "high", "low", "close", "volume"]].tail(n).to_numpy(dtype=float)
            return hashlib.sha1(arr.tobytes()).hexdigest()[:16]
        except Exception:
            return "0"

    def _model_feature_names(self) -> list[str]:
        if self._model_mode != "live":
            return []
        try:
            fe = self._live_entry()
            names: set[str] = set()
            for sd in ("long", "short"):
                m = self._store.get_side_model(fe["sides"][sd]["dir"], sd)
                names.update(m.features)
            return sorted(names)
        except Exception:
            return []

    def _validate_live_model(self, now_utc: datetime) -> bool:
        """检查 registry.live 有效期与模型完整性（sha256/特征列），每日检查一次。

        规则：
        - 超出有效期（test_start~test_end）：仅日志 + 每日告警，不拦截交易，策略继续正常运行；
        - 模型加载/sha256/特征列完整性失败：告警并禁止新入场（持仓仍按动态止损规则管理）。
        """
        if self._model_mode != "live":
            self._model_valid = True
            self._model_expired = False
            return True
        day = _session_clock(now_utc).date()
        if self._model_check_day == day:
            if self._model_valid:
                return True
            # 校验失败后每 10 分钟尝试恢复（如替换模型文件），成功则解除告警
            if time.time() - self._model_check_ts < 600:
                return False
        self._model_check_day = day
        self._model_check_ts = time.time()
        expired = False
        load_failed = False
        msg = ""
        info = ""
        try:
            fe = self._live_entry()
            start = pd.Timestamp(fe["test_start"]).date()
            end = pd.Timestamp(fe["test_end"]).date()
            # 加载两侧模型，触发 sha256 与特征列表校验
            for sd in ("long", "short"):
                self._store.get_side_model(fe["sides"][sd]["dir"], sd)
            if not (start <= day <= end):
                expired = True
                msg = (
                    f"实盘模型 ({fe.get('scheme')}/{fe.get('fold')}) 有效期 "
                    f"{start} ~ {end}，当前北京日 {day} 已超出有效期"
                    "（仅告警不拦截，策略继续正常运行；建议尽快重训/导出新折模型并更新 registry.live）"
                )
            else:
                info = (
                    f"模型校验通过: {fe.get('scheme')}/{fe.get('fold')} 有效期 {start} ~ {end}，"
                    "sha256 与特征列正常（长期=%s 短期=%s 个特征）"
                    % (
                        len(self._store.get_side_model(fe["sides"]["long"]["dir"], "long").features),
                        len(self._store.get_side_model(fe["sides"]["short"]["dir"], "short").features),
                    )
                )
        except Exception as exc:
            load_failed = True
            msg = f"模型加载/完整性校验失败: {type(exc).__name__}: {exc}"

        if load_failed:
            self._model_valid = False
            self._model_expired = False
            self._model_msg = msg
            if self._keylog is not None:
                self._keylog.exception("model", msg)
            logger.error("[MODEL] %s", msg)
            if self._alert is not None:
                self._alert.notify(
                    "model_invalid",
                    "实盘模型加载/完整性校验失败（已禁止新入场）",
                    f"{msg}\n已禁止新入场（持仓仍按动态止损规则管理）；"
                    "请重新导出模型并更新 registry.live 或配置 ds_scheme/ds_fold。",
                )
            return self._model_valid

        self._model_valid = True
        self._model_expired = expired
        self._model_msg = msg
        if expired:
            logger.warning("[MODEL] %s", msg)
            if self._alert is not None:
                self._alert.notify(
                    "model_expired",
                    "实盘模型已过期（仅告警，不拦截交易）",
                    f"{msg}\n策略继续正常运行（不禁止新入场）；"
                    "请尽快重训/导出新折模型并更新 registry.live 或配置 ds_scheme/ds_fold。",
                )
        else:
            logger.info("[MODEL] %s", info)
            if self._alert is not None:
                self._alert.resolve(
                    "model_expired", "模型已更新为有效期内版本",
                    "当前实盘模型在有效期内且校验通过。",
                )
        if self._alert is not None:
            self._alert.resolve(
                "model_invalid", "模型完整性校验已恢复",
                "当前实盘模型已通过加载/完整性校验。",
            )
        return self._model_valid

    def _check_aux_fresh(self, now_utc: datetime) -> tuple[bool, list[str]]:
        funding_path = self._v2_funding_path()
        sig = (self._file_sig(funding_path), self._file_sig(self._fear_greed_csv))
        now_ts = time.time()
        if sig == self._aux_check_sig and now_ts - self._aux_check_ts < 300:
            return self._aux_fresh_ok, self._aux_fresh_msgs
        try:
            ok, msgs = check_aux_freshness(
                funding_path, self._fear_greed_csv, now_utc,
                max_funding_age_hours=self._max_funding_age_hours,
                max_fg_age_days=self._max_fg_age_days,
            )
        except Exception as exc:
            ok, msgs = False, [f"辅助数据新鲜度检查异常: {exc}"]
        self._aux_check_sig = sig
        self._aux_check_ts = now_ts
        self._aux_fresh_ok = ok
        self._aux_fresh_msgs = msgs
        return ok, msgs

    def _check_live_data_quality(self, now_utc: datetime, df: pd.DataFrame,
                                 model_feats: list[str]) -> None:
        aux_ok, aux_msgs = self._check_aux_fresh(now_utc)
        msgs = list(aux_msgs)
        ok = aux_ok
        try:
            last = df.iloc[-1]
            missing = [c for c in model_feats if c not in df.columns]
            if missing:
                raise RuntimeError(f"特征列缺失（模型需要但 features 未生成）: {missing[:8]}")
            bad = []
            for c in model_feats:
                try:
                    v = float(last[c])
                    if not np.isfinite(v):
                        bad.append(c)
                except (TypeError, ValueError):
                    bad.append(c)
            if bad:
                ok = False
                msgs.append(f"末行关键特征为 NaN/异常: {bad[:8]}（共 {len(bad)} 列）")
        except Exception as exc:
            if isinstance(exc, RuntimeError) and "特征列缺失" in str(exc):
                raise
            msgs.append(f"关键特征检查异常: {exc}")
            ok = False
        self._data_ok = ok
        self._data_msg = "；".join(msgs)
        if ok:
            if self._alert is not None:
                self._alert.resolve(
                    "data_stale", "辅助数据/特征已恢复正常", "资金费/恐慌贪婪数据新鲜度与关键特征检查通过。"
                )
        else:
            if self._keylog is not None:
                self._keylog.exception("data", f"数据质量检查未通过（已禁止新入场）: {self._data_msg}")
            self._warn_throttled(
                "data_quality", "[DATA] 数据质量检查未通过（已禁止新入场，持仓止损继续管理）: %s",
                self._data_msg,
            )
            if self._alert is not None:
                self._alert.notify(
                    "data_stale",
                    "辅助数据过期或关键特征异常",
                    f"数据质量检查未通过，已禁止新入场（持仓继续按动态止损规则管理）。\n原因: {self._data_msg}",
                )

    # ------------------------------------------------------------------ 指标/信号
    def _compute_scores(self, df: pd.DataFrame, features: pd.DataFrame) -> pd.DataFrame:
        """按日期选折（rolling）或固定最新模型（live），返回 score/threshold 列。"""
        out = pd.DataFrame(index=df.index)
        out["score_long"] = np.nan
        out["score_short"] = np.nan
        out["threshold_long"] = np.nan
        out["threshold_short"] = np.nan
        dates = _session_days_from_dates(df["date"])

        if self._model_mode == "live":
            if not self._model_valid:
                return out
            fe = self._live_entry()
            for sd in ("long", "short"):
                m = self._store.get_side_model(fe["sides"][sd]["dir"], sd)
                out[f"score_{sd}"] = m.predict(features)
                out[f"threshold_{sd}"] = m.threshold
            return out

        folds = self._store.scheme_folds(self._scheme or "annual")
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
        live = self._is_live_mode()
        if live:
            if self._alignment:
                msg = "live/dry-run 模式禁止 ds_alignment_mode=true（会导致实盘止损失效）"
                logger.critical(msg)
                raise RuntimeError(msg)
            self._ensure_live_updater()
            self._ensure_keylog()
            self._ensure_alerting()
        df = dataframe.copy()
        now_utc = datetime.now(timezone.utc)
        if live:
            # 先校验模型；失败时告警/禁止新入场，但不抛出异常（避免中断持仓止损）
            self._validate_live_model(now_utc)
            self._v2_sync_market_data()
        df = self._v2_prepare_df(pair, df, live)
        funding_path = self._v2_funding_path()
        cache_key = (
            pair, len(df), str(df["date"].iloc[0]), str(df["date"].iloc[-1]),
            self._model_mode, self._scheme, bool(self._model_valid),
            self._ohlcv_sig(df), self._model_sig(),
            str(funding_path), self._file_sig(funding_path),
            str(self._fear_greed_csv), self._file_sig(self._fear_greed_csv),
            bool(self._v2 is not None),
        )
        cached = _FEATURE_CACHE.get(cache_key)
        cache_hit = cached is not None
        if cached is None:
            dates_session = _session_days_from_dates(df["date"])
            ohlcv = df[["open", "high", "low", "close", "volume"]].copy()
            ohlcv.index = pd.DatetimeIndex(dates_session)
            features = compute_all_features(ohlcv, funding_path, self._fear_greed_csv)
            features.index = df.index
            if live and not self._model_valid:
                scores = pd.DataFrame(index=df.index)
                for c in ("score_long", "score_short", "threshold_long", "threshold_short"):
                    scores[c] = np.nan
            else:
                scores = self._compute_scores(df, features)
            cached = {
                "features": features,
                "scores": scores,
                "close": df["close"].to_numpy(dtype=float),
                "dates_naive": dates_session.to_numpy(),
                "groups": dict(features.attrs.get("group_counts") or {}),
                "n_features": int(features.shape[1]),
                "model_feats": self._model_feature_counts(),
                "model_feat_names": self._model_feature_names(),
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
        if self._v2 is not None:
            la, lb = 20, 30
            use_trend = True
            off = 0.0
        else:
            la, lb = int(self.trend_lookback_a.value), int(self.trend_lookback_b.value)
            use_trend = bool(self.use_trend_filter.value)
            off = float(self.threshold_offset.value)
        ret_a = close / close.shift(la) - 1.0
        ret_b = close / close.shift(lb) - 1.0
        trend = (ret_a + ret_b) / 2.0
        df["trend"] = trend

        thr_long = df["threshold_long"] + off
        thr_short = df["threshold_short"] + off
        long_ok = (df["score_long"] >= thr_long) & df["score_long"].notna()
        short_ok = (df["score_short"] >= thr_short) & df["score_short"].notna()
        if use_trend:
            long_ok &= trend > 0
            short_ok &= trend < 0
        if self._v2 is not None:
            # gate_skip（ETH/BNB）：按 BTC 日线 T 日 trend 过滤（会话日标签按日期对齐）
            dates_g = _session_days_from_dates(df["date"])
            df, long_ok, short_ok = self._v2_apply_gate(df, long_ok, short_ok, dates_g)
            if not self._v2_signal_ok:
                long_ok = long_ok & False
                short_ok = short_ok & False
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

        # 说明：freqtrade 实时/仿真数据默认丢弃当前未完成的日线（ohlcv_partial_candle=True），
        # 数据末行即“最新已收盘 K 线 T”；enter_long/enter_short 直接写在 T 行，freqtrade 在
        # T+1 当日即按该信号入场（与回测内部 shift(1) 语义一致），因此这里不能额外再移位。

        if live:
            self._check_live_data_quality(
                now_utc, df, cached.get("model_feat_names") or []
            )
            dates_n = _session_days_from_dates(df["date"])
            last_idx = len(df) - 1
            last_date = dates_n.iloc[last_idx]
            self._data_snapshot = {
                "pair": pair,
                "last_closed": last_date.strftime("%Y-%m-%d"),
                "last_close": float(df["close"].iloc[last_idx]),
                "forming": (last_date + pd.Timedelta(days=1)).strftime("%Y-%m-%d"),
                "feature_state": "缓存命中" if cache_hit else "已重算",
                "n_talib": int((cached.get("groups") or {}).get("talib", 0)),
                "n_features": int(cached.get("n_features", 0)),
                "groups": cached.get("groups") or {},
                "feat_long": (cached.get("model_feats") or {}).get("long", "-"),
                "feat_short": (cached.get("model_feats") or {}).get("short", "-"),
                "data_ok": self._data_ok,
                "data_msg": self._data_msg,
                "model_valid": self._model_valid,
                "model_expired": self._model_expired,
                "model_msg": self._model_msg,
            }
            if (not cache_hit) or (time.time() - self._last_data_log_ts >= 900):
                if time.time() - self._last_data_log_ts >= 30:
                    self._log_data_report(
                        trigger="新K线/数据变化" if not cache_hit else "定时"
                    )
            self._maybe_log_signal(df, pair, dates_n)

        ma_period = int(self.ma_period.value)
        self._bt_data[pair] = {
            "open": df["open"].to_numpy(dtype=float),
            "high": df["high"].to_numpy(dtype=float),
            "low": df["low"].to_numpy(dtype=float),
            "close": df["close"].to_numpy(dtype=float),
            "ma": close.rolling(ma_period).mean().to_numpy(dtype=float),
            "date_to_idx": {pd.Timestamp(t): i for i, t in enumerate(cached["dates_naive"])},
            "dates": [pd.Timestamp(t) for t in cached["dates_naive"]],
        }
        self._bt_data[pair].update(self._v2_bt_extra(df, cached["dates_naive"]))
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
        # 默认 1x（与 qlib 单边 1x 无杠杆一致）；可用配置 ds_leverage 调整（受交易所上限约束）
        try:
            cap = float(max_leverage)
        except (TypeError, ValueError):
            cap = 1.0
        return max(1.0, min(cap, float(self._leverage)))

    def custom_stake_amount(self, pair: str, current_time: datetime, current_rate: float,
                            proposed_stake: float, min_stake: float | None, max_stake: float,
                            leverage: float, entry_tag: str | None, side: str, **kwargs) -> float:
        if not self._sleeve_enabled:
            return proposed_stake
        try:
            if self._is_backtest():
                return proposed_stake
        except Exception:
            pass
        target, note = self._sleeve.resolve_entry_stake()
        if target is None:
            self._warn_throttled(
                "sleeve_reject", "[SLEEVE] %s 拒绝开仓：%s（检查 %s）",
                pair, note, self._sleeve.path, interval=600.0,
            )
            return 0.0
        if note:
            self._warn_throttled(
                "sleeve_note", "[SLEEVE] %s: %s", pair, note, interval=600.0,
            )
        if min_stake is not None and target < float(min_stake):
            self._warn_throttled(
                "sleeve_min", "[SLEEVE] %s 目标保证金 %.2f 低于交易所最小 %.2f，拒绝开仓",
                pair, target, float(min_stake), interval=600.0,
            )
            return 0.0
        if max_stake is not None and target > float(max_stake) + 1e-8:
            self._warn_throttled(
                "sleeve_avail",
                "[SLEEVE] %s 目标保证金 %.2f 超过当前可用 %.2f，拒绝开仓（不自动缩小仓位以保持分币独立，请保留缓冲或加资）",
                pair, target, float(max_stake), interval=300.0,
            )
            return 0.0
        self._warn_throttled(
            "sleeve_entry", "[SLEEVE] %s 本次开仓保证金=%.2f USDT（账本 %s）",
            pair, target, self._sleeve.path, interval=60.0, level="info",
        )
        return float(target)

    # ------------------------------------------------------------------ 平仓（qlib base 止损）
    def _is_backtest(self) -> bool:
        try:
            return self.dp.runmode == RunMode.BACKTEST
        except Exception:
            # 仅在没有 dp 的单测/直接调用场景下按 alignment 配置推断
            return bool(self._alignment)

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

    def _live_replay_ctx(self, pair: str, trade, current_time, current_rate):
        """构建实盘/dry-run 止损重放上下文（数据帧、入场/当前 K 线下标、当前价）；失败返回 None。"""
        data = self._bt_data.get(pair)
        if data is None:
            return None
        idx_map = data.get("date_to_idx") or {}
        cur_day = _session_day(current_time)
        open_day = _session_day(trade.open_date_utc)
        cur = float(current_rate) if current_rate is not None else None
        if cur is None:
            return None
        k = idx_map.get(cur_day)
        work = data
        if k is None:
            k = len(data["open"])
            base_open = self._today_open(pair, cur_day.date())
            base_open = float(base_open) if base_open else cur
            work = {
                "open": np.append(data["open"], base_open),
                "high": np.append(data["high"], max(base_open, cur)),
                "low": np.append(data["low"], min(base_open, cur)),
                "close": np.append(data["close"], cur),
                "ma": np.append(data["ma"], np.nan),
            }
        e = idx_map.get(open_day)
        fallback = False
        if e is None:
            if open_day == cur_day:
                e = k
            else:
                dates = data.get("dates") or []
                idx = None
                for i, dt in enumerate(dates):
                    if pd.Timestamp(dt) >= open_day:
                        idx = i
                        break
                if idx is None:
                    self._warn_throttled(
                        f"exit_no_entry_{trade.id}",
                        "[EXIT] 无法在已加载日线中定位建仓日 %s（数据范围 %s~%s），本次无法重放止损",
                        open_day.date(), dates[0] if dates else "?", dates[-1] if dates else "?",
                    )
                    return None
                e = idx
                fallback = True
                self._warn_throttled(
                    f"exit_window_{trade.id}",
                    "[EXIT] 建仓日 %s 早于/缺失于加载窗口（最早 %s），改用开仓价兜底重放初始止损（无 MA6）",
                    open_day.date(), dates[0] if dates else "?",
                )
        if not fallback and e < 1:
            fallback = True
        if k < e:
            return None
        return {
            "data": data, "work": work, "e": e, "k": k, "fallback": fallback,
            "cur": cur, "open_day": open_day, "cur_day": cur_day,
        }

    def _log_stop_adjust(self, pair: str, trade, current_time, current_rate) -> None:
        """关键日志：当前适用动态止损价相对上次记录发生变化时记录“调整止损”。"""
        kl = self._keylog
        if kl is None:
            return
        try:
            ctx = self._live_replay_ctx(pair, trade, current_time, current_rate)
            if ctx is None:
                return
            stop = current_stop(
                ctx["work"], ctx["e"], ctx["k"], bool(trade.is_short),
                self._stop_params(), entry_price=float(trade.open_rate),
                fallback_no_ma=ctx["fallback"],
            )
            cur = ctx["cur"]
            profit_ratio = float(trade.calc_profit_ratio(cur))
            profit_abs = float(trade.calc_profit(cur))
            trig_day = ""
            try:
                dates = ctx["data"].get("dates") or []
                j = min(ctx["k"] - 1, len(dates) - 1)
                if j >= 0:
                    trig_day = pd.Timestamp(dates[j]).strftime("%Y-%m-%d")
            except Exception:
                trig_day = ""
            kl.maybe_log_stop_adjust(
                trade_id=int(trade.id), pair=pair, stop=float(stop), price=cur,
                profit_ratio=profit_ratio, profit_abs=profit_abs, trigger_day=trig_day,
            )
        except Exception as exc:
            kl.exception("strategy", f"调整止损关键日志计算失败: {type(exc).__name__}: {exc}")

    def _exit_plan(self, pair: str, trade, current_time, current_rate=None):
        data = self._bt_data.get(pair)
        if data is None:
            return None
        if self._is_backtest():
            e = data["date_to_idx"].get(_session_day(trade.open_date_utc))
            k = data["date_to_idx"].get(_session_day(current_time))
            if e is None or k is None or e < 1 or k < e:
                return None
            try:
                return exit_decision(
                    data, e, k, bool(trade.is_short), self._stop_params(), True,
                    cur_rate=None, entry_price=float(trade.open_rate))
            except (ValueError, ZeroDivisionError):
                return None
        # 实盘/dry-run：数据帧只含已收盘日线（当前未收盘 K 线被交易所层丢弃），
        # 逐根重放建仓日至今日的所有已收盘 K 线 + 今日虚拟 K 线，补放重启/断线期间触发的止损。
        ctx = self._live_replay_ctx(pair, trade, current_time, current_rate)
        if ctx is None:
            return None
        data, work = ctx["data"], ctx["work"]
        e, k, fallback, cur = ctx["e"], ctx["k"], ctx["fallback"], ctx["cur"]
        try:
            res = find_first_exit(
                work, e, k, bool(trade.is_short),
                self._stop_params(), entry_price=float(trade.open_rate),
                cur_rate=cur, fallback_no_ma=fallback,
            )
        except (ValueError, ZeroDivisionError, IndexError) as exc:
            self._warn_throttled(
                f"exit_replay_err_{trade.id}",
                "[EXIT] 止损重放异常（跳过本次判定）: %s", exc,
            )
            if self._keylog is not None:
                self._keylog.exception(
                    "strategy", f"止损重放异常(trade={trade.id}): {type(exc).__name__}: {exc}"
                )
            return None
        if res is None:
            return None
        reason, price, trig_k = res
        if trig_k < k:
            trig_date = "?"
            try:
                dates = data.get("dates") or []
                if trig_k < len(dates):
                    trig_date = pd.Timestamp(dates[trig_k]).strftime("%Y-%m-%d")
            except Exception:
                pass
            key = f"{trade.id}|{trig_k}|{reason}"
            if key != self._exit_replay_log_key:
                self._exit_replay_log_key = key
                logger.warning(
                    "[EXIT] 补放历史已收盘K线止损: trade=%s 触发日=%s(第%d根) 原因=%s "
                    "理论触发价=%.2f 当前价=%.2f（将按市价平仓，存在滑点）",
                    trade.id, trig_date, trig_k, reason, float(price), cur,
                )
        return reason, float(price)

    def custom_exit(self, pair: str, trade, current_time, current_rate, current_profit, **kwargs):
        self._log_stop_adjust(pair, trade, current_time, current_rate)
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

    # ------------------------------------------------------------------ 日志：信号 / 账户 / 成交
    def _model_label(self) -> str:
        try:
            if self._model_mode == "live":
                fe = self._live_entry()
                return f"{fe.get('scheme')}/{fe.get('fold')}"
            return f"{self._scheme or 'rolling'}/{self._fold or 'rolling'}"
        except Exception:
            return str(self._scheme or "unknown")

    def _maybe_log_signal(self, df: pd.DataFrame, pair: str, dates_n: pd.Series) -> None:
        if len(df) < 2:
            return
        try:
            t = len(df) - 1  # 最新已收盘 K 线（T 日）
            row = df.iloc[t]
            sig_day = dates_n.iloc[t].strftime("%Y-%m-%d")
            eff_day = (dates_n.iloc[t] + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
            open_trades = Trade.get_trades_proxy(is_open=True)
            pos_txt = "无"
            if open_trades:
                tr = open_trades[0]
                pos_txt = (
                    f"{'空头' if tr.is_short else '多头'} {tr.pair} 数量={float(tr.amount):.6f} "
                    f"开仓价={float(tr.open_rate):.2f} "
                    f"开仓时间={bj_now_str(tr.open_date_utc, '%Y-%m-%d %H:%M 北京')}"
                )
            try:
                ma_p = self._v2.ma_period if self._v2 is not None else int(self.ma_period.value)
                ma_val = float(df["close"].rolling(int(ma_p)).mean().iloc[t])
            except Exception:
                ma_val = None
            btc_tr_val = None
            if "btc_trend" in df.columns:
                try:
                    v_bt = row["btc_trend"]
                    btc_tr_val = float(v_bt) if pd.notna(v_bt) else None
                except Exception:
                    btc_tr_val = None
            atr_t_val = None
            try:
                atr_arr = (self._bt_data.get(pair) or {}).get("atr_pct")
                if atr_arr is not None and len(atr_arr) > t:
                    atr_t_val = float(atr_arr[t])
            except Exception:
                atr_t_val = None
            off_ctx = 0.0 if self._v2 is not None else float(self.threshold_offset.value)
            self._signal_ctx = {
                "pair": pair,
                "signal_day": sig_day,
                "eff_day": eff_day,
                "score_long": float(row["score_long"]),
                "threshold_long": float(row["threshold_long"]) + off_ctx,
                "score_short": float(row["score_short"]),
                "threshold_short": float(row["threshold_short"]) + off_ctx,
                "threshold_offset": off_ctx,
                "trend": float(row["trend"]),
                "enter_long": int(row["enter_long"]) == 1,
                "enter_short": int(row["enter_short"]) == 1,
                "use_trend": True if self._v2 is not None else bool(self.use_trend_filter.value),
                "ma6": ma_val,
                "atr_pct": atr_t_val,
                "btc_trend": btc_tr_val,
                "model": self._model_label(),
            }
            key = f"{pair}|{sig_day}|{eff_day}|{pos_txt}"
            if key == self._last_signal_key:
                return
            self._last_signal_key = key

            off = 0.0 if self._v2 is not None else float(self.threshold_offset.value)
            s_l = float(row["score_long"])
            t_l = float(row["threshold_long"]) + off
            s_s = float(row["score_short"])
            t_s = float(row["threshold_short"]) + off
            tr_val = float(row["trend"])
            ent_l = int(row["enter_long"]) == 1
            ent_s = int(row["enter_short"]) == 1
            use_tr = True if self._v2 is not None else bool(self.use_trend_filter.value)
            l_trend_ok = (tr_val > 0) if use_tr else True
            s_trend_ok = (tr_val < 0) if use_tr else True

            def side_line(name: str, s: float, th: float, trend_ok: bool, enter: bool) -> str:
                if s >= th:
                    st_txt = f"score 达标(高于门槛 {s - th:.6f})"
                else:
                    st_txt = f"score 未达(低于门槛 {th - s:.6f})"
                req = "> 0" if name == "多头" else "< 0"
                if use_tr:
                    tr_txt = "满足" if trend_ok else "不满足"
                else:
                    tr_txt = "未启用趋势过滤"
                return (
                    f"{name}: score={s:.6f} vs 门槛={th:.6f}(含偏移 {off:+.4f}) → {st_txt}；"
                    f"trend={tr_val:.6f} (需 {req}，{tr_txt}) → 信号={'有' if enter else '无'}"
                )

            logger.info("[SIGNAL] ===== 日线信号检查 %s =====", bj_now_str())
            logger.info(
                "[SIGNAL] 交易对=%s 信号日 %s 收盘 → 生效日 %s（T+1 开盘入场）| 当前持仓: %s",
                pair, sig_day, eff_day, pos_txt,
            )
            logger.info("[SIGNAL] %s", side_line("多头", s_l, t_l, l_trend_ok, ent_l))
            logger.info("[SIGNAL] %s", side_line("空头", s_s, t_s, s_trend_ok, ent_s))
            if self._v2 is not None and self._v2.gate_skip:
                bt_txt = "缺失" if btc_tr_val is None else f"{btc_tr_val:+.6f}"
                logger.info(
                    "[SIGNAL] BTC 趋势门禁(gate_skip): btc_trend=%s（多头需 >0 / 空头需 <0；冲突或缺失跳过）",
                    bt_txt,
                )
            if self._v2 is not None and not self._v2_signal_ok:
                logger.info("[SIGNAL] 信号数据未就绪: %s（本次禁止新入场）", self._v2_signal_msg)
            if open_trades:
                if ent_l or ent_s:
                    logger.info(
                        "[SIGNAL] 结论: 信号满足但当前已持仓，按单仓规则忽略新信号；"
                        "持仓继续按动态止损规则管理"
                    )
                else:
                    logger.info(
                        "[SIGNAL] 结论: 未达到入场条件；当前持仓继续按动态止损规则管理，本次跳过"
                    )
            elif ent_l or ent_s:
                if self._v2 is not None:
                    logger.info(
                        "[SIGNAL] 结论: 达到入场条件 → %s；Maker v2 将于 T+1 00:00 %s 挂 post-only "
                        "限价单（d=%g%%，开盘价×(1%s%g%%)，当日有效至 24:00 %s，未成交撤单不补）",
                        "多头(做多)" if ent_l else "空头(做空)", self._v2_tz_name(),
                        self._v2.d_pct, "-" if ent_l else "+", self._v2.d_pct, self._v2_tz_name(),
                    )
                else:
                    logger.info(
                        "[SIGNAL] 结论: 达到入场条件 → %s；将尝试建仓（入场闸门: 开盘+%.1f小时 或 "
                        "有利方向偏离 >= %.1f%% 则放弃当日首次建仓；今日已平仓后再入场不受 2h/2%% 限制，"
                        "但冷却 %.0f 分钟且当日最多再入场 %d 次）",
                        "多头(做多)" if ent_l else "空头(做空)",
                        self._gate_max_hours, self._gate_max_deviation * 100,
                        self._reentry_cooldown_min, self._reentry_max_per_day,
                    )
            else:
                logger.info("[SIGNAL] 结论: 未达到入场条件，本次跳过（不下单）")
        except Exception:
            logger.exception("[SIGNAL] 输出信号日志失败")

    def bot_loop_start(self, current_time: datetime, **kwargs) -> None:
        if self._is_backtest():
            return
        self._reconcile_closed_trades(current_time)
        try:
            self._v2_sync_open_trades()
        except Exception:
            logger.exception("[STOP] 同步挂单/止损日志失败")
        now_ts = time.time()
        if self._last_account_log_ts == 0 or now_ts - self._last_account_log_ts >= self._account_interval:
            self._last_account_log_ts = now_ts
            self._log_account(trigger="每小时定时")

    def _log_account(self, trigger: str = "定时") -> None:
        try:
            w = self.wallets
            if w is None:
                return
            try:
                # Wallets.update 内部有 1 小时节流：未超过 1 小时不会请求交易所
                w.update()
            except Exception as exc:
                logger.warning("[ACCOUNT] 钱包刷新失败，使用内存缓存: %s", exc)
            stake = str(self._cfg.get("stake_currency", "USDT"))
            free = float(w.get_free(stake))
            used = float(w.get_used(stake))
            total = float(w.get_total(stake))
            others = []
            for cur, bal in (w.get_all_balances() or {}).items():
                if cur == stake:
                    continue
                tot = float(getattr(bal, "total", 0.0) or 0.0)
                if abs(tot) > 1e-8:
                    others.append(f"{cur} total={tot:.6f}")
            positions = w.get_all_positions() or {}
            try:
                open_trades = Trade.get_trades_proxy(is_open=True)
            except Exception:
                open_trades = []
            try:
                open_orders = Order.get_open_orders()
            except Exception:
                open_orders = []
            logger.info("[ACCOUNT] ===== 账户与持仓 %s（%s）=====", bj_now_str(), trigger)
            logger.info(
                "[ACCOUNT] 余额: %s 可用=%.4f 占用=%.4f 总额=%.4f；其他币种: %s；挂单数=%d",
                stake, free, used, total, ", ".join(others) if others else "无", len(open_orders),
            )
            if not open_trades:
                logger.info("[ACCOUNT] 当前持仓: 无（交易所仓位记录=%d）", len(positions))
                return
            for tr in open_trades:
                pos = positions.get(tr.pair)
                upnl = float(getattr(pos, "unrealized_pnl", 0.0) or 0.0) if pos else 0.0
                liq = getattr(tr, "liquidation_price", None)
                liq_txt = f"{float(liq):.2f}" if liq else "-"
                logger.info(
                    "[ACCOUNT] 持仓 %s %s 数量=%.6f 开仓价=%.2f 杠杆=%sx 未实现盈亏=%.2f USDT "
                    "强平价=%s 开仓时间=%s 策略=%s",
                    tr.pair, "空头" if tr.is_short else "多头", float(tr.amount),
                    float(tr.open_rate), tr.leverage, upnl, liq_txt,
                    bj_now_str(tr.open_date_utc, "%Y-%m-%d %H:%M 北京"), tr.strategy,
                )
            open_pairs = {t.pair for t in open_trades}
            for sym, p in positions.items():
                if sym in open_pairs:
                    continue
                logger.info(
                    "[ACCOUNT] 交易所额外仓位 %s side=%s 数量=%.6f 未实现盈亏=%.2f",
                    p.symbol, p.side, float(p.position), float(p.unrealized_pnl or 0.0),
                )
        except Exception:
            logger.exception("[ACCOUNT] 输出账户信息失败")

    def order_filled(self, pair: str, trade, order, current_time: datetime, **kwargs) -> None:
        if self._is_backtest():
            self._v2_apply_backtest_fee(trade)
            return
        try:
            if order.ft_order_side == trade.entry_side:
                self._record_entry_filled(current_time)
        except Exception as exc:
            logger.warning("[GATE] 记录再入场次数失败: %s", exc)
        try:
            self._log_trade_filled(pair, trade, order, current_time)
        except Exception:
            logger.exception("[TRADE] 记录成交日志失败")
        try:
            self._v2_log_fill(pair, trade, order, current_time)
        except Exception:
            logger.exception("[ENTRY]/[STOP] 成交补充日志失败")
        try:
            if (self._sleeve_enabled and order.ft_order_side != trade.entry_side
                    and not trade.is_open):
                self._sleeve.record_close(
                    int(trade.id), float(trade.close_profit_abs or 0.0)
                )
        except Exception as exc:
            logger.exception("[SLEEVE] 平仓结算记录失败")
            if self._keylog is not None:
                self._keylog.exception("strategy", f"滚仓结算记录失败: {type(exc).__name__}: {exc}")
        try:
            if order.ft_order_side == trade.entry_side:
                self._log_key_entry(pair, trade, order, current_time)
            elif not trade.is_open:
                self._log_key_close(pair, trade, order, current_time)
        except Exception as exc:
            if self._keylog is not None:
                self._keylog.exception("strategy", f"关键成交日志记录失败: {type(exc).__name__}: {exc}")
        try:
            if self._watcher is not None:
                self._watcher.on_order_success()
        except Exception:
            pass

    def _log_trade_filled(self, pair: str, trade, order, current_time: datetime) -> None:
        is_entry = order.ft_order_side == trade.entry_side
        is_short = bool(trade.is_short)
        if is_entry:
            action = "开空" if is_short else "开多"
        else:
            action = "平空" if is_short else "平多"
            try:
                self._record_exit_date(current_time)
            except Exception as exc:
                logger.warning("[GATE] 记录平仓日期失败: %s", exc)
        amount = float(order.filled or order.safe_filled or 0.0)
        price = float(order.safe_price or 0.0)
        notional = float(order.safe_cost or 0.0) or amount * price
        fee_abs = float(order.ft_fee_base or 0.0)
        fee_stake = fee_abs * price if fee_abs else 0.0
        if is_entry:
            fee_cost = getattr(trade, "fee_open_cost", None)
            reason = trade.enter_tag or order.ft_order_tag or "-"
        else:
            fee_cost = getattr(trade, "fee_close_cost", None)
            reason = trade.exit_reason or order.ft_order_tag or "-"
        if fee_cost is not None:
            fee_stake = float(fee_cost)
        pnl = getattr(trade, "close_profit_abs", None) if not is_entry else None
        pnl_pct = getattr(trade, "close_profit", None) if not is_entry else None
        logger.info("[TRADE] ===== 成交回报 %s =====", bj_now_str())
        if is_entry:
            logger.info(
                "[TRADE] %s %s 数量=%.6f 成交价=%.2f 名义金额=%.2f USDT 杠杆=%sx "
                "手续费=%.4f USDT 订单类型=%s 原因=%s",
                action, pair, amount, price, notional, trade.leverage, fee_stake,
                order.order_type or "-", reason,
            )
        else:
            pnl_txt = f"{float(pnl):+.2f} USDT" if pnl is not None else "-"
            pct_txt = f" ({float(pnl_pct) * 100:+.2f}%)" if pnl_pct is not None else ""
            logger.info(
                "[TRADE] %s %s 数量=%.6f 成交价=%.2f 名义金额=%.2f USDT 杠杆=%sx "
                "手续费=%.4f USDT 原因=%s 已实现盈亏=%s%s",
                action, pair, amount, price, notional, trade.leverage, fee_stake,
                reason, pnl_txt, pct_txt,
            )
        self._log_account(trigger="成交后")
        self._last_account_log_ts = time.time()

    # ------------------------------------------------------------------ 关键事件日志（建仓/平仓/未建仓/对账）
    def _save_pending_entry(self, pair: str, rate: float, side: str, amount: float,
                            current_time) -> None:
        kl = self._keylog
        if kl is None:
            return
        try:
            ctx = dict(self._signal_ctx or {})
            ctx.setdefault("model", self._model_label())
            info = {
                "ts": bj_time_str(current_time),
                "pair": pair,
                "side": side,
                "rate": float(rate),
                "amount": float(amount),
                "ctx": ctx,
                "gate": dict(self._last_gate_info or {}),
            }
            kl.save_pending_entry(pair, info)
        except Exception as exc:
            kl.exception("strategy", f"保存建仓依据快照失败: {type(exc).__name__}: {exc}")

    def _log_not_entered(self, key: str, pair: str, side: str, rate: float, reason: str,
                         today_open: float | None = None) -> None:
        kl = self._keylog
        if kl is None:
            return
        try:
            open_txt = f"{float(today_open):.4f}" if today_open else "未知"
            kl.once_per_day(
                key, "[未建仓]",
                f"时间={bj_time_str()} 交易对={pair} 方向={side} 现价={float(rate):.4f} "
                f"今日北京日开盘={open_txt} 原因={reason}（同类原因当日仅记录一次）",
            )
        except Exception:
            pass

    def _initial_stop_for_entry(self, trade, ctx: dict, price: float) -> tuple[float, str]:
        if getattr(self, "_v2", None) is not None:
            return MakerV2Mixin._initial_stop_for_entry(self, trade, ctx, price)
        params = self._stop_params()
        short = bool(trade.is_short)
        buf = float(params["ma_buffer"])
        pct = float(params["initial_stop_pct"])
        E = float(price or trade.open_rate)
        ma6 = ctx.get("ma6") if isinstance(ctx, dict) else None
        try:
            ma6 = float(ma6) if ma6 is not None and math.isfinite(float(ma6)) else None
        except (TypeError, ValueError):
            ma6 = None
        if ma6 is not None:
            if short:
                stop = max(ma6 * (1.0 + buf), E * (1.0 + pct))
                formula = (
                    f"max(MA6 {ma6:.4f}×(1+{buf:g}), 开仓价 {E:.4f}×(1+{pct:g}))"
                )
            else:
                stop = min(ma6 * (1.0 - buf), E * (1.0 - pct))
                formula = (
                    f"min(MA6 {ma6:.4f}×(1-{buf:g}), 开仓价 {E:.4f}×(1-{pct:g}))"
                )
            return float(stop), formula
        stop = E * (1.0 + pct) if short else E * (1.0 - pct)
        formula = f"开仓价 {E:.4f}×({'1+' if short else '1-'}{pct:g})（MA6 不可用，仅用初始止损%）"
        return float(stop), formula

    def _entry_basis_lines(self, trade, pend: dict, ctx: dict, price: float,
                           stake: float, lev: float) -> list[str]:
        if getattr(self, "_v2", None) is not None:
            return MakerV2Mixin._entry_basis_lines(self, trade, pend, ctx, price, stake, lev)
        lines: list[str] = []
        model = ctx.get("model") or self._model_label()
        signal_day = ctx.get("signal_day") or "-"
        eff_day = ctx.get("eff_day") or "-"
        side_cn = "空头" if trade.is_short else "多头"
        lines.append(
            f"信号日={signal_day}(北京日收盘) → 生效日={eff_day}；判定方向={side_cn}；模型={model}；"
            f"入场标签={trade.enter_tag or '-'}"
        )
        off = float(ctx.get("threshold_offset", 0.0) or 0.0)

        def _side(name: str, s_key: str, t_key: str) -> str:
            s, th = ctx.get(s_key), ctx.get(t_key)
            if s is None or th is None:
                return f"{name}: score/门槛缺失（重启后依据快照为空，请参考 [SIGNAL] 日志）"
            try:
                s_f, th_f = float(s), float(th)
                if not (math.isfinite(s_f) and math.isfinite(th_f)):
                    return f"{name}: score/门槛非有限值"
            except (TypeError, ValueError):
                return f"{name}: score/门槛异常"
            ok = s_f >= th_f
            return (
                f"{name}: score={s_f:.6f} 门槛={th_f:.6f}（含偏移 {off:+.4f}） "
                f"差值={s_f - th_f:+.6f} → {'达标' if ok else '未达标'}"
            )

        lines.append(_side("多头", "score_long", "threshold_long"))
        lines.append(_side("空头", "score_short", "threshold_short"))
        trend = ctx.get("trend")
        use_tr = bool(ctx.get("use_trend", True))
        if trend is not None:
            try:
                tr = float(trend)
                if use_tr:
                    need = "trend<0" if trade.is_short else "trend>0"
                    satisfied = (tr < 0) if trade.is_short else (tr > 0)
                    tr_txt = f"趋势过滤: trend=(ret20+ret30)/2={tr:+.6f}，要求 {need} → {'满足' if satisfied else '不满足'}"
                else:
                    tr_txt = f"趋势过滤: trend={tr:+.6f}（配置已关闭趋势过滤，不参与判定）"
                lines.append(tr_txt)
            except (TypeError, ValueError):
                pass
        gate = (pend.get("gate") or {}) if isinstance(pend, dict) else {}
        action = gate.get("action") or ("allow" if gate.get("allow") else "-")
        reason = gate.get("reason") or "-"
        today_open = gate.get("today_open")
        dev_txt = ""
        if today_open:
            try:
                dev_txt = f"；建仓价相对今日北京日开盘偏离={(price - float(today_open)) / float(today_open) * 100:+.2f}%"
            except Exception:
                dev_txt = ""
        lines.append(
            f"入场闸门: action={action}（{reason}）；今日北京日开盘价="
            f"{f'{float(today_open):.4f}' if today_open else '未知'}{dev_txt}；限制: "
            f"开盘+{self._gate_max_hours:g}小时 / 有利偏离>={self._gate_max_deviation * 100:g}% / "
            f"冷却{self._reentry_cooldown_min:g}分钟 / 当日再入场上限{self._reentry_max_per_day}次"
        )
        if self._sleeve_enabled:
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
        stop_txt = "初始动态止损（MA6 与初始止损%取更宽保护）"
        lines.append(
            f"入场原因: {side_cn}信号满足 score≥门槛且趋势条件满足，入场闸门放行，按 T+1 开盘市价建仓；"
            f"止损={stop_txt}，之后按已收盘日线有利 2% 步进、1% 回撤更新"
        )
        return lines

    def _log_key_entry(self, pair: str, trade, order, current_time) -> None:
        kl = self._keylog
        if kl is None:
            return
        try:
            pend = kl.pop_pending_entry(pair) or {}
            if not isinstance(pend, dict):
                pend = {}
            if not pend:
                pend = {"gate": dict(self._last_gate_info or {})}
            ctx = dict(pend.get("ctx") or {})
            if not ctx:
                ctx = dict(self._signal_ctx or {})
            price = float(order.safe_price or 0.0) or float(trade.open_rate or 0.0)
            amount = float(trade.amount or 0.0)
            stake = float(trade.stake_amount or 0.0)
            lev = float(trade.leverage or self._leverage or 1.0)
            notional = float(order.safe_cost or 0.0) or amount * price
            fee = float(getattr(trade, "fee_open_cost", None) or 0.0)
            stop, formula = self._initial_stop_for_entry(trade, ctx, price)
            basis = self._entry_basis_lines(trade, pend if isinstance(pend, dict) else {}, ctx, price, stake, lev)
            kl.log_entry(
                trade_id=int(trade.id), pair=pair, is_short=bool(trade.is_short), leverage=lev,
                stake=stake, notional=notional, amount=amount, price=price, fee=fee, stop=stop,
                basis_lines=basis, stop_formula=formula, event_time=current_time,
            )
        except Exception as exc:
            kl.exception("strategy", f"建仓关键日志记录失败: {type(exc).__name__}: {exc}")

    def _log_key_close(self, pair: str, trade, order, current_time) -> None:
        kl = self._keylog
        if kl is None:
            return
        try:
            if trade.is_open:
                return
            reason = str(trade.exit_reason or order.ft_order_tag or "")
            price = float(order.safe_price or 0.0) or float(getattr(trade, "close_rate", None) or 0.0)
            amount = float(order.filled or order.safe_filled or trade.amount or 0.0)
            pr = getattr(trade, "close_profit", None)
            pa = getattr(trade, "close_profit_abs", None)
            if pr is None and price:
                try:
                    pr = trade.calc_profit_ratio(price)
                except Exception:
                    pr = None
            if pa is None and price:
                try:
                    pa = trade.calc_profit(price)
                except Exception:
                    pa = None
            kl.log_close(
                trade_id=int(trade.id), pair=pair, is_short=bool(trade.is_short), reason=reason,
                profit_ratio=float(pr) if pr is not None else None,
                profit_abs=float(pa) if pa is not None else None,
                exit_price=price or None, amount=amount or None, source="order_filled",
            )
        except Exception as exc:
            kl.exception("strategy", f"平仓关键日志记录失败: {type(exc).__name__}: {exc}")

    def _reconcile_closed_trades(self, current_time) -> None:
        """启动/定时对账：补记断线期间错过 order_filled 的平仓（正常/非正常均只记一次）。"""
        kl = self._keylog
        if kl is None:
            return
        now_ts = time.time()
        if now_ts - self._last_reconcile_ts < 300:
            return
        self._last_reconcile_ts = now_ts
        try:
            since = kl.watermark()
            trades = Trade.get_trades_proxy(is_open=False, close_date=since)
            for tr in trades:
                if kl.is_close_logged(int(tr.id)):
                    continue
                price = float(getattr(tr, "close_rate", None) or 0.0)
                kl.log_close(
                    trade_id=int(tr.id), pair=tr.pair, is_short=bool(tr.is_short),
                    reason=str(tr.exit_reason or ""),
                    profit_ratio=float(tr.close_profit) if tr.close_profit is not None else None,
                    profit_abs=float(tr.close_profit_abs) if tr.close_profit_abs is not None else None,
                    exit_price=price or None, amount=float(tr.amount or 0.0) or None,
                    source="启动/定时对账补记",
                )
            kl.set_watermark(datetime.now(timezone.utc))
        except Exception as exc:
            kl.exception("strategy", f"平仓关键日志对账失败: {type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------ 实盘状态与入场闸门
    def _load_live_state(self) -> dict:
        try:
            if self._state_path.exists():
                data = json.loads(self._state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception as exc:
            logger.warning("[GATE] 读取状态文件失败（按空状态处理）: %s", exc)
        return {}

    def _save_live_state(self, state: dict) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_name(self._state_path.name + ".tmp")
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self._state_path)
        except Exception as exc:
            logger.warning("[GATE] 写入状态文件失败: %s", exc)

    def _record_exit_date(self, now_utc: datetime) -> None:
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)
        now_utc = now_utc.astimezone(timezone.utc)
        day = _session_clock(now_utc).date().isoformat()
        state = self._load_live_state()
        dates = [str(d) for d in (state.get("exit_dates") or []) if str(d) != day]
        dates.append(day)
        state["exit_dates"] = dates[-10:]
        state["last_exit_at_bj"] = bj_now_str(now_utc)
        # 与入场闸门会话时钟保持一致（UTC 时间戳 + 8h）
        state["last_exit_ts"] = now_utc.timestamp() + SESSION_OFFSET.total_seconds()
        self._save_live_state(state)
        logger.info(
            "[GATE] 已记录今日(%s 北京日)平仓，后续再入场不受 2小时/2%% 限制，"
            "但需冷却 %.0f 分钟且当日最多再入场 %d 次",
            day, self._reentry_cooldown_min, self._reentry_max_per_day,
        )

    def _record_entry_filled(self, now_utc: datetime) -> None:
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)
        day = _session_clock(now_utc).date().isoformat()
        state = self._load_live_state()
        exit_dates = {str(d) for d in (state.get("exit_dates") or [])}
        if day in exit_dates:
            cnt = 0
            if str(state.get("reentry_date") or "") == day:
                try:
                    cnt = int(state.get("reentry_count") or 0)
                except (TypeError, ValueError):
                    cnt = 0
            state["reentry_date"] = day
            state["reentry_count"] = cnt + 1
            self._save_live_state(state)
            logger.info(
                "[GATE] 已记录今日(%s 北京日)平仓后再入场次数=%d（上限 %d）",
                day, cnt + 1, self._reentry_max_per_day,
            )

    def _today_open(self, pair: str, today) -> float | None:
        """当日(北京日)日线开盘价：优先取数据帧；否则调用 HTX 1d K 线取当前会话开盘价（按日缓存，失败 5 分钟后再试）。"""
        data = self._bt_data.get(pair)
        if data:
            idx = (data.get("date_to_idx") or {}).get(pd.Timestamp(today))
            if idx is not None:
                try:
                    return float(data["open"][idx])
                except Exception:
                    pass
        key = f"{pair}|{today.isoformat()}"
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
            if getattr(self, "_gate_ex", None) is None:
                self._gate_ex = _htx_exchange(self._update_proxy)
            rows = self._gate_ex.fetch_ohlcv(pair, timeframe="1d", limit=2)
            for row in reversed(rows or []):
                if not row:
                    continue
                ts = int(row[0])
                open_dt = (_session_day(datetime.fromtimestamp(
                    ts / 1000.0, tz=timezone.utc))).date()
                if open_dt == today:
                    px = float(row[1])
                    self._day_open_cache = (key, px)
                    logger.info(
                        "[GATE] 已获取今日(%s 北京日) 日线开盘价 %.2f（pair=%s）",
                        today.isoformat(), px, pair,
                    )
                    return px
        except Exception as exc:
            logger.warning("[GATE] 获取今日开盘价失败（5 分钟后重试）: %s", exc)
        return None

    def _gate_log(self, key: str, msg: str) -> None:
        now = time.time()
        if self._gate_log_last[0] == key and now - self._gate_log_last[1] < 1800:
            return
        self._gate_log_last = (key, now)
        logger.info("[GATE] %s", msg)

    def confirm_trade_entry(self, pair: str, order_type: str, amount: float, rate: float,
                            time_in_force: str, current_time: datetime,
                            entry_tag: str | None, side: str, **kwargs) -> bool:
        if self._is_backtest():
            return True
        if self._is_live_mode():
            if self._alignment:
                self._warn_throttled(
                    "entry_align", "[GATE] 拒绝入场：live/dry-run 模式禁止 ds_alignment_mode=true",
                    interval=60,
                )
                self._log_not_entered(
                    "align_mode", pair, side, rate, "ds_alignment_mode=true（实盘禁止对齐模式）"
                )
                return False
            if not self._data_ok:
                self._warn_throttled(
                    "entry_data", "[GATE] 拒绝入场：数据质量检查未通过: %s",
                    self._data_msg, interval=60,
                )
                self._log_not_entered(
                    "data_not_ok", pair, side, rate, f"数据质量检查未通过: {self._data_msg}"
                )
                return False
            if not self._model_valid:
                self._warn_throttled(
                    "entry_model", "[GATE] 拒绝入场：模型加载/完整性校验失败: %s",
                    self._model_msg, interval=60,
                )
                self._log_not_entered(
                    "model_invalid", pair, side, rate, f"模型加载/完整性校验失败: {self._model_msg}"
                )
                return False
        if self._v2 is not None:
            try:
                return self._v2_confirm_trade_entry(pair, rate, current_time, side, amount)
            except Exception as exc:
                logger.warning("[ENTRY] Maker v2 入场确认异常，拒绝本次入场: %s", exc)
                return False
        if not self._entry_gate:
            self._last_gate_info = {
                "allow": True, "action": "gate_disabled",
                "reason": "入场闸门未启用（entry_gate=false）", "today_open": None,
            }
            self._save_pending_entry(pair, rate, side, amount, current_time)
            return True
        try:
            ok = self._check_entry_gate(pair, amount, rate, current_time, side)
            if ok:
                self._save_pending_entry(pair, rate, side, amount, current_time)
            return ok
        except Exception as exc:
            logger.warning("[GATE] 入场闸门判定异常，拒绝本次入场（fail-closed）: %s", exc)
            if self._keylog is not None:
                self._keylog.exception("strategy", f"入场闸门判定异常(fail-closed): {type(exc).__name__}: {exc}")
            self._log_not_entered("gate_error", pair, side, rate, f"入场闸门判定异常: {exc}")
            return False

    def _check_entry_gate(self, pair: str, amount: float, rate: float,
                          current_time: datetime, side: str) -> bool:
        now = pd.Timestamp(current_time)
        if now.tzinfo is None:
            now = now.tz_localize("UTC")
        else:
            now = now.tz_convert("UTC")
        now_utc = now.to_pydatetime()
        now_session = _session_clock(now_utc)
        today = now_session.date()
        today_str = today.isoformat()
        state = self._load_live_state()
        today_open = self._today_open(pair, today)
        allow, action, reason = evaluate_entry_gate(
            now_session, rate, side, today_open, state,
            max_hours=self._gate_max_hours, max_deviation=self._gate_max_deviation,
            require_open=True,
            reentry_cooldown_min=self._reentry_cooldown_min,
            reentry_max_per_day=self._reentry_max_per_day,
        )
        self._last_gate_info = {
            "allow": bool(allow), "action": action, "reason": reason, "today_open": today_open,
        }
        if allow:
            if action == "allow_exit_today":
                self._gate_log(
                    f"exit-{today_str}",
                    f"{bj_now_str(now_utc)} 放行 {side} {pair} 数量={amount:.6f} 价格={rate:.2f}：{reason}",
                )
            else:
                self._gate_log(
                    f"pass-{today_str}",
                    f"{bj_now_str(now_utc)} 入场闸门通过 {side} {pair} 数量={amount:.6f} "
                    f"价格={rate:.2f}（今日开盘={today_open if today_open else '未知'}，"
                    f"限制 {self._gate_max_hours:g}小时 / {self._gate_max_deviation * 100:g}%）",
                )
            return True
        if action in ("no_open", "exit_today_limit", "exit_today_cooldown"):
            self._gate_log(
                f"{action}-{today_str}",
                f"{bj_now_str(now_utc)} 拒绝 {side} {pair} 数量={amount:.6f} 价格={rate:.2f}：{reason}",
            )
            self._log_not_entered(
                f"gate_{action}", pair, side, rate, f"闸门拒绝(action={action}): {reason}", today_open
            )
            return False
        if action == "abandon":
            state["abandoned_date"] = today_str
            state["abandoned_reason"] = reason
            state["abandoned_at_bj"] = bj_now_str(now_utc)
            self._save_live_state(state)
            self._gate_log_last = (f"abandon-{today_str}", time.time())
            logger.warning("[GATE] ===== 放弃当日首次建仓 %s =====", bj_now_str(now_utc))
            logger.warning(
                "[GATE] 交易对=%s 方向=%s 数量=%.6f 现价=%.2f 今日开盘=%s 原因: %s",
                pair, side, amount, rate,
                f"{today_open:.2f}" if today_open else "未知", reason,
            )
            logger.warning(
                "[GATE] 已写入状态文件(%s)，今日(%s 北京日)后续不再尝试首次建仓；"
                "若今日发生平仓，后续再入场仅受冷却 %.0f 分钟与当日最多 %d 次限制",
                self._state_path, today_str,
                self._reentry_cooldown_min, self._reentry_max_per_day,
            )
            self._log_not_entered(
                "gate_abandon", pair, side, rate, f"放弃当日首次建仓: {reason}", today_open
            )
            return False
        # abandoned_before：此前已放弃当日首次建仓
        self._gate_log(
            f"abandoned-{today_str}",
            f"{bj_now_str(now_utc)} 拒绝 {side} {pair} 数量={amount:.6f} 价格={rate:.2f}：{reason}",
        )
        self._log_not_entered(
            "gate_abandoned_before", pair, side, rate, f"今日首次建仓此前已放弃: {reason}", today_open
        )
        return False
