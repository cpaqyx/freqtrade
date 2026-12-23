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
| `user_data/btc_dynamic_sell/entry_gate.py` | 入场闸门判定（UTC 00:00 后 2 小时 / 偏离当日开盘 2% 则放弃当日首次建仓，平仓后放行） |
| `user_data/btc_dynamic_sell/alerting.py` | 飞书 + 阿里云邮箱告警队列、连通性/鉴权/交易错误监控（`btc_alert` 配置段） |
| `user_data/btc_dynamic_sell/live_data.py` | 资金费率/恐慌贪婪到期增量刷新（数据到期才请求）与后台刷新线程 |
| `user_data/models/btc_dynamic_sell_btc/` | 8 方案 151 折 × 2 方向 = 302 个 LightGBM 模型、`registry.json`（含 `live` 最新 annual 2026 折模型） |
| `user_data/data_qlib/` | qlib 导出参考数据：OHLCV、资金费、恐慌贪婪、特征基准 CSV、策略交易/信号/折汇总参考 CSV |
| `user_data/data_qlib_alignment/` | qlib 同源合成永续数据（与 qlib spot OHLCV 完全相同的 1d futures、1h mark、1h funding_rate），用于逐笔数值对齐 |
| `user_data/data_btc_live/` | 实盘/仿真用资金费率、恐慌贪婪指数（`scripts/btc_dynamic_sell/update_live_data.py` 更新） |
| `user_data/data/binance/futures/` | 币安真实永续数据：1d/1h futures、1h mark、1h funding_rate（2019-09 起，已下载至最新） |
| `user_data/config_btc_dynamic_1d_qlib_alignment.json` | qlib 对齐回测配置（合成同源数据、fee=0.00035、rolling、ignore_stake_limits=true） |
| `user_data/config_btc_dynamic_1d_backtest_real.json` | 真实永续数据回测配置 |
| `user_data/config_btc_dynamic_1d_live.json` | 实盘/dry-run 生产配置（**本地保存、不入库**，含 API key/secret、邮箱授权码、飞书 webhook；部署时手动 `scp` 到服务器） |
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

:: 4) dry-run（模拟盘，强制 --dry-run，不下真实订单）
user_data\btc_dynamic_sell\start_dryrun.bat

:: 5) 实盘（配置已生产就绪，dry_run=false，直接运行）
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

