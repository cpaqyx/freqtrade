"""按币种独立的滚仓保证金账本（live / dry-run 使用）。

每个币种一个 sleeve.json，保存在该币种的数据目录：
  - BTC:  user_data/data_btc_live/sleeve.json
  - 其他: user_data/data_other_live/<coin>/sleeve.json

字段含义：
  balance      当前该币种下一次开仓使用的保证金（手动加资/减资直接改这里）
  floor        保证金低于该值时暂停该币种开仓（默认 20）
  cap          单币保证金上限；平仓盈利使 balance 超过 cap 时，超出部分自动转入 reserve
  reserve      自动抽出的利润，仅作记录，不会自动转走资金（仍在合约账户里作缓冲）
  last_trade_id 最近一次已结算的 trade id（自动维护，请勿手改）
  created_at   首次创建时间（仅供排查）

并发说明：每个币种有独立单实例锁与独立账本文件，不会跨币种写同一个文件。
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class RollingSleeve:
    def __init__(
        self,
        path: Path,
        *,
        enabled: bool = False,
        initial: float = 0.0,
        floor: float = 20.0,
        cap_mult: float = 1.5,
    ) -> None:
        self.path = Path(path)
        self.enabled = bool(enabled)
        self.initial = float(initial or 0.0)
        self.floor = float(floor or 0.0)
        self.cap_mult = float(cap_mult or 1.5)
        self._warn_last: dict[str, float] = {}

    # ------------------------------------------------------------------ 基础读写
    def _default_state(self) -> dict[str, Any]:
        cap = round(self.initial * self.cap_mult, 2) if self.initial > 0 else 0.0
        return {
            "balance": round(self.initial, 2),
            "floor": self.floor,
            "cap": cap,
            "reserve": 0.0,
            "last_trade_id": 0,
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        }

    @staticmethod
    def _num(val: Any, default: float = 0.0) -> float:
        try:
            return float(val)
        except (TypeError, ValueError):
            return default

    def _normalize(self, data: dict) -> dict:
        st = dict(data)
        st.setdefault("balance", round(self.initial, 2))
        st.setdefault("floor", self.floor)
        st.setdefault("cap", round(self.initial * self.cap_mult, 2))
        st.setdefault("reserve", 0.0)
        st.setdefault("last_trade_id", 0)
        st["balance"] = self._num(st.get("balance"), 0.0)
        st["floor"] = self._num(st.get("floor"), self.floor)
        st["cap"] = self._num(st.get("cap"), 0.0)
        st["reserve"] = self._num(st.get("reserve"), 0.0)
        try:
            st["last_trade_id"] = int(st.get("last_trade_id") or 0)
        except (TypeError, ValueError):
            st["last_trade_id"] = 0
        return st

    def _read(self) -> dict | None:
        if not self.path.exists():
            return None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return self._normalize(data)
        except Exception as exc:
            logger.warning("[SLEEVE] 读取 %s 失败，将使用默认值重建: %s", self.path, exc)
        return None

    def _write(self, state: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)

    def ensure(self) -> dict:
        """确保账本文件存在并返回当前状态；已存在则保留用户手改值。"""
        if not self.enabled:
            return {}
        exists = self.path.exists()
        state = self._read() if exists else None
        if exists and state is None:
            # 文件存在但 JSON 损坏/字段异常：拒绝自动重建，避免覆盖用户手改内容或丢失滚仓记录
            raise ValueError(f"账本文件存在但无法解析: {self.path}")
        if state is None:
            if self.initial <= 0:
                raise ValueError(
                    f"[SLEEVE] 初始化失败：需要正数初始保证金（stake_amount），当前={self.initial}"
                )
            state = self._default_state()
            self._write(state)
            logger.info(
                "[SLEEVE] 已创建账本 %s: balance=%.2f floor=%.2f cap=%.2f",
                self.path, state["balance"], state["floor"], state["cap"],
            )
        return state

    # ------------------------------------------------------------------ 查询与更新
    def status(self) -> dict:
        if not self.enabled:
            return {}
        return self.ensure()

    def _log_throttled(self, key: str, msg: str, *args, level: str = "warning",
                       interval: float = 300.0) -> None:
        now = time.time()
        if now - self._warn_last.get(key, 0.0) < interval:
            return
        self._warn_last[key] = now
        getattr(logger, level)(msg, *args)

    def record_close(self, trade_id: int, pnl_abs: float) -> dict | None:
        """平仓后把净盈亏（含手续费/资金费）滚入下一笔保证金；幂等。"""
        if not self.enabled:
            return None
        try:
            state = self.ensure()
            tid = int(trade_id)
            if tid <= int(state.get("last_trade_id") or 0):
                return state
            before = self._num(state["balance"])
            pnl = float(pnl_abs or 0.0)
            after = before + pnl
            cap = self._num(state.get("cap"))
            skim = 0.0
            if cap > 0 and after > cap:
                skim = after - cap
                after = cap
                state["reserve"] = self._num(state.get("reserve")) + skim
            state["balance"] = round(after, 4)
            state["last_trade_id"] = tid
            state["last_pnl"] = round(pnl, 4)
            state["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            self._write(state)
            extra = f" 超出上限转 reserve +{skim:.2f}" if skim > 0 else ""
            logger.info(
                "[SLEEVE] 平仓结算 trade=%s 盈亏=%+.2f USDT：保证金 %.2f -> %.2f%s "
                "(下限 %.2f / 上限 %.2f / reserve %.2f)",
                tid, pnl, before, after, extra,
                self._num(state["floor"]), cap, self._num(state["reserve"]),
            )
            if self._num(state["floor"]) > 0 and after < self._num(state["floor"]):
                logger.warning(
                    "[SLEEVE] 保证金 %.2f 已低于下限 %.2f，该币种暂停开仓；"
                    "如已向账户加资，请手动修改 %s 的 balance",
                    after, self._num(state["floor"]), self.path,
                )
            return state
        except Exception:
            logger.exception("[SLEEVE] 平仓结算更新失败（trade=%s）", trade_id)
            return None

    def resolve_entry_stake(self) -> tuple[float | None, str]:
        """返回 (目标保证金, 说明)。目标为 None 表示应拒绝本次开仓。"""
        if not self.enabled:
            return None, "未启用"
        try:
            state = self.ensure()
        except Exception as exc:
            return None, f"账本异常: {exc}"
        bal = self._num(state.get("balance"))
        floor = self._num(state.get("floor"))
        cap = self._num(state.get("cap"))
        if bal <= 0:
            return None, f"balance={bal:.2f} <= 0"
        if floor > 0 and bal < floor:
            return None, f"balance={bal:.2f} 低于下限 floor={floor:.2f}"
        if cap > 0 and bal > cap:
            return cap, f"balance={bal:.2f} 超过上限 cap={cap:.2f}，按 cap 执行"
        return bal, ""
