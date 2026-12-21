"""HTX 永续历史数据下载（供 freqtrade 回测与策略辅助数据使用）。

产出（per coin）：
1) freqtrade 期货数据（原始 UTC 时间戳，1d 日线保留 HTX 原生 16:00 UTC 开盘）：
   <data_dir>/futures/<PAIR>-1d-futures.feather
   <data_dir>/futures/<PAIR>-1h-mark.feather        # 由 1h 永续 K 线代理（HTX 标记价历史接口仅返回最近 2000 根）
   <data_dir>/futures/<PAIR>-1h-funding_rate.feather # date, funding_rate
2) 策略辅助数据（北京时间自然日口径，配合 UTC+8 会话日）：
   <out_root>/<coin>/funding_rate_<SYMBOL>.csv     # date 为北京时间
   <out_root>/<coin>/fear_greed_index.csv

说明：
- HTX 历史接口 `linear-swap-ex/market/history/kline` 支持 from/to 分页（1day / 60min）；
- 资金费历史 v5 接口按 end_time 倒序最多返回 100 条，从当前向前翻页；
- 1d K 线以 UTC 16:00 为开盘（北京时间 00:00），与策略 UTC+8 会话日一一对应；
- 回测资金费用用到 mark 价格，HTX mark 历史 K 线接口只提供最近 2000 根，
  因此用 1h 永续收盘价序列作为 mark 价格代理（误差对资金费影响可忽略），实盘 dry-run/实盘
  直接读取 HTX 实时 mark 接口。
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from user_data.htx_dynamic_sell.live_data import (  # noqa: E402
    BJ_TZ,
    FNG_URL,
    FG_COLS,
    FUNDING_COLS,
    contract_code_from_symbol,
    fetch_fear_greed,
)

COINS: dict[str, dict] = {
    "btc": {
        "coin": "btc",
        "symbol": "BTCUSDT",
        "contract": "BTC-USDT",
        "pair": "BTC/USDT:USDT",
        "start": "2020-10-19",
    },
    "eth": {
        "coin": "eth",
        "symbol": "ETHUSDT",
        "contract": "ETH-USDT",
        "pair": "ETH/USDT:USDT",
        "start": "2020-10-19",
    },
    "sol": {
        "coin": "sol",
        "symbol": "SOLUSDT",
        "contract": "SOL-USDT",
        "pair": "SOL/USDT:USDT",
        "start": "2021-01-10",
    },
}


def _make_ex(proxy: str | None):
    import ccxt

    ex = ccxt.htx({
        "enableRateLimit": True,
        "timeout": 25000,
        "options": {"defaultType": "swap", "defaultMarginMode": "cross"},
    })
    if proxy:
        ex.httpsProxy = proxy
        ex.wsProxy = proxy
    return ex


def _fmt(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M")


def fetch_klines(ex, contract: str, period: str, start_ts: int, end_ts: int,
                 step: int, now_ts: int) -> pd.DataFrame:
    """from/to 窗口分页拉取 K 线；period: '1day' / '60min'；step: 单窗口跨度（秒）。"""
    period_sec = 86400 if period == "1day" else 3600
    rows: dict[int, list[float]] = {}
    cursor = int(start_ts)
    windows = 0
    while cursor < end_ts:
        w_to = min(cursor + step - 1, end_ts)
        for attempt in range(4):
            try:
                resp = ex.contractPublicGetLinearSwapExMarketHistoryKline({
                    "contract_code": contract,
                    "period": period,
                    "from": int(cursor),
                    "to": int(w_to),
                })
                data = resp.get("data") or []
                break
            except Exception as exc:  # 限频/网络重试
                if attempt == 3:
                    raise
                time.sleep(1.0 + attempt)
        else:  # pragma: no cover
            data = []
        windows += 1
        for item in data:
            ts = int(item["id"]) * 1000
            # K 线 id 为开盘时间（秒）；仅保留已收盘 K 线
            if ts + period_sec * 1000 > now_ts * 1000:
                continue
            rows[ts] = [
                float(item["open"]), float(item["high"]), float(item["low"]),
                float(item["close"]), float(item["amount"]),
            ]
        cursor = w_to + period_sec
        time.sleep(0.12)
    if not rows:
        return pd.DataFrame(columns=["date", "open", "high", "low", "close", "volume"])
    ts_sorted = sorted(rows)
    df = pd.DataFrame(
        [rows[t] for t in ts_sorted],
        columns=["open", "high", "low", "close", "volume"],
    )
    df.insert(0, "date", pd.to_datetime(ts_sorted, unit="ms", utc=True))
    return df


def fetch_funding_history(ex, contract: str, start_ms: int, end_ms: int) -> list[tuple[int, float]]:
    """资金费历史（UTC 毫秒，费率）；按 end_time 向前翻页。"""
    rows: dict[int, float] = {}
    cursor_end = int(end_ms)
    pages = 0
    while True:
        resp = ex.contractPublicGetV5MarketFundingRateHistory({
            "contract_code": contract,
            "start_time": int(start_ms),
            "end_time": int(cursor_end),
            "limit": 100,
        })
        data = resp.get("data") or []
        pages += 1
        if not data:
            break
        for item in data:
            ts = int(item["funding_time"])
            if ts >= start_ms:
                rows[ts] = float(item["funding_rate"])
        oldest = min(int(x["funding_time"]) for x in data)
        if oldest <= start_ms:
            break
        nxt = oldest - 1
        if nxt >= cursor_end or pages > 500:
            break
        cursor_end = nxt
        time.sleep(0.12)
    return sorted(rows.items())


def _to_feather_utc(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out["date"] = pd.to_datetime(out["date"], utc=True)
    return out


def _atomic_write_csv(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    df.to_csv(tmp, index=False, encoding="utf-8-sig")
    os.replace(tmp, path)


def _atomic_to_feather(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    df.to_feather(tmp)
    os.replace(tmp, path)


def pair_to_filename(pair: str) -> str:
    return pair.replace("/", "_").replace(":", "_")


def download_coin(coin: str, *, proxy: str | None,
                  data_dir: Path, out_root: Path,
                  skip_1h: bool = False, skip_aux: bool = False,
                  fear_greed_df: pd.DataFrame | None = None) -> dict:
    meta = COINS[coin]
    contract = meta["contract"]
    symbol = meta["symbol"]
    pair = meta["pair"]
    ex = _make_ex(proxy)
    now_ts = int(time.time())
    now_ms = now_ts * 1000
    start_ts = int(datetime.strptime(meta["start"], "%Y-%m-%d")
                   .replace(tzinfo=timezone.utc).timestamp())
    start_ms = start_ts * 1000
    fut_dir = data_dir / "futures"
    pair_fn = pair_to_filename(pair)
    summary: dict = {"coin": coin, "pair": pair}

    print(f"[{coin}] 下载 1d K 线 from {meta['start']} ...", flush=True)
    k1d = fetch_klines(ex, contract, "1day", start_ts, now_ts, 500 * 86400, now_ts)
    k1d = _to_feather_utc(k1d)
    _atomic_to_feather(k1d, fut_dir / f"{pair_fn}-1d-futures.feather")
    summary["k1d"] = (len(k1d), str(k1d["date"].min()), str(k1d["date"].max()))

    if not skip_1h:
        print(f"[{coin}] 下载 1h K 线 ...", flush=True)
        k1h = fetch_klines(ex, contract, "60min", start_ts, now_ts, 1000 * 3600, now_ts)
        k1h = _to_feather_utc(k1h)
        # mark 价格代理（1h 永续 K 线）
        mark = k1h[["date", "open", "high", "low", "close", "volume"]].copy()
        _atomic_to_feather(mark, fut_dir / f"{pair_fn}-1h-mark.feather")
        summary["mark1h"] = (len(mark), str(mark["date"].min()), str(mark["date"].max()))

    print(f"[{coin}] 下载资金费历史 ...", flush=True)
    funding = fetch_funding_history(ex, contract, start_ms, now_ms)
    if funding:
        fts = [x[0] for x in funding]
        frates = [x[1] for x in funding]
        fund_feather = pd.DataFrame({
            "date": pd.to_datetime(fts, unit="ms", utc=True),
            "funding_rate": frates,
        })
        _atomic_to_feather(fund_feather, fut_dir / f"{pair_fn}-1h-funding_rate.feather")
        summary["funding"] = (len(fund_feather), str(fund_feather["date"].min()),
                              str(fund_feather["date"].max()))
        if not skip_aux:
            coin_dir = out_root / coin
            bj_dates = (
                pd.to_datetime(fts, unit="ms", utc=True)
                .tz_convert(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
            )
            fdf = pd.DataFrame({
                "date": bj_dates,
                "symbol": symbol,
                "funding_rate": frates,
                "mark_price": pd.NA,
            })[FUNDING_COLS]
            _atomic_write_csv(fdf, coin_dir / f"funding_rate_{symbol}.csv")
            summary["funding_csv"] = (len(fdf), fdf["date"].iloc[0], fdf["date"].iloc[-1])
    else:
        summary["funding"] = (0, None, None)

    if not skip_aux:
        coin_dir = out_root / coin
        if fear_greed_df is None:
            fear_greed_df = fetch_fear_greed(proxy)
        _atomic_write_csv(fear_greed_df[FG_COLS], coin_dir / "fear_greed_index.csv")
        summary["fear_greed"] = (len(fear_greed_df), fear_greed_df["date"].iloc[0],
                                 fear_greed_df["date"].iloc[-1])
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="下载 HTX 永续历史数据（回测 + 辅助 CSV）")
    ap.add_argument("--coins", default="btc,eth,sol")
    ap.add_argument("--proxy", default="http://127.0.0.1:7890",
                    help="代理地址；直连传 none")
    ap.add_argument("--data-dir", default="user_data/data_htx")
    ap.add_argument("--out-root", default="user_data/data_htx_live")
    ap.add_argument("--skip-1h", action="store_true", help="跳过 1h K 线/mark 代理")
    ap.add_argument("--skip-aux", action="store_true", help="跳过辅助 CSV（资金费/恐贪）")
    args = ap.parse_args(argv)

    proxy = None if str(args.proxy).lower() in ("", "none", "off", "direct") else args.proxy
    data_dir = Path(args.data_dir)
    if not data_dir.is_absolute():
        data_dir = ROOT / data_dir
    out_root = Path(args.out_root)
    if not out_root.is_absolute():
        out_root = ROOT / out_root

    coins = [c.strip().lower() for c in str(args.coins).split(",") if c.strip()]
    for c in coins:
        if c not in COINS:
            print(f"[错误] 未知币种: {c}（可选: {','.join(COINS)}）", file=sys.stderr)
            return 2
    fg = None
    if not args.skip_aux:
        print("[aux] 下载恐慌贪婪指数 ...", flush=True)
        fg = fetch_fear_greed(proxy)

    summaries = []
    for c in coins:
        t0 = time.time()
        s = download_coin(c, proxy=proxy, data_dir=data_dir, out_root=out_root,
                          skip_1h=args.skip_1h, skip_aux=args.skip_aux, fear_greed_df=fg)
        s["elapsed_s"] = round(time.time() - t0, 1)
        summaries.append(s)
        print(f"[{c}] 完成: {s}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