配置：`user_data/config_btc_dynamic_1d_live.json`（**本地保存、不入库**；首次部署或改配置后手动 `scp` 到服务器，见 `LINUX_DEPLOY.md` 第 3 节）
- 生产凭据（币安 API key/secret、邮箱授权码、飞书 webhook）仅保存在本地与服务器的该配置文件中，不提交 GitHub；默认 `dry_run=false` 直接实盘；需要模拟盘时使用 `start_dryrun.bat` / `start_dryrun.sh`（强制 `--dry-run`）即可，无需改配置。
- 永续合约：`trading_mode=futures`，`margin_mode=isolated`，交易对 `BTC/USDT:USDT`，`leverage()` 默认 1.0，可用配置 `btc_leverage` 调整（如 `btc_leverage=5.0` 为 5x，受交易所上限约束）；当前实盘配置为固定保证金 `stake_amount=60`、`btc_leverage=5.0`（名义约 300 USDT）、`tradable_balance_ratio=1.0`。
- 代理：配置内置 `httpsProxy`/`wsProxy=http://127.0.0.1:7890` 与 `http_proxy`/`https_proxy`/`btc_update_proxy`；如目标服务器代理不同，启动时用 `BTC_PROXY=<代理URL>` 或 `BTC_PROXY=none`（直连）覆盖，无需改文件（运行时配置会写入 `.runtime_config_btc_dynamic_live.json`）。`webserver_config.json` 的代理需单独修改。
- 显示货币：`fiat_display_currency=""`（留空，界面/API 直接以 USDT 显示）。服务器访问不到 CoinGecko 时，若仍配置 `USD`，freqUI 轮询 `/api/v1/profit|balance|...` 会在请求线程内反复重试 CoinGecko（超时可达 120s）并占用 SQLite 连接，最终连接池耗尽（`QueuePool limit of size 5 overflow 10 reached`），主循环 `update_trades_without_assigned_fees` 等 DB 操作超时抛 `sqlalchemy.exc.TimeoutError` 导致进程退出重启。除关闭法币换算外，`freqtrade/persistence/models.py` 已将文件型 SQLite 连接池从默认 5+10 提升为 `pool_size=20, max_overflow=40, pool_timeout=60s`（并设 sqlite `timeout=30s`）。
- 模型：`btc_model_mode=live` 固定使用 `registry.live`（annual 2026 折模型）；启动/每日校验模型有效期（`test_start~test_end`）与 `meta.json` 内 `sha256`、特征列；**超出有效期仅日志 + 每日飞书/邮件告警，不拦截交易，策略继续正常运行**；模型加载或 `sha256`/特征列完整性校验失败才会告警并禁止新入场（持仓继续止损管理）。建议在年底前后重训/导出 2027 折并更新 `registry.live`。`btc_alignment_mode=false`，实盘退出用市价单（`order_types.exit=market`），避免限价不成交；live/dry-run 若误配 `btc_alignment_mode=true` 会直接报错拒绝运行。
- freqtrade 自动平仓开关均关闭：`minimal_roi={"0":100}`、`stoploss=-0.99`、`trailing_stop=False`、`use_custom_stoploss=False`、`exit_profit_only=False`、`ignore_roi_if_entry_signal=False`、`position_adjustment_enable=False`，无 protections。
- 信号时点：**实盘/dry-run 实时数据默认不含未收盘 K 线**，数据帧末行就是最新已收盘日线 T；策略直接把信号写在 T 行，freqtrade 在下一交易日 T+1 开盘尝试入场，**不再对信号额外移位**（此前“把上一根信号复制到最新行”的写法会导致信号错到 T-1，已移除）。
- 止损执行（实盘）：`custom_exit` 从建仓日起**逐根重放所有已收盘 K 线**及今日虚拟 K 线（开盘=今日 UTC 开盘价，高/低含当前实时价）；重启/断线期间任一历史 bar 首次触发止损会立即按市价平仓并输出 `[EXIT] 补放历史已收盘K线止损` 日志；建仓日早于/缺失于加载窗口时用 `trade.open_rate` 兜底（忽略 MA6，初始止损按 ±4%）并告警；建仓日早于 400 根窗口的老仓位不再静默失去止损管理。盘中止损仍只有 30 秒轮询价格，插针可能延迟到下次轮询，实际成交价/滑点/手续费/资金费与回测会有偏差。
- 入场闸门（`confirm_trade_entry`，配置 `btc_entry_gate=true`；单测见 `entry_gate.py`）：
  - 当日首次建仓若距当日 UTC 00:00 已超过 `btc_entry_gate_max_hours`（默认 2 小时）→ 放弃当日建仓；
  - 做多时现价 ≥ 今日 UTC 开盘价 × 1.02，或做空时现价 ≤ 开盘价 × 0.98（偏差阈值 `btc_entry_gate_max_deviation=0.02`，即偏离有利方向 2%）→ 放弃当日建仓；今日开盘价获取失败按 fail-closed 拒绝本次入场（稍后自动重试，不写入放弃状态）；
  - 一旦放弃，当日后续循环不再尝试；**若当日已有平仓记录，后续再入场不受 2h/2% 限制，但受冷却时间与次数上限约束**：平仓后需冷却 `btc_reentry_cooldown_min`（默认 30 分钟），且当日最多再入场 `btc_reentry_max_per_day`（默认 1 次）；达到上限后当日不再入场；
  - 闸门状态写入 `user_data/data_btc_live/live_state.json`（live）或 `live_state_dryrun.json`（dry-run，可用 `btc_live_state_file` 覆盖），含 `abandoned_date` / `abandoned_reason` / `exit_dates` 最近 10 条 / `last_exit_ts` / `reentry_date` / `reentry_count`。
