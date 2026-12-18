# BtcDynamicSell —— qlib `dynamic_sell_btc` 迁移到 freqtrade

把 `E:\git\qlib\user\dynamic_sell_btc` 训练好的 BTCUSDT 日线多空动态止损策略迁移到本 freqtrade 仓库：
模型、特征、止损规则、滚动折全部对齐 qlib，并提供对齐回测、真实永续数据回测、dry-run/实盘启动与自动参数优化脚本。

---

## 1. 交付文件

| 路径 | 说明 |
|---|---|
| `user_data/strategies/BtcDynamicSell.py` | 策略主体（1x 多空、T 收盘信号 T+1 开盘入场、qlib 动态止损由 custom_exit/custom_exit_price 重放；freqtrade 自带 ROI/trailing/custom_stoploss/protection 等自动平仓全部关闭） |
| `user_data/btc_dynamic_sell/features.py` | s2 精选 TA-Lib 74 列 + s3 资金费 17 列 + 恐慌贪婪 21 列特征（与 qlib 逐值一致） |
| `user_data/btc_dynamic_sell/models.py` | LightGBM 模型加载、RobustZScore 标准化、按折推理 |
| `user_data/btc_dynamic_sell/exits.py` | qlib base 动态止损重放（MA6/±4% 初始止损 + 2% 棘轮 + 1% 追踪；开盘跳空/止损/数据末强平） |
| `user_data/models/btc_dynamic_sell_btc/` | 8 方案 151 折 × 2 方向 = 302 个 LightGBM 模型、`registry.json`（含 `live` 最新 annual 2026 折模型） |
| `user_data/data_qlib/` | qlib 导出参考数据：OHLCV、资金费、恐慌贪婪、特征基准 CSV、策略交易/信号/折汇总参考 CSV |
| `user_data/data_qlib_alignment/` | qlib 同源合成永续数据（与 qlib spot OHLCV 完全相同的 1d futures、1h mark、1h funding_rate），用于逐笔数值对齐 |
| `user_data/data_btc_live/` | 实盘/仿真用资金费率、恐慌贪婪指数（`scripts/btc_dynamic_sell/update_live_data.py` 更新） |
| `user_data/data/binance/futures/` | 币安真实永续数据：1d/1h futures、1h mark、1h funding_rate（2019-09 起，已下载至最新） |
| `user_data/config_btc_dynamic_1d_qlib_alignment.json` | qlib 对齐回测配置（合成同源数据、fee=0.00035、rolling、ignore_stake_limits=true） |
| `user_data/config_btc_dynamic_1d_backtest_real.json` | 真实永续数据回测配置 |
| `user_data/config_btc_dynamic_1d_live.json` | 实盘/dry-run 配置（只需补 API key/secret，按需改 `dry_run`） |
| `scripts/btc_dynamic_sell/export_qlib_models.py` | 从 qlib 导出/重训 302 个模型与 registry（需 qlib 的 `.venv`） |
| `scripts/btc_dynamic_sell/build_qlib_alignment_data.py` | 生成 qlib 同源合成永续数据 |
| `scripts/btc_dynamic_sell/compare_qlib.py` | freqtrade 回测交易与 qlib `strategy_trades.csv` 逐笔对比 |
| `scripts/btc_dynamic_sell/run_all_schemes.py` | 全部 8 个方案依次回测+对比+汇总 |
| `scripts/btc_dynamic_sell/verify_alignment_gate.py` | 对齐验收闸门（逐笔一致才算 PASS） |
| `scripts/btc_dynamic_sell/optimize_params.py` | hyperopt 自动调参 + walk-forward 样本外验证 |
| `scripts/btc_dynamic_sell/update_aux_data.py` / `update_live_data.py` | 增量更新资金费/恐慌贪婪/永续行情数据 |
| `scripts/btc_dynamic_sell/live_data_daemon.py` | 独立辅助数据定时刷新守护（启动一次 + 每15分钟 + 每天UTC0后一次） |
| `scripts/btc_dynamic_sell/prepare_runtime_config.py` | 按环境变量生成运行时配置（代理/端口/dry-run 等覆盖） |
| `user_data/btc_dynamic_sell/*.bat` / `*.sh` / `systemd/` | Windows / Linux 启动、更新、WebServer 脚本与 systemd 服务 |
| `user_data/btc_dynamic_sell/LINUX_DEPLOY.md` | Linux 服务器（/opt/git/freqtrade）部署步骤 |

