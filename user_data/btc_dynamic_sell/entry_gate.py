"""实盘首次建仓闸门（纯逻辑，便于单测）。

规则：
- 信号日 T 收盘产生信号，T+1（UTC 当日）开盘建仓；
- 当前时间超过 T+1 00:00 UTC + max_hours（默认 2 小时）→ 放弃当日首次建仓；
- 现价相对 T+1 日线开盘价在“有利方向”偏离 >= max_deviation（默认 2%）
  （做多：现价 >= 开盘 * (1 + 2%)；做空：现价 <= 开盘 * (1 - 2%)）→ 放弃当日首次建仓；
- 以上任一触发即放弃当日首次建仓（调用方持久化 abandoned_date，当日后续不再尝试）；
- 若当日已发生过平仓（state.exit_dates 含当日 UTC 日期），后续再入场不受上述限制（一直有效）。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def evaluate_entry_gate(
    now_utc: datetime,
    rate: float,
    side: str,
    today_open: float | None,
    state: dict,
    max_hours: float = 2.0,
    max_deviation: float = 0.02,
) -> tuple[bool, str, str]:
    """返回 (allow, action, reason)。

    action:
      - ``allow_exit_today``: 当日已有平仓，放行且不受限制
      - ``allow``: 通过闸门
      - ``abandoned_before``: 当日首次建仓此前已放弃
      - ``abandon``: 本次判定放弃当日首次建仓（调用方需落盘状态）
    """
    now = _as_utc(now_utc)
    today = now.date().isoformat()
    exit_dates = {str(d) for d in (state.get("exit_dates") or [])}
    if today in exit_dates:
        return True, "allow_exit_today", f"今日({today} UTC)已有平仓记录，后续再入场不受限制"

    if state.get("abandoned_date") == today:
        prev = state.get("abandoned_reason") or "此前已放弃"
        return False, "abandoned_before", f"今日首次建仓此前已放弃（{prev}），当日不再尝试"

    if max_hours and max_hours > 0:
        deadline = datetime(
            now.year, now.month, now.day, tzinfo=timezone.utc
        ) + timedelta(hours=float(max_hours))
        if now > deadline:
            return (
                False,
                "abandon",
                f"已超过今日开盘(00:00 UTC)+{float(max_hours):g}小时"
                f"（截止 {deadline.strftime('%Y-%m-%d %H:%M UTC')}，当前 {now.strftime('%Y-%m-%d %H:%M UTC')}）",
            )

    if today_open and max_deviation and max_deviation > 0:
        open_px = float(today_open)
        rate = float(rate)
        is_long = str(side).lower() == "long"
        if is_long and rate >= open_px * (1.0 + float(max_deviation)):
            dev = rate / open_px - 1.0
            return (
                False,
                "abandon",
                f"现价 {rate:.2f} 较今日开盘 {open_px:.2f} 上涨 {dev * 100:.2f}% "
                f">= {float(max_deviation) * 100:g}%（有利方向偏离过大，不追高）",
            )
        if (not is_long) and rate <= open_px * (1.0 - float(max_deviation)):
            dev = 1.0 - rate / open_px
            return (
                False,
                "abandon",
                f"现价 {rate:.2f} 较今日开盘 {open_px:.2f} 下跌 {dev * 100:.2f}% "
                f">= {float(max_deviation) * 100:g}%（有利方向偏离过大，不追空）",
            )

    return True, "allow", "通过"