- 辅助数据：策略读取 `user_data/data_btc_live/funding_rate_BTCUSDT.csv` 和 `fear_greed_index.csv`（路径由 `btc_funding_csv` / `btc_fear_greed_csv` 配置，策略、更新脚本、daemon 统一解析）。
  实盘配置已开启 `btc_auto_update=true`，后台线程每 `btc_update_interval_sec=900` 秒检查一次，但**数据到期才发请求**：
  资金费率在“最后记录 + 8h + 10min 宽限”后才刷新；恐慌贪婪在“最后日期次日 00:10 UTC”后才刷新
  （保证 UTC 00:00 后拿到新一天数据）；未到期仅读 CSV 并输出“本次跳过请求（已最新）”。
  CSV 写入使用跨进程文件锁（`.aux_update.lock`）+ 原子替换，避免进程内 updater / 启动前 `--once` / systemd timer 并发写冲突；
  策略启动同步检查使用 `force=False`（去掉重复强制请求）。
  **数据质量 fail-closed**：资金费率最新记录超过 `btc_max_funding_age_hours`（默认 24 小时）、恐慌贪婪最新日期超过 `btc_max_fg_age_days`（默认 2 天）、或末行关键模型特征为 NaN 时，告警并禁止新入场（持仓止损继续管理），数据恢复后自动解除。
  特征缓存键包含 OHLCV 末 60 根数值 hash、模型目录/registry/模型文件 mtime、CSV 路径与 mtime，数据或模型变化自动重算。
  也可手动执行 `scripts/btc_dynamic_sell/update_live_data.py`（增量，`--force` 强制请求）或 `live_data_daemon.py` 独立守护；
  更新状态写入 `user_data/data_btc_live/update_status.json`。kotecharts 链上 / Coin Metrics 数据未接入。
- 日志（时间戳统一北京时间，数据内容仍为 UTC；便于 grep 的分级前缀）：
  - `[DATA]`：数据就绪报告（日线最新已收盘/当前进行中日期、TA-Lib 列数、资金费/恐贪最新值与下次到期时间、派生 112 列特征与模型特征数）；
  - `[SIGNAL]`：每根已收盘日线的多/空 score vs 门槛、trend 过滤、结论（无信号/有信号）与信号日→生效日；
  - `[GATE]`：入场闸门放行/拒绝（放弃当日建仓）原因；
  - `[ACCOUNT]`：启动后每小时输出一次账户余额（可用/占用/总额、其他币种）与当前持仓（方向/数量/开仓价/杠杆/未实现盈亏/强平价）；
  - `[TRADE]`：每次成交明细（开/平方向、数量、成交价、名义金额、手续费、原因、已实现盈亏）；
  - `[MODEL]`：模型有效期/sha256/特征列校验结果；`[EXIT]`：历史已收盘 K 线补放止损（触发日/理论触发价/当前价）；
  - `[ALERT]`：告警触发/恢复/发送结果。
- 告警（配置段 `btc_alert`，见 `config_btc_dynamic_1d_live.json`）：
  - 通道：飞书机器人 Webhook + 阿里云邮箱 SMTP SSL（`smtp.aliyun.com:465`，发件人/账号 `cpaqyx@aliyun.com`，收件人 `cpaqyx@gmail.com`）；授权码已写入生产配置（仍支持环境变量 `BTC_ALERT_EMAIL_PASSWORD` > 配置 `"ENV:VAR"` > 本地 `user_data/btc_dynamic_sell/.email_password` 覆盖，无需额外配置）；
  - 监控：每 300s 公有 ping、每 900s 私有 `fetch_balance`（`exchange.key/secret` 即使被 freqtrade 启动时从配置移除，也会从 `config_files` 回退读取）；连续 4 小时无任何成功通信 → `network_stall`；鉴权/签名/IP 白名单错误 → `auth_error` 立即告警；交易/余额错误 5 分钟内持续或连续 3 次 → `order_error`；辅助数据更新失败 → `aux_update_error`；告警恢复后发送恢复通知，同一 key 4 小时内不重复发送，飞书/邮件单通道失败按退避重试最多 20 次；
  - 实盘调用链路：`start_live.bat`（Windows）/ `user_data/btc_dynamic_sell/start_live.sh`（Linux）；
    服务器部署与 systemd 步骤见 `user_data/btc_dynamic_sell/LINUX_DEPLOY.md`。

