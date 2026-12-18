"""qlib base 动态止损规则在 freqtrade 中的精确重放。

规则（做空，做多镜像；与 qlib s4_labels.py / s15 一致）：
- 在 T 日收盘产生信号，T+1 开盘价 E 建仓；
- 初始止损：做空 max(MA6(T)*(1+ma_buffer), E*(1+initial_stop_pct))；
              做多 min(MA6(T)*(1-ma_buffer), E*(1-initial_stop_pct))；
- 持仓期间每根已收盘 K 线：做空 extreme=min(extreme, close)，
  当 extreme <= trigger*(1-ratchet_step) 时 stop=extreme*(1+trail_pct)、trigger=extreme；
  做多镜像（trigger*(1+ratchet_step)，stop=extreme*(1-trail_pct)）；
- 第 k 根 K 线判定：先看开盘是否跳空穿过当前止损（按开盘价成交，gap_open），
  再看最高/最低价是否触及止损（按止损价成交，首根为 entry_day_stop，否则 stop）；
- 数据最后一根若仍未止损：按收盘价强平（data_end，仅回测/对齐模式）。

重放只使用当前 K 线之前已收盘的数据（stop 为“第 k 根 K 线适用的止损价”），
因此与 qlib 逐笔一致。custom_stoploss 关闭，全部通过 custom_exit + custom_exit_price 实现。
"""
from __future__ import annotations


def compute_stop_series(open_, high, low, close, ma, e: int, k: int,
                        short: bool, params: dict, entry_price: float | None = None) -> float:
    """计算第 k 根 K 线（e<=k）适用的止损价：用 e 的开盘价与截至 k-1 的收盘价重放。"""
    ma_period_buf = float(params["ma_buffer"])
    initial_stop_pct = float(params["initial_stop_pct"])
    ratchet_step = float(params["ratchet_step"])
    trail_pct = float(params["trail_pct"])
    E = float(open_[e]) if entry_price is None else float(entry_price)
    ma_t = float(ma[e - 1])
    if short:
        stop = max(ma_t * (1.0 + ma_period_buf), E * (1.0 + initial_stop_pct))
        extreme = E
        trigger = E
        for j in range(e, k):
            c = float(close[j])
            if c < extreme:
                extreme = c
            if extreme <= trigger * (1.0 - ratchet_step):
                stop = extreme * (1.0 + trail_pct)
                trigger = extreme
    else:
        stop = min(ma_t * (1.0 - ma_period_buf), E * (1.0 - initial_stop_pct))
        extreme = E
        trigger = E
        for j in range(e, k):
            c = float(close[j])
            if c > extreme:
                extreme = c
            if extreme >= trigger * (1.0 + ratchet_step):
                stop = extreme * (1.0 - trail_pct)
                trigger = extreme
    return stop


def exit_decision(data: dict, e: int, k: int, short: bool, params: dict,
                  allow_data_end: bool, cur_rate: float | None = None,
                  entry_price: float | None = None) -> tuple[str, float] | None:
    """给定入场 K 线下标 e 与当前 K 线下标 k，返回 (exit_reason, exit_price) 或 None。"""
    if e < 1 or k < e:
        return None
    o = data["open"]
    h = data["high"]
    l = data["low"]
    c = data["close"]
    ma = data["ma"]
    stop = compute_stop_series(o, h, l, c, ma, e, k, short, params, entry_price)
    # 盘中实时（未收盘 K 线）：用最新价更新当前 K 线的最高/最低
    hk, lk = float(h[k]), float(l[k])
    if cur_rate is not None and k == len(c) - 1:
        hk = max(hk, float(cur_rate))
        lk = min(lk, float(cur_rate))
    if short:
        if float(o[k]) >= stop:
            return ("entry_day_stop" if k == e else "gap_open", float(o[k]))
        if hk >= stop:
            return ("entry_day_stop" if k == e else "stop", stop)
    else:
        if float(o[k]) <= stop:
            return ("entry_day_stop" if k == e else "gap_open", float(o[k]))
        if lk <= stop:
            return ("entry_day_stop" if k == e else "stop", stop)
    if allow_data_end and k == len(c) - 1:
        return ("data_end", float(c[k]))
    return None
