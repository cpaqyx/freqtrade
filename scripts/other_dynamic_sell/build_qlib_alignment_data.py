"""构造 qlib 同源合成永续回测数据（ETH / BNB / SOL，用于逐笔对齐验证）。

输入（来自 qlib 仓库，复制到 user_data/data_qlib_other/<coin>/）：
    ohlcv_<coin>_1d.csv               qlib 现货日线（作为永续 1d K 线）
    funding_rate_<SYMBOL>.csv         qlib 8h 资金费结算记录
    fear_greed_index.csv              恐慌贪婪指数
输出：
    user_data/data_qlib_other/<coin>/
        ohlcv_<coin>_1d.csv
        funding_rate_<SYMBOL>.csv
        fear_greed_index.csv
        binance/futures/<PAIR>-1d-futures.feather
        binance/futures/<PAIR>-1h-mark.feather
        binance/futures/<PAIR>-1h-funding_rate.feather

用法：
    python scripts/other_dynamic_sell/build_qlib_alignment_data.py --qlib-root E:/git/qlib --coins eth,bnb,sol
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from freqtrade.data.history.datahandlers.featherdatahandler import FeatherDataHandler  # noqa: E402
from freqtrade.enums import CandleType  # noqa: E402

SYMBOLS = {"eth": "ETHUSDT", "bnb": "BNBUSDT", "sol": "SOLUSDT"}


def build_coin(qlib_root: Path, coin: str, out_root: Path, end_date: str) -> None:
    symbol = SYMBOLS[coin]
    pair = f"{coin.upper()}/USDT:USDT"
    src_ohlcv = qlib_root / ".qlib" / "other" / coin / f"ohlcv_{coin}_1d.csv"
    src_funding = qlib_root / ".qlib" / "crypto_data" / "sym_8h" / f"funding_rate_{symbol}.csv"
    src_fg = qlib_root / ".qlib" / "crypto_data" / "nosym_daily" / "fear_greed_index.csv"
    for p in (src_ohlcv, src_funding, src_fg):
        if not p.exists():
            raise FileNotFoundError(f"qlib 源文件不存在: {p}")

    dst = out_root / coin
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_ohlcv, dst / f"ohlcv_{coin}_1d.csv")
    shutil.copy2(src_funding, dst / f"funding_rate_{symbol}.csv")
    shutil.copy2(src_fg, dst / "fear_greed_index.csv")

    end = pd.Timestamp(end_date)
    ohlcv = pd.read_csv(src_ohlcv)
    ohlcv["date"] = pd.to_datetime(ohlcv["date"], utc=True).astype("datetime64[ms, UTC]")
    ohlcv = ohlcv[ohlcv["date"] <= end.tz_localize("UTC")].sort_values("date").reset_index(drop=True)
    ohlcv = ohlcv[["date", "open", "high", "low", "close", "volume"]]

    fund = pd.read_csv(src_funding, encoding="utf-8-sig")
    fund["date"] = pd.to_datetime(fund["date"], utc=True).astype("datetime64[ms, UTC]")
    fund = fund[fund["date"] <= (end + pd.Timedelta(hours=23)).tz_localize("UTC")].sort_values("date")
    fund = fund[["date", "funding_rate"]].drop_duplicates("date", keep="last").reset_index(drop=True)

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

    exchange_dir = dst / "binance"
    (exchange_dir / "futures").mkdir(parents=True, exist_ok=True)
    handler = FeatherDataHandler(exchange_dir)
    handler.ohlcv_store(pair, "1d", ohlcv, CandleType.FUTURES)
    handler.ohlcv_store(pair, "1h", mark, CandleType.MARK)
    handler.ohlcv_store(pair, "1h", fund, CandleType.FUNDING_RATE)

    print(
        f"[align-data:{coin}] {pair} futures 1d {len(ohlcv)} 行 "
        f"{ohlcv.date.iloc[0]} ~ {ohlcv.date.iloc[-1]} | mark {len(mark)} 行 | funding {len(fund)} 行"
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--qlib-root", default="E:/git/qlib")
    ap.add_argument("--out-root", default=str(ROOT / "user_data/data_qlib_other"))
    ap.add_argument("--coins", default="eth,bnb,sol")
    ap.add_argument("--end-date", default="2026-12-09")
    args = ap.parse_args()

    qlib_root = Path(args.qlib_root).resolve()
    out_root = Path(args.out_root).resolve()
    for coin in [c.strip().lower() for c in args.coins.split(",") if c.strip()]:
        if coin not in SYMBOLS:
            raise SystemExit(f"未知币种: {coin}")
        build_coin(qlib_root, coin, out_root, args.end_date)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
