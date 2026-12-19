"""BtcDynamicSell 关键实盘逻辑回归测试（不依赖网络与数据库）。"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from user_data.btc_dynamic_sell.entry_gate import evaluate_entry_gate
from user_data.btc_dynamic_sell.exits import exit_decision, find_first_exit
from user_data.btc_dynamic_sell.live_data import check_aux_freshness
from user_data.btc_dynamic_sell.models import ModelStore

PARAMS = {
    "ma_buffer": 0.0001,
    "initial_stop_pct": 0.04,
    "ratchet_step": 0.02,
    "trail_pct": 0.01,
}


def _make_data(n: int = 80, seed: int = 7) -> dict:
    rng = np.random.default_rng(seed)
    close = 100 + np.cumsum(rng.normal(0, 2, n))
    open_ = close + rng.normal(0, 1, n)
    high = np.maximum(open_, close) + rng.random(n) * 3
    low = np.minimum(open_, close) - rng.random(n) * 3
    ma = pd.Series(close).rolling(6).mean().to_numpy()
    return {"open": open_, "high": high, "low": low, "close": close, "ma": ma}


def test_find_first_exit_matches_single_bar_replay():
    for seed in range(30):
        data = _make_data(seed=seed)
        short = bool(seed % 2)
        e, k = 6, 45
        ep = float(data["open"][e])
        expected = None
        for j in range(e, k + 1):
            r = exit_decision(data, e, j, short, PARAMS, False, None, ep)
            if r is not None:
                expected = (r[0], r[1], j)
                break
        got = find_first_exit(data, e, k, short, PARAMS, entry_price=ep)
        if expected is None:
            assert got is None
        else:
            assert got is not None
            assert got[2] == expected[2]
            assert got[0] == expected[0]
            assert got[1] == pytest.approx(expected[1])


def test_find_first_exit_replays_history_after_recovery():
    # 第 8 根插针触及止损后价格回升，当前（第 10 根）已高于止损；必须按历史 bar 补放
    n = 12
    o = np.full(n, 100.0)
    h = np.full(n, 101.0)
    l = np.full(n, 99.0)
    c = np.full(n, 100.0)
    h[8] = 120.0  # 空头止损触发
    c[8] = 100.0
    h[9:] = 101.0
    ma = np.full(n, 100.0)
    data = {"open": o, "high": h, "low": l, "close": c, "ma": ma}
    res = find_first_exit(data, 6, 10, True, PARAMS, entry_price=100.0, cur_rate=100.0)
    assert res is not None
    assert res[0] == "stop"
    assert res[2] == 8
    assert res[1] == pytest.approx(104.0)


def test_find_first_exit_fallback_no_ma():
    n = 5
    data = {
        "open": np.full(n, 100.0),
        "high": np.full(n, 101.0),
        "low": np.array([99.0, 95.0, 98.0, 99.0, 99.0]),
        "close": np.full(n, 100.0),
        "ma": np.full(n, np.nan),
    }
    res = find_first_exit(data, 0, 4, False, PARAMS, entry_price=100.0, fallback_no_ma=True)
    assert res is not None
    assert res[0] == "stop"
    assert res[1] == pytest.approx(96.0)
    assert res[2] == 1


def test_entry_gate_reentry_cooldown_and_limit():
    now = datetime(2026, 12, 19, 1, 0, tzinfo=timezone.utc)
    state = {"exit_dates": ["2026-12-19"], "last_exit_ts": now.timestamp() - 600}
    ok, action, _ = evaluate_entry_gate(now, 100, "long", 100, state)
    assert (ok, action) == (False, "exit_today_cooldown")

    state["last_exit_ts"] = now.timestamp() - 3600
    ok, action, _ = evaluate_entry_gate(now, 100, "long", 100, state)
    assert (ok, action) == (True, "allow_exit_today")

    state["reentry_date"] = "2026-12-19"
    state["reentry_count"] = 1
    ok, action, _ = evaluate_entry_gate(now, 100, "long", 100, state)
    assert (ok, action) == (False, "exit_today_limit")


def test_entry_gate_fail_closed_when_open_missing():
    now = datetime(2026, 12, 19, 1, 0, tzinfo=timezone.utc)
    ok, action, _ = evaluate_entry_gate(
        now, 100, "long", None, {"exit_dates": []}, require_open=True
    )
    assert (ok, action) == (False, "no_open")
    # 默认 require_open=False 保持纯函数兼容
    ok2, action2, _ = evaluate_entry_gate(now, 100, "long", None, {"exit_dates": []})
    assert (ok2, action2) == (True, "allow")


def test_live_model_sha256_and_feature_list():
    root = Path(__file__).resolve().parents[1] / "user_data/models/btc_dynamic_sell_btc"
    store = ModelStore(root)
    fe = store.live_entry
    for side in ("long", "short"):
        m = store.get_side_model(fe["sides"][side]["dir"], side)
        assert len(m.features) > 0
        assert math.isfinite(m.threshold)


def test_aux_freshness_detects_stale(tmp_path):
    funding = tmp_path / "funding.csv"
    fg = tmp_path / "fg.csv"
    funding.write_text(
        "date,symbol,funding_rate,mark_price\n2026-12-01 00:00:00,BTCUSDT,0.0001,100\n",
        encoding="utf-8",
    )
    fg.write_text("date,value,classification\n2026-12-01,50,Fear\n", encoding="utf-8")
    ok, msgs = check_aux_freshness(
        funding, fg, datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
    )
    assert not ok
    assert len(msgs) >= 2


def test_ohlcv_sig_changes_when_candle_revised():
    from user_data.strategies.BtcDynamicSell import BtcDynamicSell

    df = pd.DataFrame({
        "date": pd.date_range("2026-01-01", periods=5, freq="1D", tz="UTC"),
        "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 10.0,
    })
    sig1 = BtcDynamicSell._ohlcv_sig(df)
    df2 = df.copy()
    df2.loc[df2.index[-1], "close"] = 100.5
    sig2 = BtcDynamicSell._ohlcv_sig(df2)
    assert sig1 != sig2
    assert sig1 == BtcDynamicSell._ohlcv_sig(df)


def test_live_state_path_separated_by_dry_run():
    from user_data.strategies.BtcDynamicSell import BtcDynamicSell

    base = {
        "btc_funding_csv": "user_data/data_btc_live/funding_rate_BTCUSDT.csv",
        "btc_fear_greed_csv": "user_data/data_btc_live/fear_greed_index.csv",
        "btc_model_mode": "live",
        "dry_run": True,
    }
    s_dry = BtcDynamicSell(dict(base))
    s_live = BtcDynamicSell({**base, "dry_run": False})
    assert s_dry._state_path.name == "live_state_dryrun.json"
    assert s_live._state_path.name == "live_state.json"
    assert s_dry._state_path != s_live._state_path


def _live_strategy(monkeypatch):
    from user_data.strategies.BtcDynamicSell import BtcDynamicSell

    s = BtcDynamicSell({
        "btc_funding_csv": "user_data/data_btc_live/funding_rate_BTCUSDT.csv",
        "btc_fear_greed_csv": "user_data/data_btc_live/fear_greed_index.csv",
        "btc_model_mode": "live",
        "dry_run": True,
    })
    monkeypatch.setattr(s, "_today_open", lambda pair, day: None)
    return s


def _install_data(s, dates, high, low=None):
    n = len(dates)
    low = low if low is not None else np.full(n, 99.0)
    s._bt_data["BTC/USDT:USDT"] = {
        "open": np.full(n, 100.0),
        "high": np.asarray(high, dtype=float),
        "low": np.asarray(low, dtype=float),
        "close": np.full(n, 100.0),
        "ma": np.full(n, 100.0),
        "date_to_idx": {pd.Timestamp(d): i for i, d in enumerate(dates)},
        "dates": [pd.Timestamp(d) for d in dates],
    }


def test_exit_plan_replays_historical_bar(monkeypatch):
    s = _live_strategy(monkeypatch)
    dates = pd.date_range("2026-01-01", periods=5, freq="1D")
    high = [101, 101, 120, 101, 101]
    _install_data(s, dates, high)
    trade = SimpleNamespace(
        id=1, open_date_utc=datetime(2026, 1, 2, tzinfo=timezone.utc),
        open_rate=100.0, is_short=True,
    )
    cur = datetime(2026, 1, 6, 1, 0, tzinfo=timezone.utc)
    plan = s._exit_plan("BTC/USDT:USDT", trade, cur, 100.0)
    assert plan is not None
    assert plan[0] == "stop"
    assert plan[1] == pytest.approx(104.0)


def test_exit_plan_fallback_when_entry_outside_window(monkeypatch):
    s = _live_strategy(monkeypatch)
    dates = pd.date_range("2026-01-01", periods=5, freq="1D")
    high = [101, 101, 120, 101, 101]
    _install_data(s, dates, high)
    trade = SimpleNamespace(
        id=2, open_date_utc=datetime(2025, 12, 20, tzinfo=timezone.utc),
        open_rate=100.0, is_short=True,
    )
    cur = datetime(2026, 1, 6, 1, 0, tzinfo=timezone.utc)
    plan = s._exit_plan("BTC/USDT:USDT", trade, cur, 100.0)
    assert plan is not None
    assert plan[0] == "stop"
    assert plan[1] == pytest.approx(104.0)


def test_gate_state_reentry_cooldown_and_limit(tmp_path, monkeypatch):
    from freqtrade.enums import RunMode

    s = _live_strategy(monkeypatch)
    s._state_path = tmp_path / "live_state_test.json"
    s.dp = SimpleNamespace(runmode=RunMode.DRY_RUN)
    monkeypatch.setattr(s, "_today_open", lambda pair, day: 100.0)
    now = datetime(2026, 12, 19, 1, 0, tzinfo=timezone.utc)
    pair = "BTC/USDT:USDT"
    assert s._check_entry_gate(pair, 1.0, 100.0, now, "long") is True

    s._record_exit_date(now)
    # 刚平仓，仍在 30 分钟冷却内
    assert s._check_entry_gate(pair, 1.0, 100.0, now, "long") is False
    # 冷却结束放行；成交后再入场次数记为 1
    later = datetime(2026, 12, 19, 2, 0, tzinfo=timezone.utc)
    assert s._check_entry_gate(pair, 1.0, 100.0, later, "long") is True
    s._record_entry_filled(later)
    # 已达当日最多 1 次再入场
    assert s._check_entry_gate(pair, 1.0, 100.0, later, "long") is False


class _FakeAlert:
    def __init__(self):
        self.notified = []
        self.resolved = []

    def notify(self, key, title, body, **kwargs):
        self.notified.append((key, title, body))
        return True

    def resolve(self, key, title, body):
        self.resolved.append((key, title, body))


def test_model_expired_alerts_only_without_blocking(tmp_path, monkeypatch):
    from freqtrade.enums import RunMode

    s = _live_strategy(monkeypatch)
    s._store.registry["live"]["test_end"] = "2026-01-31 00:00:00"
    alert = _FakeAlert()
    s._alert = alert
    s._state_path = tmp_path / "live_state_test.json"
    s.dp = SimpleNamespace(runmode=RunMode.DRY_RUN)
    monkeypatch.setattr(s, "_today_open", lambda pair, day: 100.0)
    now = datetime(2026, 12, 19, 1, 0, tzinfo=timezone.utc)

    # 过期：返回 True（不拦截）、发送 model_expired 告警、仍允许入场
    assert s._validate_live_model(now) is True
    assert s._model_valid is True
    assert s._model_expired is True
    assert [k for k, _, _ in alert.notified] == ["model_expired"]
    assert s.confirm_trade_entry(
        "BTC/USDT:USDT", "market", 1.0, 100.0, "GTC", now, None, "long"
    ) is True
    # 同一天重复校验不再重复告警
    assert s._validate_live_model(now) is True
    assert len(alert.notified) == 1


def test_model_integrity_failure_blocks_new_entries(tmp_path, monkeypatch):
    from freqtrade.enums import RunMode

    s = _live_strategy(monkeypatch)
    s._store.registry["live"]["sides"]["long"]["dir"] = "schemes/annual/2026/missing_long"
    alert = _FakeAlert()
    s._alert = alert
    s._state_path = tmp_path / "live_state_test.json"
    s.dp = SimpleNamespace(runmode=RunMode.DRY_RUN)
    now = datetime(2026, 12, 19, 11, 0, tzinfo=timezone.utc)

    assert s._validate_live_model(now) is False
    assert s._model_valid is False
    assert s._model_expired is False
    assert any(k == "model_invalid" for k, _, _ in alert.notified)
    assert s.confirm_trade_entry(
        "BTC/USDT:USDT", "market", 1.0, 100.0, "GTC", now, None, "long"
    ) is False


def test_data_stale_blocks_new_entries(monkeypatch):
    from freqtrade.enums import RunMode

    s = _live_strategy(monkeypatch)
    s.dp = SimpleNamespace(runmode=RunMode.DRY_RUN)
    s._data_ok = False
    s._data_msg = "degraded"
    now = datetime(2026, 12, 19, 11, 0, tzinfo=timezone.utc)
    assert s.confirm_trade_entry(
        "BTC/USDT:USDT", "market", 1.0, 100.0, "GTC", now, None, "long"
    ) is False