风险提示：
1. 真实交易所手续费/资金费与回测 `fee=0.00035` 不同（实盘以交易所实际费率为准；可把 live 配置 fee 改成账户实际 taker 费率用于 dry-run 估算）。训练/回测用币安现货日线，实盘用 U 本位永续日线，存在基差/插针差异（真实永续回测约 371/401 笔一致、30 笔缺失/31 笔新增），属已接受的数据源差异；若要求严格复现需改用现货信号并重新验证。
2. 若使用 `stake_amount=unlimited` + `tradable_balance_ratio=0.99`（预留 1% 手续费），受交易所 1000 BTC 及杠杆档位限制（未开启 `ignore_stake_limits`），与 qlib 理论 100% 全权益复利在资金量增大后会有差异；当前固定保证金/5x 配置放大盈亏与强平风险，且与 ETH 共用同一合约账户可用余额，60+45 保证金需额外预留手续费/资金费缓冲，请按账户规模评估。
3. 模型为 annual 2026 折的静态模型；**当前模型有效期至 2026-12-31**，跨年后仅每天日志 + 飞书/邮件告警（`model_expired`），**不会拦截交易、策略照常运行**；建议重训/导出 2027 折模型并更新 registry（见下节）。
4. 盘中止损仅按最新价近似，极端跳空/插针/流动性不足时成交价可能偏离回测止损价；历史已收盘 bar 触发的止损会在下一轮循环按市价补放。

---

## 关键事件日志（按币种独立文件）

- 目录：统一存放于 `logs/dynamic_sell/`；文件名为 `ds_{交易所}_{coin}_{live|dryrun}.log`（如 `logs/dynamic_sell/ds_binance_btc_live.log`、`ds_binance_eth_live.log`、`ds_binance_bnb_live.log`、`ds_binance_sol_live.log`；HTX 为 `ds_htx_<coin>_live.log`，Bitget 为 `ds_bitget_<coin>_live.log`；服务器路径 `/opt/git/freqtrade/logs/dynamic_sell/`）；写入时加文件锁；每条同时以 `[KEY]` 前缀输出到普通日志（站点可见）。
- 轮转：北京时间跨天后首次写入时把前一天文件重命名为 `ds_<exchange>_<coin>_live.YYYY-MM-DD.log`，保留 90 天。
- 记录内容：
  - `[建仓]` / `[建仓·止损]` / `[建仓·依据]`：建仓时间、交易对、方向、杠杆、保证金、名义金额、数量、成交价、手续费、初始止损价、止损价格偏离%、止损保证金亏损%、信号日/模型/多空 score 与门槛/趋势过滤/入场闸门/今日开盘/滚仓账本等依据；
  - `[调整止损]`：调整时间、交易对、触发参照日线、当前价、当前浮盈%与金额、调整前后止损价；
  - `[平仓]`：平仓时间、交易对、方向、盈亏%（亏损为负）、盈亏金额、成交价、原因与平仓依据、最近止损价及滑点；
  - `[非正常平仓]`：交易所侧平仓（人工手动平仓或爆仓/强平）等非策略原因，只记一次，并注明本地 sqlite 已由 freqtrade 自动对账同步；
  - `[异常]`：网络/接口/模型/数据/策略/数据库/其他异常，同一类别北京时间当日只记录一次（跨进程、跨重启）；
  - `[未建仓]`：闸门放弃/拒绝、数据质量或模型校验未通过等原因，同类原因当日只记录一次。
- 止损只在 UTC 日线收盘后按收盘价更新，因此 `[调整止损]` 通常出现在每日数据刷新（北京时间 08:10 左右）后的首轮判断；盘中不会移动止损价。
- 状态文件：各币 `user_data/data_other_live/<coin>/keylog_state.json`（BTC 为 `user_data/data_btc_live/keylog_state.json`）；当日去重状态 `logs/dynamic_sell/ds_<exchange>_<coin>_live.log.state.json`（按币种独立）；dry-run 行带 `[模拟]` 标记。可用配置 `ds_keylog_enabled`（BTC 为 `btc_keylog_enabled`）关闭。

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
