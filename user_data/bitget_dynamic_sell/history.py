"""Bitget 永续历史数据下载（供 freqtrade 回测与策略辅助数据使用）。

产出（per coin）：
1) freqtrade 期货数据（UTC 时间戳，1d 为 Bitget 默认 1Dutc：UTC 00:00 开盘 = 北京 08:00）：
   <data_dir>/futures/<PAIR>-1d-futures.feather
   <data_dir>/futures/<PAIR>-1h-mark.feather        # Bitget 真实标记价 K 线（history-mark-candles）
   <data_dir>/futures/<PAIR>-1h-funding_rate.feather # date, funding_rate
2) 策略辅助数据（UTC 自然日口径，配合 1Dutc 会话日）：
   <out_root>/<coin>/funding_rate_<SYMBOL>.csv     # date 为 UTC
   <out_root>/<coin>/fear_greed_index.csv

说明：
- Bitget 日线接口单次最多返回 90 根（ccxt 已按上限截断），按 since 向前分段拉取；
- 标记价历史接口 `mix/market/history-mark-candles` 单次最多 200 根，按 endTime 向前翻页；
- 资金费历史接口只保留近约 3 个月；更早区间用本地已有的资金费 feather 回填
  （默认 user_data/data_htx/futures/<PAIR>-1h-funding_rate.feather，可用 --funding-backfill-dir 指定；
  仅用于特征预热/回测费用估算，重叠区间以 Bitget 数据为准）；
- 实时更新走 live_data.py（仅 Bitget 接口）。
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from user_data.bitget_dynamic_sell.live_data import (  # noqa: E402
    BITGET_API_BASE,
    FG_COLS,
    FUNDING_COLS,
    _get,
    contract_code_from_symbol,
    fetch_fear_greed,
    fetch_funding,
)

COINS: dict[str, dict] = {
    "btc": {
        "coin": "btc",
        "symbol": "BTCUSDT",
        "pair": "BTC/USDT:USDT",
        "start": "2020-09-20",
    },
    "eth": {
        "coin": "eth",
        "symbol": "ETHUSDT",
        "pair": "ETH/USDT:USDT",
        "start": "2020-09-20",
    },
    "sol": {
        "coin": "sol",
        "symbol": "SOLUSDT",
        "pair": "SOL/USDT:USDT",
        "start": "2021-11-20",
    },
}

MARK_HISTORY_PATH = "/api/v2/mix/market/history-mark-candles"
MARK_PAGE_LIMIT = 200
KLINE_1D_LIMIT = 90


def _make_ex(proxy: str | None):
    import ccxt

    ex = ccxt.bitget({
        "enableRateLimit": True,
        "timeout": 25000,
        "options": {"defaultType": "swap"},
    })
    if proxy:
        ex.httpsProxy = proxy
        ex.wsProxy = proxy
    return ex


def _fmt(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M")


def fetch_klines_1d(proxy: str | None, symbol: str, start_ms: int, now_ms: int) -> pd.DataFrame:
    """按窗口（<=89 天）拉取 1d K 线（1Dutc），仅保留已收盘 K 线。

    Bitget `mix/market/history-candles`：startTime 含、endTime 不含，跨度需 <= 90 天，
    单次最多 200 根（1d 在 89 天窗口下最多 89 根），因此按 89 天窗口向前翻页无缺口。
    """
    sym = contract_code_from_symbol(symbol)
    rows: dict[int, list[float]] = {}
    cursor = int(start_ms) // 86400000 * 86400000
    day_ms = 86400 * 1000
    span_ms = 89 * day_ms
    for _ in range(400):
        if cursor >= now_ms:
            break
        end = min(cursor + span_ms, now_ms)
        params = {
            "symbol": sym,
            "productType": "USDT-FUTURES",
            "granularity": "1Dutc",
            "startTime": str(cursor),
            "endTime": str(end),
            "limit": "200",
        }
        raw = None
        last_err = None
        for attempt in range(4):
            try:
                resp = _get(BITGET_API_BASE + "/api/v2/mix/market/history-candles", proxy,
                            params=params, timeout=20)
                resp.raise_for_status()
                raw = resp.json()
                break
            except Exception as exc:
                last_err = exc
                time.sleep(1.0 + attempt)
        if raw is None:
            raise RuntimeError(
                f"Bitget history-candles 请求失败: {type(last_err).__name__}: {last_err}"
            )
        if str(raw.get("code")) != "00000":
            raise RuntimeError(
                f"Bitget history-candles 返回错误: {raw.get('code')} {raw.get('msg')}"
            )
        for item in raw.get("data") or []:
            try:
                ts = int(item[0])
                o, h, l, c, vol = (float(x) for x in item[1:6])
            except (IndexError, TypeError, ValueError):
                continue
            if ts + day_ms > now_ms + 60_000:
                continue
            if ts < start_ms or ts > now_ms:
                continue
            rows[ts] = [o, h, l, c, vol]
        cursor = end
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


def fetch_mark_1h(proxy: str | None, symbol: str, start_ms: int, now_ms: int) -> pd.DataFrame:
    """按 endTime 向前翻页拉取 1h 标记价 K 线（history-mark-candles，单页最多 200 根）。"""
    sym = contract_code_from_symbol(symbol)
    rows: dict[int, list[float]] = {}
    end = int(now_ms)
    hour_ms = 3600 * 1000
    for _ in range(2000):
        if end <= start_ms:
            break
        params = {
            "symbol": sym,
            "productType": "USDT-FUTURES",
            "granularity": "1H",
            "limit": str(MARK_PAGE_LIMIT),
            "endTime": str(end),
        }
        raw = None
        last_err = None
        for attempt in range(4):
            try:
                resp = _get(BITGET_API_BASE + MARK_HISTORY_PATH, proxy, params=params, timeout=20)
                resp.raise_for_status()
                raw = resp.json()
                break
            except Exception as exc:
                last_err = exc
                time.sleep(1.0 + attempt)
        if raw is None:
            raise RuntimeError(
                f"Bitget history-mark-candles 请求失败: {type(last_err).__name__}: {last_err}"
            )
        if str(raw.get("code")) != "00000":
            raise RuntimeError(
                f"Bitget history-mark-candles 返回错误: {raw.get('code')} {raw.get('msg')}"
            )
        data = raw.get("data") or []
        if not data:
            break
        page_ts: list[int] = []
        for item in data:
            try:
                ts = int(item[0])
                o, h, l, c = (float(item[i]) for i in (1, 2, 3, 4))
            except (IndexError, TypeError, ValueError):
                continue
            page_ts.append(ts)
            if ts + hour_ms > now_ms + 60_000:
                continue
            if ts < start_ms or ts > now_ms:
                continue
            rows[ts] = [o, h, l, c, 0.0]
        if not page_ts:
            break
        oldest = min(page_ts)
        if oldest <= start_ms or oldest >= end:
            break
        end = oldest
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


def pair_of(symbol: str) -> str:
    s = str(symbol).strip().upper()
    if s.endswith("USDT") and len(s) > 4:
        return f"{s[:-4]}/USDT:USDT"
    return s


def fetch_funding_history(
    proxy: str | None, symbol: str, start_ms: int, now_ms: int,
    backfill_dir: Path | None = None,
) -> pd.DataFrame:
    """合并资金费历史：Bitget 近约 3 个月 + 本地历史 feather 回填（重叠以 Bitget 为准）。"""
    recent = fetch_funding(proxy, start_ms, symbol, end_ms=now_ms)
    frames: list[pd.DataFrame] = []
    if backfill_dir is not None:
        bf = backfill_dir / f"{pair_to_filename(pair_of(symbol))}-1h-funding_rate.feather"
        if bf.exists():
            try:
                old = pd.read_feather(bf)
                if "date" in old.columns and "funding_rate" in old.columns:
                    old = old[["date", "funding_rate"]].copy()
                    old["date"] = pd.to_datetime(old["date"], utc=True)
                    old = old[old["date"] >= pd.Timestamp(start_ms, unit="ms", tz="UTC")]
                    frames.append(old)
            except Exception as exc:
                print(f"[warn] 读取回填资金费失败 {bf}: {exc}", flush=True)
        else:
            print(f"[warn] 未找到回填资金费文件: {bf}", flush=True)
    if len(recent):
        r = recent[["date", "funding_rate"]].copy()
        r["date"] = pd.to_datetime(r["date"], utc=True)
        frames.append(r)
    if not frames:
        return pd.DataFrame(columns=["date", "funding_rate"])
    merged = pd.concat(frames, ignore_index=True)
    merged["date"] = pd.to_datetime(merged["date"], utc=True)
    merged["funding_rate"] = pd.to_numeric(merged["funding_rate"], errors="coerce")
    merged = (
        merged.dropna(subset=["funding_rate"])
        .drop_duplicates("date", keep="last")
        .sort_values("date")
        .reset_index(drop=True)
    )
    return merged


def download_coin(coin: str, *, proxy: str | None,
                  data_dir: Path, out_root: Path,
                  skip_1h: bool = False, skip_aux: bool = False,
                  fear_greed_df: pd.DataFrame | None = None,
                  backfill_dir: Path | None = None) -> dict:
    meta = COINS[coin]
    symbol = meta["symbol"]
    pair = meta["pair"]
    ex = _make_ex(proxy)
    now_ms = int(time.time() * 1000)
    start_ms = int(
        datetime.strptime(meta["start"], "%Y-%m-%d")
        .replace(tzinfo=timezone.utc).timestamp() * 1000
    )
    fut_dir = data_dir / "futures"
    pair_fn = pair_to_filename(pair)
    summary: dict = {"coin": coin, "pair": pair}

    print(f"[{coin}] 下载 1d K 线 from {meta['start']} ...", flush=True)
    k1d = _to_feather_utc(fetch_klines_1d(proxy, symbol, start_ms, now_ms))
    _atomic_to_feather(k1d, fut_dir / f"{pair_fn}-1d-futures.feather")
    summary["k1d"] = (len(k1d), str(k1d["date"].min()), str(k1d["date"].max()))

    if not skip_1h:
        print(f"[{coin}] 下载 1h 标记价 K 线 ...", flush=True)
        mark = _to_feather_utc(fetch_mark_1h(proxy, symbol, start_ms, now_ms))
        _atomic_to_feather(mark, fut_dir / f"{pair_fn}-1h-mark.feather")
        summary["mark1h"] = (len(mark), str(mark["date"].min()), str(mark["date"].max()))

    print(f"[{coin}] 下载资金费历史 ...", flush=True)
    funding = fetch_funding_history(proxy, symbol, start_ms, now_ms, backfill_dir=backfill_dir)
    if len(funding):
        fund_feather = pd.DataFrame({
            "date": pd.to_datetime(funding["date"], utc=True),
            "funding_rate": funding["funding_rate"].astype(float),
        })
        _atomic_to_feather(fund_feather, fut_dir / f"{pair_fn}-1h-funding_rate.feather")
        summary["funding"] = (len(fund_feather), str(fund_feather["date"].min()),
                              str(fund_feather["date"].max()))
        if not skip_aux:
            coin_dir = out_root / coin
            fdf = pd.DataFrame({
                "date": fund_feather["date"].dt.strftime("%Y-%m-%d %H:%M:%S"),
                "symbol": symbol,
                "funding_rate": fund_feather["funding_rate"],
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
    ap = argparse.ArgumentParser(description="下载 Bitget 永续历史数据（回测 + 辅助 CSV）")
    ap.add_argument("--coins", default="btc,eth,sol")
    ap.add_argument("--proxy", default="http://127.0.0.1:7890",
                    help="代理地址；直连传 none")
    ap.add_argument("--data-dir", default="user_data/data_bitget")
    ap.add_argument("--out-root", default="user_data/data_bitget_live")
    ap.add_argument("--funding-backfill-dir", default="user_data/data_htx/futures",
                    help="更早资金费回填 feather 所在目录；传 none 表示不回填")
    ap.add_argument("--skip-1h", action="store_true", help="跳过 1h 标记价 K 线")
    ap.add_argument("--skip-aux", action="store_true", help="跳过辅助 CSV（资金费/恐贪）")
    args = ap.parse_args(argv)

    proxy = None if str(args.proxy).lower() in ("", "none", "off", "direct") else args.proxy
    data_dir = Path(args.data_dir)
    if not data_dir.is_absolute():
        data_dir = ROOT / data_dir
    out_root = Path(args.out_root)
    if not out_root.is_absolute():
        out_root = ROOT / out_root
    backfill_dir = None
    if str(args.funding_backfill_dir).lower() not in ("", "none", "off"):
        backfill_dir = Path(args.funding_backfill_dir)
        if not backfill_dir.is_absolute():
            backfill_dir = ROOT / backfill_dir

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
                          skip_1h=args.skip_1h, skip_aux=args.skip_aux,
                          fear_greed_df=fg, backfill_dir=backfill_dir)
        s["elapsed_s"] = round(time.time() - t0, 1)
        summaries.append(s)
        print(f"[{c}] 完成: {s}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