> 对 freqtrade 核心做了 2 处**可选开关**（不改变默认行为，仅对齐/回测配置开启）：
> 1. `freqtrade/exchange/exchange.py`：配置 `ignore_stake_limits: true` 时忽略交易所单笔 1000 BTC 上限与杠杆档位名义上限，使 `stake_amount="unlimited"` 可按 qlib 全权益复利下单。
> 2. `freqtrade/optimize/backtesting.py`：策略属性 `allow_same_candle_reverse=False` 时，同方向平仓后不在同一根 K 线再入场（去掉 `can_short` 的当日反手/再入场二次循环，匹配 qlib “平仓日下一根开盘才可再入场”）。

---

## 2. 快速开始

```bat
:: 1) 对齐回测（annual 方案，逐笔对比 qlib）
user_data\btc_dynamic_sell\backtest_alignment.bat

:: 2) 全部 8 个滚动方案 + 验收闸门
user_data\btc_dynamic_sell\backtest_all_schemes.bat

:: 3) 真实币安永续数据回测（先更新数据）
user_data\btc_dynamic_sell\update_live_data.bat
user_data\btc_dynamic_sell\backtest_real.bat

:: 4) dry-run（先填 API key，dry_run=true 可先空 key）
user_data\btc_dynamic_sell\start_dryrun.bat

:: 5) 实盘：把 config 里 dry_run 改为 false 并填 key/secret
user_data\btc_dynamic_sell\start_live.bat

:: 6) 自动调参
user_data\btc_dynamic_sell\optimize_params.bat --epochs 80
```

手动命令（在仓库根目录执行）：

```powershell
# 对齐回测
.venv\Scripts\python.exe -m freqtrade backtesting `
  --config user_data/config_btc_dynamic_1d_qlib_alignment.json --strategy BtcDynamicSell `
  --datadir user_data/data_qlib_alignment/binance --timerange 20210101-20261210 --cache none --export trades
.venv\Scripts\python.exe scripts\btc_dynamic_sell\compare_qlib.py --scheme annual

# 真实数据回测
.venv\Scripts\python.exe -m freqtrade backtesting `
  --config user_data/config_btc_dynamic_1d_backtest_real.json --strategy BtcDynamicSell `
  --datadir user_data/data/binance --timerange 20210101-20261218 --cache none --export trades
.venv\Scripts\python.exe scripts\btc_dynamic_sell\compare_qlib.py --scheme annual --out user_data\btc_dynamic_sell\realdata
```

> 注意：`freqtrade backtesting --datadir` 传的路径要包含交易所子目录（如 `user_data/data_qlib_alignment/binance` 或 `user_data/data/binance`），
> `download-data` 用配置里的默认 `data_dir` 时会自动落到 `user_data/data/binance/futures/`。

---

## 3. 对齐结果（8 个滚动方案全部逐笔一致）

数据：qlib 同源合成永续（OHLCV 与 qlib spot 完全相同，1h mark=日开盘价，funding 与 qlib 8h 结算时点一致），
fee=0.00035 双边，1x 全额复利，`BTC/USDT:USDT`，timerange 2021-01-01~2026-12-09。

