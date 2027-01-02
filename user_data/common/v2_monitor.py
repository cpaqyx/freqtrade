"""Maker v2（合约版方案 B）dry-run / 实盘监控与告警（阈值见 2026-12-31_Maker执行_实盘配置与监控.md §5）。

覆盖指标：
1. 限价成交率 = 成交信号数 / 有效信号数；< 90% 连续 5 个信号日 → 告警（v2_fill_rate）
2. 漏单率 = 未成交信号 / 有效信号；> 10% → 告警（v2_miss_rate）
3. 止损滑点 |exit/stop - 1|：单笔 > 5bp 或近 20 笔均值 > 3bp → 告警（v2_slip_single / v2_slip_avg）
4. 止损委托存在性：持仓中（已建仓）无 reduce-only 止损单 → 立即告警并暂停开新仓（v2_stop_missing）
5. 实际每笔净收益：最近 20 笔已平仓交易均值 < 0 → 告警（v2_avg_net）
6. 单实例权益回撤（已平仓累计盈亏峰值回撤）：超过 -30% → 告警（v2_drawdown）
7. 资金费偏差：持仓预期资金费（CSV 费率×名义）与实际 funding_fees 偏差 > 0.05%/日 连续 3 日 → 告警（v2_funding_dev）
8. 止损规则一致性：本地重放目标止损与 trade.stop_loss 偏离超过阈值 → 告警（v2_stop_mismatch）

状态持久化到数据目录（v2_monitor_state.json / dry-run 时 v2_monitor_state_dryrun.json），重启不丢。
所有检查均容错：异常只记录日志，不影响交易主流程。
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)

# 阈值（监控文档 §5）
FILL_RATE_MIN = 0.90           # 限价成交率 < 90%
FILL_RATE_DAYS = 5             # 连续 5 日
MISS_RATE_MAX = 0.10           # 漏单率 > 10%
SLIP_SINGLE_BP = 5.0           # 单笔止损滑点 > 5bp
SLIP_AVG_BP = 3.0              # 20 笔均值 > 3bp
SLIP_AVG_N = 20
AVG_NET_N = 20                 # 每笔净收益 20 笔均值 < 0
DRAWDOWN_MAX = -0.30           # 组合/实例回撤超过 -30%
FUNDING_DEV_DAILY = 0.0005     # 资金费偏差 > 0.05%/日
FUNDING_DEV_DAYS = 3
STOP_MISMATCH_TOL = 0.002      # 本地 stop 与目标止损相对偏差 > 0.2%


def _load(path: Path) -> dict:
    try:
        if path.exists() and path.stat().st_size > 0:
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def _save(path: Path, data: dict) -> None:
    try:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        logger.debug("[V2MON] 状态保存失败", exc_info=True)


class V2Monitor:
    """单实例 Maker v2 监控器（线程/进程内单例，由 Mixin 懒加载）。"""

    def __init__(self, data_dir: Path, dry_run: bool = False):
        self.data_dir = Path(data_dir)
        name = "v2_monitor_state_dryrun.json" if dry_run else "v2_monitor_state.json"
        self.path = self.data_dir / name
        self.state: dict = _load(self.path)
        self.state.setdefault("days", {})
        self.state.setdefault("slips_bp", [])
        self.state.setdefault("closed", [])
        self.state.setdefault("funding_days", {})
        self._last_obs = 0.0
        self._dirty = False

    # ------------------------------------------------------------ 记录事件
    def _day_rec(self, day: str) -> dict:
        d = self.state["days"].setdefault(day, {})
        d.setdefault("sig", 0)
        d.setdefault("fill", 0)
        d.setdefault("unfill", 0)
        return d

    def record_signal(self, strategy, ctx: dict) -> None:
        try:
            if not (ctx.get("enter_long") or ctx.get("enter_short")):
                return
            day = str(ctx.get("eff_day") or ctx.get("signal_day") or "")
            if not day:
                return
            rec = self._day_rec(day)
            key = f"{day}|{ctx.get('signal_day')}|{'L' if ctx.get('enter_long') else 'S'}"
            seen = self.state.setdefault("sig_keys", [])
            if key in seen:
                return
            seen.append(key)
            self.state["sig_keys"] = seen[-200:]
            rec["sig"] = int(rec.get("sig", 0)) + 1
            self._dirty = True
            self.flush()
        except Exception:
            logger.debug("[V2MON] 记录信号失败", exc_info=True)

    def record_entry_filled(self, strategy, trade, current_time) -> None:
        try:
            day = strategy._v2_day_of(current_time).isoformat()
            rec = self._day_rec(day)
            rec["fill"] = int(rec.get("fill", 0)) + 1
            self._dirty = True
            self.flush()
        except Exception:
            logger.debug("[V2MON] 记录成交失败", exc_info=True)

    def record_entry_unfilled(self, strategy, order) -> None:
        try:
            day = strategy._v2_day_of(order.order_date_utc).isoformat()
            rec = self._day_rec(day)
            rec["unfill"] = int(rec.get("unfill", 0)) + 1
            self._dirty = True
            self.flush()
        except Exception:
            logger.debug("[V2MON] 记录漏单失败", exc_info=True)

    def record_exit(self, trade_id: int, stop_price: float, fill_price: float) -> None:
        try:
            stop = float(stop_price)
            fill = float(fill_price)
            if stop <= 0 or fill <= 0:
                return
            bp = abs(fill / stop - 1.0) * 1e4
            slips = list(self.state.get("slips_bp") or [])
            slips.append({"id": int(trade_id), "bp": round(bp, 3)})
            self.state["slips_bp"] = slips[-200:]
            self._dirty = True
            self.flush()
        except Exception:
            logger.debug("[V2MON] 记录止损滑点失败", exc_info=True)

    # ------------------------------------------------------------ 告警封装
    @staticmethod
    def _notify(alert, key: str, title: str, body: str) -> None:
        if alert is not None:
            try:
                alert.notify(key, title, body)
            except Exception:
                logger.debug("[V2MON] 告警发送失败 key=%s", key, exc_info=True)

    @staticmethod
    def _resolve(alert, key: str, title: str, body: str) -> None:
        if alert is not None:
            try:
                alert.resolve(key, title, body)
            except Exception:
                logger.debug("[V2MON] 告警恢复发送失败 key=%s", key, exc_info=True)

    # ------------------------------------------------------------ 周期检查
    def observe(self, strategy, alert, now: datetime | None = None) -> None:
        now_ts = time.time()
        if now_ts - self._last_obs < 60:
            return
        self._last_obs = now_ts
        now = now or datetime.now(timezone.utc)
        try:
            self._check_rates(alert, strategy, now)
            self._check_slip(alert)
            self._check_trades(alert, strategy, now)
            self._check_stop_existence(alert, strategy, now)
            self._check_funding(alert, strategy, now)
            if self._dirty:
                self.flush()
        except Exception:
            logger.debug("[V2MON] 周期检查异常", exc_info=True)

    def _check_rates(self, alert, strategy, now: datetime) -> None:
        today = strategy._v2_day_of(now).isoformat()
        days = sorted(d for d in (self.state.get("days") or {}) if d < today)
        if not days:
            return
        # 最新有信号的已完成交易日漏单率
        last_sig_day = None
        for d in reversed(days):
            rec = self.state["days"][d]
            if int(rec.get("sig", 0)) > 0:
                last_sig_day = d
                break
        if last_sig_day:
            rec = self.state["days"][last_sig_day]
            sig = int(rec.get("sig", 0))
            unfill = int(rec.get("unfill", 0))
            miss = unfill / sig if sig else 0.0
            if sig >= 1 and miss > MISS_RATE_MAX:
                self._notify(
                    alert, "v2_miss_rate", "Maker v2 漏单率超阈值",
                    f"最新信号日 {last_sig_day} 漏单率 {miss:.1%}（{unfill}/{sig}）> {MISS_RATE_MAX:.0%}；"
                    "请检查 post-only 拒单、盘口深度与挂单延迟。",
                )
            else:
                self._resolve(alert, "v2_miss_rate", "Maker v2 漏单率恢复正常",
                              f"{last_sig_day} 漏单率 {miss:.1%}")
        # 连续 5 个信号日成交率 < 90%
        sig_days = [d for d in days if int(self.state["days"][d].get("sig", 0)) > 0]
        low_streak: list[str] = []
        for d in reversed(sig_days[-FILL_RATE_DAYS * 2:]):
            rec = self.state["days"][d]
            sig = int(rec.get("sig", 0))
            fill = int(rec.get("fill", 0))
            if sig > 0 and (fill / sig) < FILL_RATE_MIN:
                low_streak.append(d)
            else:
                break
        if len(low_streak) >= FILL_RATE_DAYS:
            self._notify(
                alert, "v2_fill_rate", "Maker v2 限价成交率持续偏低",
                f"连续 {len(low_streak)} 个信号日限价成交率 < {FILL_RATE_MIN:.0%}（最近 {list(reversed(low_streak))[:5]}）；"
                "请检查 post-only 拒单、盘口深度、挂单延迟，评估是否降低 d。",
            )
        elif sig_days:
            self._resolve(alert, "v2_fill_rate", "Maker v2 限价成交率恢复正常", "连续低成交率已解除")

    def _check_slip(self, alert) -> None:
        slips = list(self.state.get("slips_bp") or [])
        if not slips:
            return
        recent = [float(s["bp"]) for s in slips[-SLIP_AVG_N:]]
        last = recent[-1] if recent else 0.0
        if last > SLIP_SINGLE_BP:
            self._notify(
                alert, "v2_slip_single", "Maker v2 单笔止损滑点超阈值",
                f"最近一笔止损滑点 {last:.2f}bp > {SLIP_SINGLE_BP:g}bp；请检查 mark 触发与流动性，"
                "评估改 stop_limit 或加缓冲。",
            )
        if len(recent) >= SLIP_AVG_N:
            avg = sum(recent) / len(recent)
            if avg > SLIP_AVG_BP:
                self._notify(
                    alert, "v2_slip_avg", "Maker v2 止损滑点均值超阈值",
                    f"最近 {len(recent)} 笔止损平均滑点 {avg:.2f}bp > {SLIP_AVG_BP:g}bp。",
                )
            else:
                self._resolve(alert, "v2_slip_avg", "Maker v2 止损滑点恢复正常",
                              f"最近 {len(recent)} 笔均值 {avg:.2f}bp")
        if last <= SLIP_SINGLE_BP:
            self._resolve(alert, "v2_slip_single", "Maker v2 单笔止损滑点恢复正常",
                          f"最近一笔 {last:.2f}bp")

    def _check_trades(self, alert, strategy, now: datetime) -> None:
        try:
            from freqtrade.persistence import Trade
            trades = Trade.get_trades_proxy(is_open=False)
        except Exception:
            trades = []
        if not trades:
            return
        try:
            ordered = sorted(trades, key=lambda t: (t.close_date or now))
        except Exception:
            ordered = list(trades)
        # 每笔净收益：最近 20 笔均值 < 0
        recent = ordered[-AVG_NET_N:]
        if len(recent) >= AVG_NET_N:
            vals = [float(t.close_profit or 0.0) for t in recent]
            avg = sum(vals) / len(vals)
            if avg < 0:
                self._notify(
                    alert, "v2_avg_net", "Maker v2 每笔净收益为负",
                    f"最近 {len(vals)} 笔已平仓交易平均净收益 {avg:.4%} < 0；"
                    "请暂停并复核模型/执行偏差。",
                )
            else:
                self._resolve(alert, "v2_avg_net", "Maker v2 每笔净收益恢复正常",
                              f"最近 {len(vals)} 笔均值 {avg:.4%}")
        # 权益回撤（已平仓累计盈亏峰值回撤；基准=初始保证金）
        try:
            base = float(strategy._cfg.get("stake_amount") or 0.0)
            if not (base and base > 0):
                base = float(getattr(getattr(strategy, "_sleeve", None), "initial", 0.0) or 0.0)
            if base <= 0:
                base = 1.0
            cum = 0.0
            peak = base
            max_dd = 0.0
            for t in ordered:
                cum += float(t.close_profit_abs or 0.0)
                eq = base + cum
                if eq > peak:
                    peak = eq
                dd = (eq - peak) / peak if peak > 0 else 0.0
                if dd < max_dd:
                    max_dd = dd
            if max_dd <= DRAWDOWN_MAX:
                self._notify(
                    alert, "v2_drawdown", "Maker v2 权益回撤超阈值",
                    f"已平仓权益自峰值回撤 {max_dd:.2%}（阈值 {DRAWDOWN_MAX:.0%}）；"
                    "建议减半仓位或暂停，复核是否执行偏差。",
                )
            elif max_dd > DRAWDOWN_MAX * 0.8:
                self._resolve(alert, "v2_drawdown", "Maker v2 权益回撤恢复正常",
                              f"当前最大回撤 {max_dd:.2%}")
        except Exception:
            logger.debug("[V2MON] 回撤计算失败", exc_info=True)

    def _check_stop_existence(self, alert, strategy, now: datetime) -> None:
        """持仓中必须始终存在 reduce-only 止损委托；缺失立即告警并暂停开新仓。"""
        try:
            from freqtrade.persistence import Trade
            open_trades = Trade.get_trades_proxy(is_open=True)
        except Exception:
            open_trades = []
        missing: list[str] = []
        for tr in open_trades:
            try:
                if not getattr(tr, "has_open_position", False):
                    continue
                opened = getattr(tr, "open_date_utc", None)
                if opened is not None:
                    age = (now - pd.Timestamp(opened).tz_convert("UTC")).total_seconds() \
                        if pd.Timestamp(opened).tzinfo else (now - pd.Timestamp(opened, tz="UTC")).total_seconds()
                    if age < 120:
                        continue
                sls = [o for o in (tr.orders or [])
                       if o.ft_order_side == "stoploss" and o.ft_is_open]
                if not sls:
                    missing.append(f"trade={tr.id} {tr.pair}")
            except Exception:
                continue
        if missing:
            setattr(strategy, "_v2_monitor_pause", "止损委托缺失: " + "; ".join(missing))
            self._notify(
                alert, "v2_stop_missing", "Maker v2 止损委托缺失（已暂停开新仓）",
                "以下持仓缺少 open 的 reduce-only 止损委托，已暂停新开仓，请立即补挂:\n"
                + "\n".join(missing),
            )
        else:
            if getattr(strategy, "_v2_monitor_pause", ""):
                logger.info("[V2MON] 止损委托已恢复，解除开仓暂停")
            setattr(strategy, "_v2_monitor_pause", "")
            self._resolve(alert, "v2_stop_missing", "Maker v2 止损委托已恢复",
                          "所有持仓均存在 open 止损委托")

    def _check_funding(self, alert, strategy, now: datetime) -> None:
        """资金费偏差：预期（费率 CSV×名义）与实际 funding_fees 比较，>0.05%/日 连续 3 日告警。"""
        try:
            from freqtrade.persistence import Trade
            open_trades = Trade.get_trades_proxy(is_open=True)
        except Exception:
            return
        if not open_trades:
            self._resolve(alert, "v2_funding_dev", "Maker v2 资金费偏差恢复正常", "无持仓")
            return
        csvp = None
        try:
            csvp = Path(strategy._funding_csv)
        except Exception:
            csvp = None
        if csvp is None or not csvp.exists():
            return
        try:
            fdf = pd.read_csv(csvp)
            need = {"date", "funding_rate"}
            if not need.issubset(set(fdf.columns)):
                return
            fdf = fdf[list(need)].copy()
            fdf["date"] = pd.to_datetime(fdf["date"], errors="coerce")
            fdf = fdf.dropna(subset=["date"]).set_index("date").sort_index()
            fdf["funding_rate"] = pd.to_numeric(fdf["funding_rate"], errors="coerce")
        except Exception:
            return
        day = strategy._v2_day_of(now).isoformat()
        worst: float | None = None
        for tr in open_trades:
            try:
                opened = pd.Timestamp(tr.open_date_utc)
                if opened.tzinfo is None:
                    opened = opened.tz_localize("UTC")
                opened = opened.tz_convert("UTC").tz_localize(None)
                now_naive = pd.Timestamp(now).tz_convert("UTC").tz_localize(None)
                if now_naive <= opened:
                    continue
                seg = fdf.loc[(fdf.index >= opened) & (fdf.index <= now_naive)]
                if seg.empty:
                    continue
                fsum = float(seg["funding_rate"].sum())
                notional = float(tr.amount or 0.0) * float(tr.open_rate or 0.0)
                if notional <= 0:
                    continue
                # freqtrade: 正 funding_fees 表示交易者获得资金费
                expected = (notional * fsum) if tr.is_short else (-notional * fsum)
                actual = float(getattr(tr, "funding_fees", 0.0) or 0.0)
                hold_days = max((now_naive - opened).total_seconds() / 86400.0, 1e-6)
                dev_daily = abs(actual - expected) / notional / hold_days
                worst = dev_daily if worst is None else max(worst, dev_daily)
            except Exception:
                continue
        if worst is None:
            return
        fdays = self.state.setdefault("funding_days", {})
        if worst > FUNDING_DEV_DAILY:
            fdays[day] = round(worst, 6)
        else:
            fdays[day] = 0.0
            self._resolve(alert, "v2_funding_dev", "Maker v2 资金费偏差恢复正常",
                          f"当日偏差 {worst:.4%} <= {FUNDING_DEV_DAILY:.2%}")
        keys = sorted(fdays)[-FUNDING_DEV_DAYS:]
        if len(keys) >= FUNDING_DEV_DAYS and all(float(fdays[k]) > FUNDING_DEV_DAILY for k in keys):
            self._notify(
                alert, "v2_funding_dev", "Maker v2 资金费偏差持续超阈值",
                f"连续 {len(keys)} 日资金费偏差 > {FUNDING_DEV_DAILY:.2%}/日（最近 {keys[-1]}: {fdays[keys[-1]]:.4%}）；"
                "请核对费率来源与持仓方向。",
            )
        self._dirty = True

    def check_stop_consistency(self, alert, trade, target_stop: float) -> None:
        """止损规则一致性：本地重放目标止损与 trade.stop_loss 偏差超过 0.2% 告警。"""
        try:
            cur = float(getattr(trade, "stop_loss", 0.0) or 0.0)
            tgt = float(target_stop or 0.0)
            if cur <= 0 or tgt <= 0:
                return
            dev = abs(cur - tgt) / tgt
            if dev > STOP_MISMATCH_TOL:
                self._notify(
                    alert, "v2_stop_mismatch", "Maker v2 止损规则一致性偏差",
                    f"trade={trade.id} {trade.pair} 当前止损 {cur:.6f} 与重放目标 {tgt:.6f} "
                    f"偏差 {dev:.2%} > {STOP_MISMATCH_TOL:.1%}；请核对 custom_stoploss 与交易所挂单同步。",
                )
            else:
                self._resolve(alert, "v2_stop_mismatch", "Maker v2 止损规则一致",
                              f"trade={trade.id} 止损偏差 {dev:.3%}")
        except Exception:
            logger.debug("[V2MON] 止损一致性检查失败", exc_info=True)

    def flush(self) -> None:
        if self._dirty:
            _save(self.path, self.state)
            self._dirty = False
