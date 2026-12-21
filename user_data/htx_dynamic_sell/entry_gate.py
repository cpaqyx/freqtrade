"""HTX 实盘首次建仓闸门（纯逻辑，便于单测）。

说明：本模块所有时间均为“会话时钟”（UTC+8 北京日界，以 UTC 日期标签表示北京自然日），
HTX 日线每日在北京时间 00:00（= UTC 16:00）开盘/换线，调用方传入 now_session = now_utc + 8h。

规则：
- 信号日 T 收盘产生信号，T+1 日线开盘（北京 00:00 / UTC 16:00）建仓；
- 当前时间超过 T+1 日线开盘 + max_hours（默认 2 小时）→ 放弃当日首次建仓；
- 现价相对 T+1 日线开盘价在“有利方向”偏离 >= max_deviation（默认 2%）
  （做多：现价 >= 开盘 * (1 + 2%)；做空：现价 <= 开盘 * (1 - 2%)）→ 放弃当日首次建仓；
- 以上任一触发即放弃当日首次建仓（调用方持久化 abandoned_date=会话日，当日后续不再尝试）；
- 若当日已发生过平仓（state.exit_dates 含会话日），后续再入场不受 2 小时/2% 限制，
  但受再入场次数上限（默认当日最多 1 次）与平仓后冷却时间（默认 30 分钟）约束；
- require_open=True 且无法取得今日开盘价时拒绝本次入场（fail-closed，不写入放弃状态，稍后重试）。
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
    require_open: bool = False,
    reentry_cooldown_min: float = 30.0,
    reentry_max_per_day: int = 1,
) -> tuple[bool, str, str]:
    """返回 (allow, action, reason)。

    action:
      - ``allow_exit_today``: 当日已有平仓，冷却结束且未超再入场次数上限，放行且不受 2h/2% 限制
      - ``exit_today_limit``: 当日已平仓但再入场次数已达上限
      - ``exit_today_cooldown``: 当日已平仓但仍在冷却时间内
      - ``allow``: 通过闸门
      - ``abandoned_before``: 当日首次建仓此前已放弃
      - ``abandon``: 本次判定放弃当日首次建仓（调用方需落盘状态）
      - ``no_open``: 无法取得今日开盘价且 require_open=True，本次拒绝（不落盘放弃状态）
    """
    now = _as_utc(now_utc)
    today = now.date().isoformat()
    exit_dates = {str(d) for d in (state.get("exit_dates") or [])}
    if today in exit_dates:
        reentry_count = 0
        if str(state.get("reentry_date") or "") == today:
            try:
                reentry_count = int(state.get("reentry_count") or 0)
            except (TypeError, ValueError):
                reentry_count = 0
        if reentry_max_per_day is not None and int(reentry_max_per_day) >= 0 and \
                reentry_count >= int(reentry_max_per_day):
            return (
                False,
                "exit_today_limit",
                f"今日({today} 北京日)已平仓，再入场已达当日上限"
                f"（{int(reentry_max_per_day)} 次，当前已再入场 {reentry_count} 次），不再尝试",
            )
        if reentry_cooldown_min and float(reentry_cooldown_min) > 0:
            exit_ts = state.get("last_exit_ts")
            try:
                exit_ts_f = float(exit_ts) if exit_ts is not None else None
            except (TypeError, ValueError):
                exit_ts_f = None
            if exit_ts_f is not None:
                elapsed_min = (now.timestamp() - exit_ts_f) / 60.0
                if elapsed_min < float(reentry_cooldown_min):
                    wait_min = float(reentry_cooldown_min) - elapsed_min
                    return (
                        False,
                        "exit_today_cooldown",
                        f"今日({today} 北京日)已平仓，距平仓 {elapsed_min:.1f} 分钟，"
                        f"冷却需 {float(reentry_cooldown_min):g} 分钟（再等 {wait_min:.1f} 分钟）",
                    )
        return True, "allow_exit_today", f"今日({today} 北京日)已有平仓记录，后续再入场不受 2h/2% 限制"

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
                f"已超过今日日线开盘(北京 00:00 / UTC 16:00)+{float(max_hours):g}小时"
                f"（截止 {deadline.strftime('%Y-%m-%d %H:%M')} 北京日界，当前 {now.strftime('%Y-%m-%d %H:%M')} 北京日界）",
            )

    if max_deviation and max_deviation > 0:
        if not today_open:
            if require_open:
                return (
                    False,
                    "no_open",
                    "无法获取今日日线开盘价，本次入场拒绝（fail-closed，稍后自动重试）",
                )
        else:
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