| 方案 | qlib 笔数 | ft 笔数 | 逐笔匹配 | 入场价 | 平仓日 | 平仓原因 | 平仓价最大偏差 | 单笔收益最大偏差 | qlib 复利 | ft 复利 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| annual | 401 | 401 | 401 | 401/401 | 401/401 | 401/401 | 4.9e-6 bp | 6.1e-4 | 24.119x | 24.034x |
| annual_w3 | 383 | 383 | 383 | 383/383 | 383/383 | 383/383 | 4.9e-6 bp | 6.1e-4 | 20.056x | 19.988x |
| annual_w2 | 318 | 318 | 318 | 318/318 | 318/318 | 318/318 | 4.9e-6 bp | 6.1e-4 | 4.442x | 4.429x |
| semi | 362 | 362 | 362 | 362/362 | 362/362 | 362/362 | 4.9e-6 bp | 9.0e-4 | 13.172x | 13.125x |
| quarter | 371 | 371 | 371 | 371/371 | 371/371 | 371/371 | 4.9e-6 bp | 6.1e-4 | 9.634x | 9.608x |
| quarter_v6 | 368 | 368 | 368 | 368/368 | 368/368 | 368/368 | 4.9e-6 bp | 6.1e-4 | 13.914x | 13.875x |
| month | 358 | 358 | 358 | 358/358 | 358/358 | 358/358 | 4.9e-6 bp | 6.1e-4 | 14.327x | 14.295x |
| fixed | 107 | 107 | 107 | 107/107 | 107/107 | 107/107 | 4.9e-6 bp | 1.4e-4 | 1.578x | 1.577x |

明细见 `user_data/btc_dynamic_sell/alignment/summary_all_schemes.csv`、
`summary_all_schemes.json`、`trade_diff_<scheme>.csv`（每次可运行 `verify_alignment_gate.py` 复核，当前 ALL PASS）。

### 与 qlib 的小差异来源（已确认可接受）

1. **手续费口径**：qlib 为建仓 0.02% + 平仓 0.05%；freqtrade 用统一 `fee=0.00035` 双边。逐笔收益差均值约 -1e-5，最大 0.0006，复利终值 -0.35%。
2. **资金费计价基准**：qlib 按建仓价 E × 区间累计费率计费；freqtrade 按每期标记价（对齐数据中用日开盘价）× 费率计费。资金费结算时点/次数完全一致，逐笔差异均值约 -1e-5，最大 0.059%。
3. 价格与止损价使用相同 OHLCV，平仓价差异仅来自浮点精度（< 1e-5 bp）。

### 排查过程中修掉的两个大偏差（重要）

1. **同根 K 线反手导致 410 vs 401 笔**：freqtrade 在 `can_short=True` 时允许同一根日线内平仓后再次反向入场，而 qlib 是“平仓日之后下一根开盘才可再入场”。表现为多出 27 笔/漏 18 笔。用策略属性 `allow_same_candle_reverse=False` 关闭同 K 线二次循环后，笔数与日期 100% 对齐。
2. **仓位被 1000 BTC 上限截断导致 3x vs 24x**：币安 `BTC/USDT:USDT` 单笔最大 1000 BTC 且存在杠杆档位名义上限，freqtrade `stake_amount=unlimited` 会被 `validate_stake_amount` 截断，复利失真。对齐回测开启 `ignore_stake_limits=true` 后恢复全权益复利，复利 24.03x 对齐 qlib 24.12x。

### 真实币安永续数据回测 vs qlib

使用 `user_data/data/binance/futures` 真实永续 1d + 1h mark/funding，配置 `config_btc_dynamic_1d_backtest_real.json`：
- 402 笔（long 203 / short 199 左右），总收益约 +2011%，最大回撤约 36.3%，钱包夏普约 1.42。
- 与 qlib 基准对比：371/401 笔入场日期与方向一致，30 笔 qlib 有而真实数据没有、31 笔真实数据新增；匹配交易平仓日 358/371 一致。
- **原因**：qlib 原策略使用现货 OHLCV 训练/回测，真实配置用永续 OHLCV；两者插针、基差、高低点不同，会改变 TA-Lib 特征、模型分数（阈值附近翻转）、趋势过滤与止损触发/棘轮，属于数据源差异而非逻辑错误。若要求严格复现，请用对齐配置；若面向实盘绩效，请用真实配置并做样本外评估。

