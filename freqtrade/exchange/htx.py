"""HTX exchange subclass"""

import logging
from datetime import datetime, timedelta, timezone

from freqtrade.constants import BuySell
from freqtrade.enums import CandleType, MarginMode, TradingMode
from freqtrade.exchange import Exchange
from freqtrade.exchange.exchange_types import FtHas
from freqtrade.exchange.exchange_utils_timeframe import (
    timeframe_to_msecs,
    timeframe_to_prev_date,
)
from freqtrade.util.datetime_helpers import dt_ts


logger = logging.getLogger(__name__)

# HTX USDT 本位永续日线以北京时间 00:00（UTC 16:00）为日界。
# 为适配 freqtrade 以 UTC 00:00 为网格的日线调度，适配层在读取 1d 永续 K 线时
# 将时间戳统一后移 8 小时（北京时间自然日 D 的开盘 UTC 16:00(D-1) -> D 00:00 UTC），
# 即用“会话日标签”表示北京自然日；策略侧再按 UTC+8 会话时钟做全部日期判定。
SESSION_OFFSET_HOURS = 8
SESSION_OFFSET_MS = SESSION_OFFSET_HOURS * 3600 * 1000


class Htx(Exchange):
    """HTX exchange class.
    Contains adjustments needed for Freqtrade to work with this exchange.
    """

    _ft_has: FtHas = {
        "stoploss_on_exchange": True,
        "stop_price_param": "stopPrice",
        "stop_price_prop": "stopPrice",
        "stoploss_order_types": {"limit": "stop-limit"},
        "l2_limit_range": [5, 10, 20],
        "l2_limit_range_required": False,
        "ohlcv_candle_limit_per_timeframe": {
            "1w": 500,
            "1M": 500,
            "1d": 2000,
        },
        "trades_has_history": False,  # Endpoint doesn't have a "since" parameter
        # HTX 资金费历史接口单页最多 100 条（8h 一次）
        "funding_fee_candle_limit": 100,
        "funding_history_limit": 100,
    }

    # HTX ccxt 未实现 setMarginMode（逐仓/全仓通过下单参数 margin_mode 传递），
    # 本适配仅启用全仓 cross；逐仓暂不支持。
    _supported_trading_mode_margin_pairs = [
        (TradingMode.SPOT, MarginMode.NONE),
        (TradingMode.FUTURES, MarginMode.CROSS),
    ]

    @property
    def _ccxt_config(self) -> dict:
        cfg = dict(super()._ccxt_config)
        if self.trading_mode == TradingMode.FUTURES:
            opts = dict(cfg.get("options") or {})
            opts.setdefault("defaultMarginMode", "cross")
            cfg["options"] = opts
        return cfg

    async def _async_get_candle_history(
        self,
        pair: str,
        timeframe: str,
        candle_type: CandleType,
        since_ms: int | None = None,
    ):
        """读取 K 线；HTX 永续 1d 按 UTC+8 日界，时间戳统一平移到会话日 00:00 UTC。"""
        res = await super()._async_get_candle_history(
            pair, timeframe, candle_type, since_ms=since_ms
        )
        if candle_type == CandleType.FUTURES and timeframe == "1d":
            p, tf, ct, data, drop_incomplete = res
            if data:
                data = [[row[0] + SESSION_OFFSET_MS, *row[1:]] for row in data]
            return p, tf, ct, data, drop_incomplete
        return res

    def _now_is_time_to_refresh(
        self, pair: str, timeframe: str, candle_type: CandleType
    ) -> bool:
        """HTX 永续 1d 的实际换线时点为 UTC 16:00（北京时间 00:00），
        用 UTC+8 会话时钟判断是否已出现新的已收盘日线。"""
        if not (timeframe == "1d" and candle_type == CandleType.FUTURES):
            return super()._now_is_time_to_refresh(pair, timeframe, candle_type)

        pair_key = (pair, timeframe, candle_type)
        if pair_key not in self._pairs_last_refresh_time:
            return True
        interval_in_msec = timeframe_to_msecs(timeframe)
        plr = self._pairs_last_refresh_time[pair_key] + interval_in_msec
        session_now = datetime.now(timezone.utc) + timedelta(hours=SESSION_OFFSET_HOURS)
        now = dt_ts(timeframe_to_prev_date(timeframe, session_now))
        if plr >= now:
            return False

        last_poll = self._pairs_last_poll_time.get(pair_key, 0)
        if last_poll < now:
            return True
        if last_poll < (now + self._ohlcv_candle_grace_ms(timeframe)):
            return True
        return dt_ts() >= (last_poll + self._ohlcv_max_poll_interval_ms)

    def get_liquidation_price(
        self,
        pair: str,
        open_rate: float,
        is_short: bool,
        amount: float,
        stake_amount: float,
        leverage: float,
        wallet_balance: float,
        open_trades: list | None = None,
    ) -> float | None:
        """HTX 仅启用全仓 cross：强平由交易所账户级风控引擎计算，freqtrade 基类只支持逐仓公式。

        返回 None 表示不做本地强平价推算（回测/模拟不额外模拟全仓强平，实盘由 HTX 接管强平）。
        """
        if self.margin_mode == MarginMode.ISOLATED:
            return super().get_liquidation_price(
                pair=pair,
                open_rate=open_rate,
                is_short=is_short,
                amount=amount,
                stake_amount=stake_amount,
                leverage=leverage,
                wallet_balance=wallet_balance,
                open_trades=open_trades,
            )
        return None

    def _get_stop_params(self, side: BuySell, ordertype: str, stop_price: float) -> dict:
        params = self._params.copy()
        params.update(
            {
                "stopPrice": stop_price,
                "operator": "lte",
            }
        )
        return params
