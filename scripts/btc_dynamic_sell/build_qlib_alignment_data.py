"""构造与 qlib 完全同源的合成永续回测数据（仅用于对齐回测，不污染真实数据目录）。

输入（来自 qlib 导出复制到 user_data/data_qlib/）：
    ohlcv_btc_1d.csv              qlib 现货日线（作为永续 1d K 线）
    funding_rate_BTCUSDT.csv      qlib 8h 资金费结算记录
输出（datadir=user_data/data_qlib_alignment，exchange=binance）：
    binance/futures/BTC_USDT_USDT-1d-futures.feather
    binance/futures/BTC_USDT_USDT-1h-mark.feather          （标记价：取当日开盘价，覆盖每个资金费结算时点）
    binance/futures/BTC_USDT_USDT-1h-funding_rate.feather  （qlib 原始 8h 资金费）

说明：
- 默认截断到 2026-12-09（与 qlib strategy_meta end_date 一致），保证与 qlib 参考交易同区间。
- 对齐回测的 1d OHLC、资金费与 qlib 完全同源；freqtrade 的资金费按“标记价×数量×费率”计算，
  与 qlib 的“建仓价×费率”存在少量价差，对比报告会单独量化该差异。
用法：
    .venv/Scripts/python.exe scripts/btc_dynamic_sell/build_qlib_alignment_data.py
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from freqtrade.data.history.datahandlers.featherdatahandler import FeatherDataHandler
from freqtrade.enums import CandleType


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src-dir", default=str(ROOT / "user_data/data_qlib"))
    ap.add_argument("--datadir", default=str(ROOT / "user_data/data_qlib_alignment"))
    ap.add_argument("--end-date", default="2026-12-09", help="数据截断日期（含当天）")
    args = ap.parse_args()

    src = Path(args.src_dir)
    datadir = Path(args.datadir)
    end = pd.Timestamp(args.end_date)

    ohlcv = pd.read_csv(src / "ohlcv_btc_1d.csv")
    ohlcv["date"] = pd.to_datetime(ohlcv["date"], utc=True).astype("datetime64[ms, UTC]")
    ohlcv = ohlcv[ohlcv["date"] <= end.tz_localize("UTC")].sort_values("date").reset_index(drop=True)
    ohlcv = ohlcv[["date", "open", "high", "low", "close", "volume"]]

    fund = pd.read_csv(src / "funding_rate_BTCUSDT.csv")
    fund["date"] = pd.to_datetime(fund["date"], utc=True).astype("datetime64[ms, UTC]")
    fund = fund[fund["date"] <= (end + pd.Timedelta(hours=23)).tz_localize("UTC")].sort_values("date")
    fund = fund[["date", "funding_rate"]].drop_duplicates("date", keep="last").reset_index(drop=True)

    # mark 1h：每个小时 open=high=low=close=当日日线开盘价；覆盖 qlib 日线首日到截断日
    start_mark = ohlcv["date"].iloc[0] - pd.Timedelta(days=1)
    end_mark = ohlcv["date"].iloc[-1] + pd.Timedelta(hours=23)
    hours = pd.date_range(start_mark, end_mark, freq="1h", tz="UTC").astype("datetime64[ms, UTC]")
    day_open = ohlcv.set_index(ohlcv["date"].dt.floor("D"))["open"]
    mark = pd.DataFrame({"date": hours})
    mark["_day"] = mark["date"].dt.floor("D")
    mark["px"] = mark["_day"].map(day_open).ffill().bfill()
    for col in ("open", "high", "low", "close"):
        mark[col] = mark["px"]
    mark["volume"] = 0.0
    mark = mark[["date", "open", "high", "low", "close", "volume"]]

    exchange_dir = datadir / "binance"
    exchange_dir.mkdir(parents=True, exist_ok=True)
    handler = FeatherDataHandler(exchange_dir)
    handler.ohlcv_store("BTC/USDT:USDT", "1d", ohlcv, CandleType.FUTURES)
    handler.ohlcv_store("BTC/USDT:USDT", "1h", mark, CandleType.MARK)
    handler.ohlcv_store("BTC/USDT:USDT", "1h", fund, CandleType.FUNDING_RATE)

    print(f"[align-data] datadir={datadir}")
    print(f"[align-data] futures 1d: {len(ohlcv)} 行 {ohlcv.date.iloc[0]} ~ {ohlcv.date.iloc[-1]}")
    print(f"[align-data] mark 1h: {len(mark)} 行 {mark.date.iloc[0]} ~ {mark.date.iloc[-1]}")
    print(f"[align-data] funding 1h: {len(fund)} 行 {fund.date.iloc[0]} ~ {fund.date.iloc[-1]}")
    # 资金费时间分布检查
    print("[align-data] funding hours:", sorted(fund["date"].dt.hour.unique().tolist()))


if __name__ == "__main__":
    main()