---

## 4. 实盘/dry-run 说明

配置：`user_data/config_btc_dynamic_1d_live.json`
- 必需：填 `exchange.key` / `exchange.secret`；实盘把 `dry_run` 改为 `false`（默认 `true` 模拟盘，钱包 10000 USDT）。
- 永续合约：`trading_mode=futures`，`margin_mode=isolated`，交易对 `BTC/USDT:USDT`，`leverage()` 固定返回 1.0。
- 代理：`ccxt_config` / `ccxt_async_config` 已配 `httpsProxy`/`wsProxy=http://127.0.0.1:7890`，异步请求 `aiohttp_trust_env=true`；如你的代理端口不同请改这两处。
- 模型：`btc_model_mode=live` 固定使用 `registry.live`（annual 2026 折最新模型）；`btc_alignment_mode=false`，实盘退出用市价单（`order_types.exit=market`），避免限价不成交。
- freqtrade 自动平仓开关均关闭：`minimal_roi={"0":100}`、`stoploss=-0.99`、`trailing_stop=False`、`use_custom_stoploss=False`、`exit_profit_only=False`、`ignore_roi_if_entry_signal=False`、`position_adjustment_enable=False`，无 protections。
- 信号时点：**实盘/dry-run 中策略会把上一根已收盘日线的信号复制到最新未完成日线行**，从而在 T+1 开盘入场（与回测内部 shift(1) 语义一致）。盘中未收盘时用最新价更新当日最高/最低判断止损；实际成交价/滑点/手续费/资金费与回测会有偏差。
- 辅助数据：策略读取 `user_data/data_btc_live/funding_rate_BTCUSDT.csv` 和 `fear_greed_index.csv`。
  实盘配置已开启 `btc_auto_update=true`（默认，每 `btc_update_interval_sec=900` 秒增量刷新，
  并在每天 UTC 00:01 之后强制做一次天维度刷新）；策略启动时会同步刷新一次，进程内后台线程持续刷新，
  特征缓存键包含 CSV 的 mtime，数据刷新后下一轮循环自动重算。也可手动执行
  `scripts/btc_dynamic_sell/update_live_data.py`（增量）或 `live_data_daemon.py` 独立守护；
  更新状态写入 `user_data/data_btc_live/update_status.json`。
- 实盘调用链路：`start_live.bat`（Windows）/ `user_data/btc_dynamic_sell/start_live.sh`（Linux）；
  服务器部署与 systemd 步骤见 `user_data/btc_dynamic_sell/LINUX_DEPLOY.md`。

风险提示：
1. 真实交易所手续费/资金费与回测 `fee=0.00035` 不同（实盘以交易所实际费率为准；可把 live 配置 fee 改成账户实际 taker 费率用于 dry-run 估算）。
2. 实盘仓位全权益 `unlimited` 受交易所 1000 BTC 及杠杆档位限制（未开启 ignore_stake_limits），与 qlib 理论复利在资金量增大后会有差异；请根据账户规模评估容量。
3. 模型为 annual 2026 折的静态模型；跨年后需重新训练/导出 2027 折模型并更新 registry（见下节）。
4. 盘中止损仅按最新价近似，极端跳空/插针/流动性不足时成交价可能偏离回测止损价。

---

## 5. 自动参数优化与建议

