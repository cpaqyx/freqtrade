"""BTC 日线策略特征计算（逐行移植 qlib user/dynamic_sell_btc/src/s2_talib_selected.py 与
s3_crypto_features.py 的资金费率 / 恐慌贪婪指数部分）。

约束：
- 计算公式、窗口、前视滞后（日线：资金费/恐慌指数用当天的值）与 qlib 完全一致；
- 不包含 kote/CoinMetrics 链上特征：qlib 配置 features.exclude_groups=["crypto"]，
  且 8 个方案 151 折选出的全部特征中不含任何 k_/cm__ 特征，因此本策略只需 TA-Lib 精选 74 列
  + 资金费 17 列 + 恐慌指数 21 列，共 112 列候选特征。
- 输入 DataFrame 需含 open/high/low/close/volume，索引为 UTC 时间（日线 00:00）。
  资金费/恐慌指数的计算结果按日期 ffill 到 K 线索引。
"""
from __future__ import annotations

import re
from pathlib import Path

import numpy as np
import pandas as pd
import talib

CDL_FUNCTIONS = [
    "CDLHAMMER", "CDLINVERTEDHAMMER", "CDLHANGINGMAN", "CDLSHOOTINGSTAR", "CDLDOJI",
    "CDLDRAGONFLYDOJI", "CDLGRAVESTONEDOJI", "CDLHIGHWAVE", "CDLMARUBOZU", "CDLSPINNINGTOP",
    "CDLENGULFING", "CDLHARAMI", "CDLHARAMICROSS", "CDLPIERCING", "CDLDARKCLOUDCOVER",
    "CDLCOUNTERATTACK", "CDLHOMINGPIGEON", "CDLMATCHINGLOW", "CDLMORNINGSTAR", "CDLEVENINGSTAR",
    "CDL3WHITESOLDIERS", "CDL3BLACKCROWS", "CDL3INSIDE", "CDL3OUTSIDE", "CDL3LINESTRIKE",
    "CDLHIKKAKE", "CDLTRISTAR", "CDLRISEFALL3METHODS", "CDLADVANCEBLOCK", "CDL3STARSINSOUTH",
]

# 与 params.yaml label 段一致
MA_PERIOD = 6
MA_BUFFER = 0.0001
INITIAL_STOP_PCT = 0.04
RATCHET_STEP = 0.02
TRAIL_PCT = 0.01
LOOKBACKS = (20, 30)


def _div(a, b):
    with np.errstate(divide="ignore", invalid="ignore"):
        return a / b


def _vwma(close, volume, period):
    cv = pd.Series(close * volume)
    vol = pd.Series(volume)
    return (cv.rolling(period).sum() / vol.rolling(period).sum()).to_numpy()


