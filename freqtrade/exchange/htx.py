"""HTX exchange subclass"""

import logging
from datetime import datetime, timedelta, timezone

import ccxt

from freqtrade.constants import BuySell
from freqtrade.enums import CandleType, MarginMode, TradingMode
from freqtrade.exceptions import InvalidOrderException
from freqtrade.exchange import Exchange
from freqtrade.exchange.exchange_types import CcxtOrder, FtHas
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
        # 线性永续止损（sl 触发单）触发价参数/响应字段均为 stopLossPrice（与 Bitget futures 一致）
        "stop_price_param": "stopLossPrice",
        "stop_price_prop": "stopLossPrice",
        # 线性永续（v5 /algo/order）：stopLossPrice -> type='sl' 触发单（market 时触发后市价成交）
        "stoploss_order_types": {"market": "market", "limit": "stop-limit"},
        # 线性合约算法单（触发单）需带 stop/trigger 标记才能查询/撤销（ccxt fetch/cancel algo 分支）
        "stoploss_query_requires_stop_flag": True,
        # 线性合约支持 post-only（ccxt 识别 timeInForce=PO -> type=post_only）
        "order_time_in_force": ["GTC", "FOK", "IOC", "PO"],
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

    # HTX 账户可能是双向持仓（dual_side / hedge）或单向持仓（single_side）；
    # 双向持仓下单必须带 position_side=long/short，否则 HTX 返回 code=1497。
    _htx_dual_side: bool | None = None

    @property
    def _ccxt_config(self) -> dict:
        cfg = dict(super()._ccxt_config)
        # 让 ccxt 保存最近一次响应原文，便于排查未映射的 HTX 业务错误码。
        cfg.setdefault("enableLastJsonResponse", True)
        if self.trading_mode == TradingMode.FUTURES:
            opts = dict(cfg.get("options") or {})
            opts.setdefault("defaultMarginMode", "cross")
            cfg["options"] = opts
        return cfg

    def _load_htx_position_mode(self, force: bool = False) -> bool | None:
        """查询并缓存 HTX 持仓模式；返回 True 表示双向持仓（dual_side）。"""
        if not force and self._htx_dual_side is not None:
            return self._htx_dual_side
        if self.trading_mode != TradingMode.FUTURES:
            self._htx_dual_side = False
            return False
        try:
            resp = self._api.contractPrivateGetV5PositionMode()
            data = resp.get("data") if isinstance(resp, dict) else None
            mode = data.get("position_mode") if isinstance(data, dict) else None
            if mode in ("dual_side", "single_side"):
                self._htx_dual_side = mode == "dual_side"
                logger.info("HTX position mode: %s", mode)
            else:
                logger.warning("Unexpected HTX position mode response: %s", resp)
        except ccxt.BaseError as e:
            logger.warning("Unable to query HTX position mode: %s", e)
        return self._htx_dual_side

    def additional_exchange_init(self) -> None:
        super().additional_exchange_init()
        if self.trading_mode == TradingMode.FUTURES and not self._config.get("dry_run"):
            self._load_htx_position_mode(force=True)

    def _get_params(
        self,
        side: BuySell,
        ordertype: str,
        leverage: float,
        reduceOnly: bool,
        time_in_force: str = "GTC",
    ) -> dict:
        params = super()._get_params(
            side=side,
            ordertype=ordertype,
            leverage=leverage,
            reduceOnly=reduceOnly,
            time_in_force=time_in_force,
        )
        if self.trading_mode == TradingMode.FUTURES and not self._config.get("dry_run"):
            if self._load_htx_position_mode():
                # 双向持仓：开多(buy,非平仓)/平空(buy,平仓) 均为 long，
                # 开空(sell,非平仓)/平多(sell,平仓) 均为 short。
                is_long = (side == "buy") != reduceOnly
                params["position_side"] = "long" if is_long else "short"
        return params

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

    def create_order(
        self,
        *,
        pair: str,
        ordertype: str,
        side: BuySell,
        amount: float,
        rate: float,
        leverage: float,
        time_in_force: str = "GTC",
        reduceOnly: bool = False,
        initial_order: bool = True,
    ) -> CcxtOrder:
        """下单；若 HTX 响应缺少有效订单号，附加业务响应原文便于定位。

        背景：ccxt htx 的 handle_errors 对部分 v5 业务错误码未映射，会吞掉异常并返回
        空订单对象（id=None）。基类会拦截这类响应并抛 InvalidOrderException，但此时
        order['info'] 通常为空，这里补打 ccxt 保存的原始 JSON（含 HTX code/message）。
        """
        try:
            return super().create_order(
                pair=pair,
                ordertype=ordertype,
                side=side,
                amount=amount,
                rate=rate,
                leverage=leverage,
                time_in_force=time_in_force,
                reduceOnly=reduceOnly,
                initial_order=initial_order,
            )
        except InvalidOrderException as e:
            if "no valid order id" not in str(e):
                raise
            raw = getattr(self._api, "last_json_response", None)
            if raw is None:
                raw = getattr(self._api, "last_http_response", None)
            raw_str = str(raw)
            if len(raw_str) > 1000:
                raw_str = raw_str[:1000] + "...(truncated)"
            raise InvalidOrderException(f"{e} HTX raw response: {raw_str}") from e

    def _get_stop_params(self, side: BuySell, ordertype: str, stop_price: float) -> dict:
        params = self._params.copy()
        params["stopPrice"] = stop_price
        if self.trading_mode == TradingMode.FUTURES:
            # 线性永续（v5 /algo/order）：必须传 stopLossPrice（ccxt 映射为 type='sl' +
            # sl_trigger_price，type 合法）；stopPrice 会生成 type='market'+trigger_price，
            # 被 HTX 拒绝（code 1067 "The type field is invalid"）。
            # order_price_type=market：触发后市价成交（对应 stop_market）。
            # 不传 operator（v5 线性合约无该字段）。双向持仓需带 position_side（平仓方向）。
            params.pop("stopPrice", None)
            params["stopLossPrice"] = stop_price
            if ordertype == "market":
                params["order_price_type"] = "market"
            if not self._config.get("dry_run") and self._load_htx_position_mode():
                is_long = (side == "buy") != True  # reduceOnly=True：sell 平多 -> long
                params["position_side"] = "long" if is_long else "short"
            return params
        params["operator"] = "lte"
        return params