脚本：`scripts/btc_dynamic_sell/optimize_params.py`（或 `optimize_params.bat`）。
- 默认：真实永续数据配置，train=2021-01-01~2024-12-31 做 hyperopt（`--spaces buy` 9 个 buy 参数、默认 `SharpeHyperOptLossDaily`），再把最优参数写到 `user_data/btc_dynamic_sell/optimization/best_params_*.json`，随后 test=2025-01-01~2026-12-18 做样本外回测并输出 `report_latest.json`；临时策略参数文件会自动清理，不污染对齐默认参数。
- 可调参数：`ma_period, ma_buffer, initial_stop_pct, ratchet_step, trail_pct, threshold_offset, trend_lookback_a, trend_lookback_b, use_trend_filter`。
- **重要限制**：`ma_period / ma_buffer / initial_stop_pct / ratchet_step / trail_pct` 会改变 qlib label 的
  模拟结果；只在本脚本里改 freqtrade 参数而不重算 label、重训模型会导致分数/阈值与止损规则失配。
  对这类参数的端到端优化（重算 label + 重训每折 + 回测）见
  `scripts/btc_dynamic_sell/optimize_label_params.py` 与
  `user_data/btc_dynamic_sell/param_optimization/REPORT.md`（60 个组合结论：维持 base 参数）。
  `threshold_offset / trend_lookback_* / use_trend_filter` 只影响信号过滤，可低成本重评。
- 例：`optimize_params.bat --epochs 80 --train 20210101-20241231 --test 20250101-20261218`。
- 注意：小 epochs（如 20）容易过拟合/结果不稳定（示例中 20 epochs 选出的过严阈值导致测试期仅 12 笔且亏损），务必增大 epochs + 多段 walk-forward（例如逐年滚动训练/验证）并关注 trade 数、回撤与盈亏比，而非单看训练集收益。

进一步优化建议（freqtrade 生态）：
1. **费用/滑点建模**：实盘前用真实费率、滑点、资金费基准（标记价）重新回测真实数据；可对 `fee` 做敏感性分析。
2. **止损/趋势参数稳健性**：对参数做网格/贝叶斯搜索并做样本外滚动；优先微调 `threshold_offset`、`trail_pct`、`ratchet_step`、趋势过滤窗口，避免破坏 qlib 原逻辑过大。
3. **模型重训**：可每半年用 qlib `run.py` 重训 rolling 方案并重新运行 `scripts/btc_dynamic_sell/export_qlib_models.py` 更新全部 302 个模型与 registry；2027 年需扩展 qlib 折配置生成新折，导出后 `live` 会指向最新折。
4. **风控与执行**：保持 `max_open_trades=1` 与 1x；可评估加入账户级最大回撤熔断/停止交易保护、交易所侧硬止损（仅在极端断网时兜底，注意会与 qlib 规则不一致）、订单重试与部分成交处理。
5. **数据质量**：日线以 UTC 00:00 收盘、资金费 00/08/16 UTC 结算；实盘需保证代理稳定、定时更新辅助数据、监控数据缺失与特征 NaN。

---

## 6. 模型/特征复现与数据生成（如需重建）

环境：qlib 导出用 `E:\git\qlib\.venv\Scripts\python.exe`（含 lightgbm/qlib），freqtrade 用本仓库 `.venv\Scripts\python.exe`（需 `TA-Lib==0.8.4`，代码含 PSY/SUPER TREND 等）。

```powershell
# 1) 生成 qlib 同源合成永续数据（对齐用）
.venv\Scripts\python.exe scripts\btc_dynamic_sell\build_qlib_alignment_data.py

# 2) 从 qlib 重训/导出 302 个模型与 registry（用 qlib 的 python）
E:\git\qlib\.venv\Scripts\python.exe scripts\btc_dynamic_sell\export_qlib_models.py

# 3) 更新实盘辅助数据与永续行情
.venv\Scripts\python.exe scripts\btc_dynamic_sell\update_live_data.py --proxy http://127.0.0.1:7890

# 4) 验收对齐
.venv\Scripts\python.exe scripts\btc_dynamic_sell\verify_alignment_gate.py
```

特征一致性校验：迁移时已逐列对比 qlib 导出基准 CSV（`user_data/data_qlib/features/talib_selected_btcusdt.csv`、
`crypto_features_btcusdt.csv`），TA-Lib 列最大绝对误差 ~5e-11、辅助列 ~5e-10，NaN 分布一致。
模型导出校验：302/302 模型 `best_iter` 与 qlib 完全一致，阈值最大绝对误差 ~1e-16（见 `export_verify.csv/txt`）。