def compute_talib_selected(ohlcv: pd.DataFrame) -> pd.DataFrame:
    """s2_talib_selected.compute 的逐行移植。"""
    o, h, l, c, v = (ohlcv[k].to_numpy(dtype=float) for k in
                     ["open", "high", "low", "close", "volume"])
    vol_s = ohlcv["volume"]
    ret = ohlcv["close"].pct_change().to_numpy(dtype=float)
    f = {}
    # 均线与通道
    sma20 = talib.SMA(c, timeperiod=20)
    f["sma_dev_20"] = c / sma20 - 1
    f["ema_dev_12_26"] = talib.EMA(c, timeperiod=12) / talib.EMA(c, timeperiod=26) - 1
    upper, middle, lower = talib.BBANDS(c, timeperiod=20, nbdevup=2, nbdevdn=2)
    width = upper - lower
    bb_pos = _div(c - lower, width)
    f["bb_pos"] = np.where(width == 0, np.nan, bb_pos)
    f["bb_width"] = width / middle
    d_up, d_mid, d_low = talib.DONCHIAN(h, l, timeperiod=20)
    d_width = d_up - d_low
    don_pos = _div(c - d_low, d_width)
    f["don_pos"] = np.where(d_width == 0, np.nan, don_pos)
    f["don_break"] = c / d_up - 1
    st_line, st_dir = talib.SUPERTREND(h, l, c, timeperiod=10, multiplier=3)
    f["st_dir"] = st_dir
    f["st_dev"] = (c - st_line) / c
    f["sar_dev"] = (c - talib.SAR(h, l, acceleration=0.02, maximum=0.2)) / c
    f["vwma_dev_20"] = c / _vwma(c, v, 20) - 1
    # 动量
    f["rsi_14"] = talib.RSI(c, timeperiod=14) / 100
    macd, _, macdhist = talib.MACD(c, fastperiod=12, slowperiod=26, signalperiod=9)
    f["macd_12_26"] = macd / c
    f["macd_hist"] = macdhist / c
    f["roc_10"] = talib.ROC(c, timeperiod=10) / 100
    f["adx_14"] = talib.ADX(h, l, c, timeperiod=14) / 100
    f["di_diff"] = (talib.PLUS_DI(h, l, c, timeperiod=14) - talib.MINUS_DI(h, l, c, timeperiod=14)) / 100
    aroon_down, aroon_up = talib.AROON(h, l, timeperiod=25)
    f["aroon_diff"] = (aroon_up - aroon_down) / 100
    f["cci_14"] = talib.CCI(h, l, c, timeperiod=14) / 100
    slowk, slowd = talib.STOCH(h, l, c, fastk_period=5, slowk_period=3, slowd_period=3)
    f["kd_k"] = slowk / 100
    f["kd_cross"] = (slowk - slowd) / 100
    f["mfi_14"] = talib.MFI(h, l, c, v, timeperiod=14) / 100
    f["trix_30"] = talib.TRIX(c, timeperiod=30) / 100
    f["cmo_14"] = talib.CMO(c, timeperiod=14) / 100
    f["bop"] = talib.BOP(o, h, l, c)
    f["psy_12"] = talib.PSY(c, timeperiod=12) / 100
    f["ultosc"] = talib.ULTOSC(h, l, c, timeperiod1=7, timeperiod2=14, timeperiod3=28) / 100
    # 成交量
    f["cmf_20"] = talib.CMF(h, l, c, v, timeperiod=20)
    vol20 = vol_s.rolling(20).sum().to_numpy()
    obv = talib.OBV(c, v)
    obv20 = pd.Series(obv).shift(20).to_numpy()
    f["obv_chg_20"] = _div(obv - obv20, vol20)
    vol10 = vol_s.rolling(10).sum().to_numpy()
    f["adosc_3_10"] = _div(talib.ADOSC(h, l, c, v, fastperiod=3, slowperiod=10), vol10)
    f["pvo_12_26"] = talib.PVO(v, fastperiod=12, slowperiod=26) / 100
    f["rvol"] = talib.RVOL(v)
    # 波动率
    f["natr_14"] = talib.NATR(h, l, c, timeperiod=14) / 100
    f["bbw_20"] = talib.BBW(c, timeperiod=20, nbdevup=2, nbdevdn=2) / 100
    f["cvi_10"] = talib.CVI(h, l, timeperiod=10) / 100
    f["massi"] = talib.MASSI(h, l, fastperiod=9, slowperiod=25)
    f["rvi_10"] = talib.RVI(c, timeperiod=10) / 100
    f["ulcer_14"] = talib.ULCER(c, timeperiod=14) / 100
    # 统计
    f["ret_std_20"] = talib.STDDEV(ret, timeperiod=20)
    f["lr_slope_14"] = talib.LINEARREG_SLOPE(c, timeperiod=14) * 13 / c
    f["lr_angle_14"] = talib.LINEARREG_ANGLE(c, timeperiod=14) / 90
    f["prank_20"] = talib.PERCENTRANK(c, timeperiod=20) / 100
    f["median_dev_20"] = c / talib.MEDIAN(c, timeperiod=20) - 1
    f["skew_30"] = talib.SKEW(ret, timeperiod=30)
    f["kurt_30"] = talib.KURTOSIS(ret, timeperiod=30)
    # K 线形态
    for func in CDL_FUNCTIONS:
        f[func.lower()] = getattr(talib, func)(o, h, l, c) / 100
    out = pd.DataFrame(f, index=ohlcv.index)
    return out.replace([np.inf, -np.inf], np.nan)


# ------------------------------------------------------------------ s3 辅助特征（资金费/恐慌指数）
def _zscore(s, n):
    mp = max(10, n // 2)
    m = s.rolling(n, min_periods=mp).mean()
    sd = s.rolling(n, min_periods=mp).std()
    return (s - m) / sd.replace(0, np.nan)


def _pct_rank(s, n):
    mp = max(20, n // 2)
    return s.rolling(n, min_periods=mp).apply(lambda a: (a <= a[-1]).mean(), raw=True)


def _signed_streak(sign):
    sign = sign.replace(0, np.nan).ffill().fillna(0)
    grp = (sign != sign.shift(1)).cumsum()
    run = sign.groupby(grp).cumcount() + 1
    return (run * sign).astype(float)


def _days_since(cond, idx):
    pos = np.where(cond.fillna(False).to_numpy())[0]
    out = np.full(len(cond), np.nan)
    if len(pos) == 0:
        return pd.Series(out, index=idx)
    j = np.searchsorted(pos, np.arange(len(cond)), side="right") - 1
    ok = j >= 0
    out[ok] = np.arange(len(cond))[ok] - pos[j[ok]]
    return pd.Series(out, index=idx)


def _sanitize(name):
    return re.sub(r"[^0-9a-zA-Z]+", "_", str(name)).strip("_").lower()


def compute_aux_features(index: pd.DatetimeIndex, funding_csv: str | Path,
                         fear_greed_csv: str | Path) -> pd.DataFrame:
    """s3_crypto_features.py 第 1、2 节（资金费率 + 恐慌贪婪指数）的逐行移植。"""
    idx = pd.DatetimeIndex(index)
    if idx.tz is not None:
        idx_naive = idx.tz_convert("UTC").tz_localize(None)
    else:
        idx_naive = idx
    # 统一按“日期”对齐（qlib 中 ohlcv index 为无时区日期）
    idx_day = idx_naive.normalize()
    feats = {}

    def add(name, series):
        s = series.sort_index()
        # 以日期为键做 ffill（qlib 的 ohlcv 索引为日粒度）
        s.index = pd.DatetimeIndex(s.index).normalize()
        s = s[~s.index.duplicated(keep="last")]
        s = s.reindex(idx_day, method="ffill")
        feats[name] = s.to_numpy(dtype=float)

    # 1. 资金费率：当天均值 + 趋势/变化/相对位置/事件类特征
    fd = pd.read_csv(funding_csv, dtype={"date": str})
    fd["day"] = pd.to_datetime(fd["date"].str[:10])
    fm = fd.groupby("day")["funding_rate"].mean()
    fm7 = fm.rolling(7, min_periods=4).mean()
    fm30 = fm.rolling(30, min_periods=15).mean()
    add("funding_mean", fm)
    add("funding_mean_7d", fm7)
    add("funding_dev_7d", fm - fm7)
    add("funding_mean_30d", fm30)
    add("funding_dev_30d", fm - fm30)
    add("funding_ma7_minus_ma30", fm7 - fm30)
    add("funding_chg_3d", fm - fm.shift(3))
    add("funding_chg_7d", fm - fm.shift(7))
    add("funding_cum_3d", fm.rolling(3, min_periods=2).sum())
    add("funding_cum_7d", fm.rolling(7, min_periods=4).sum())
    add("funding_cum_30d", fm.rolling(30, min_periods=15).sum())
    add("funding_z_90", _zscore(fm, 90))
    add("funding_pct_180", _pct_rank(fm, 180))
    add("funding_abs_7d", fm.abs().rolling(7, min_periods=4).mean())
    add("funding_signed_streak", _signed_streak(np.sign(fm)).clip(-30, 30))
    add("funding_flips_10d", (np.sign(fm).diff().abs() > 0).astype(float).rolling(10, min_periods=5).sum())
    add("funding_extreme_days", _days_since(fm.abs() >= 5e-4, fm.index))

    # 2. 恐慌贪婪指数
    fg = pd.read_csv(fear_greed_csv, dtype={"date": str})
    fg_raw = pd.Series(fg["value"].to_numpy(dtype=float), index=pd.to_datetime(fg["date"])).sort_index()
    fg_raw = fg_raw[~fg_raw.index.duplicated(keep="last")]
    fgs = fg_raw / 100.0
    fg_ma20 = fgs.rolling(20, min_periods=10).mean()
    fg_ma60 = fgs.rolling(60, min_periods=30).mean()
    fg_hi30 = fgs.rolling(30, min_periods=15).max()
    fg_lo30 = fgs.rolling(30, min_periods=15).min()
    add("fear_greed", fgs)
    add("fear_greed_chg_5d", fgs.diff(5))
    add("fear_greed_chg_1d", fgs.diff(1))
    add("fear_greed_chg_3d", fgs.diff(3))
    add("fear_greed_chg_10d", fgs.diff(10))
    add("fear_greed_chg_20d", fgs.diff(20))
    add("fear_greed_ma_ratio_20", fgs / fg_ma20 - 1)
    add("fear_greed_ma_ratio_60", fgs / fg_ma60 - 1)
    add("fear_greed_dev_20", fgs - fg_ma20)
    add("fear_greed_ma5_minus_ma20", fgs.rolling(5, min_periods=3).mean() - fg_ma20)
    add("fear_greed_z_60", _zscore(fgs, 60))
    add("fear_greed_z_120", _zscore(fgs, 120))
    add("fear_greed_pct_120", _pct_rank(fgs, 120))
    add("fear_greed_pct_365", _pct_rank(fgs, 365))
    fg_sgn = fgs.diff().apply(np.sign).replace(0, np.nan).ffill()
    add("fear_greed_dir_5d", fg_sgn.rolling(5, min_periods=5).mean())
    add("fear_greed_signed_streak", _signed_streak(fg_sgn).clip(-20, 20))
    add("fear_greed_drawdown_30", fgs / fg_hi30 - 1)
    add("fear_greed_rebound_30", fgs / fg_lo30 - 1)
    add("fear_greed_days_since_low_60",
        fgs.rolling(60, min_periods=30).apply(lambda a: len(a) - 1 - np.argmin(a), raw=True))
    shock = fgs.diff(3) <= -0.10
    ds = _days_since(shock, fgs.index)
    add("fear_greed_shock_days", ds)
    add("fear_greed_shock_decay", (0.5 - fgs).clip(lower=0) * np.exp(-ds / 5.0))
    out = pd.DataFrame(feats, index=idx_day)
    out.attrs["funding"] = 17
    out.attrs["fear_greed"] = int(out.shape[1] - 17)
    return out.replace([np.inf, -np.inf], np.nan)


def compute_all_features(ohlcv: pd.DataFrame, funding_csv: str | Path,
                         fear_greed_csv: str | Path) -> pd.DataFrame:
    """返回与 qlib talib_selected + crypto(资金费/恐慌指数) 对应的全部 112 列（含索引日期对齐）。"""
    talib_df = compute_talib_selected(ohlcv)
    aux = compute_aux_features(ohlcv.index, funding_csv, fear_greed_csv)
    funding_n = int(aux.attrs.get("funding", 0))
    fg_n = int(aux.attrs.get("fear_greed", 0))
    aux.index = talib_df.index
    out = pd.concat([talib_df, aux], axis=1)
    out.attrs["group_counts"] = {
        "talib": int(talib_df.shape[1]),
        "funding": funding_n,
        "fear_greed": fg_n,
    }
    return out
