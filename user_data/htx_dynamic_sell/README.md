# HTX 版多币种日线动态止损策略（HtxDynamicSell）

把 qlib `dynamic_sell` 策略（原 Binance 侧 `OtherDynamicSell` / `BtcDynamicSell`）迁移到 **HTX USDT 本位永续**。
交易期行情、资金费、下单全部走 HTX API；模型与特征定义沿用 qlib 导出的 Binance 训练模型，不重训。

| 项目 | 取值 |
| --- | --- |
| 交易对 | `BTC/USDT:USDT`、`ETH/USDT:USDT`、`SOL/USDT:USDT`（BNB 不做） |
| 交易模式 | `futures` + **全仓 `cross`**（HTX ccxt 不支持 setMarginMode，逐仓不可用） |
| 日线口径 | **UTC+8 日界**：HTX 1d 以北京时间 00:00（UTC 16:00）开盘/收盘 |
| 手续费 | `fee = 0.0005`（HTX taker） |
| 资金分配 | BTC 30 / ETH 20 / SOL 15 USDT（滚仓账本 `sleeve.json` 初始值） |
| 杠杆 | `ds_leverage = 5.0`（沿用 Binance 侧配置） |
| API 端口 | BTC 9086 / ETH 9087 / SOL 9088（9089 预留） |
| 模型 | BTC `user_data/models/btc_dynamic_sell_btc`（annual/2026）；ETH/SOL `user_data/models/other_dynamic_sell_{coin}`（quarter_v6/2026-Q4） |
| 告警 | 沿用 Binance 侧飞书 webhook + 阿里云邮箱配置 |

---

## 1. 目录与文件

```
user_data/htx_dynamic_sell/
  HtxDynamicSell.py            # 策略主文件（freqtrade 按 strategy_path 本目录 + strategy=HtxDynamicSell 加载）
  features.py exits.py models.py  # 从 other_dynamic_sell 原样复用（特征/动态止损/模型推理）
  live_data.py                 # HTX 资金费(8h)/恐慌贪婪 拉取与增量刷新（CSV 日期=北京时间）
  entry_gate.py                # 首次建仓闸门（会话时钟 UTC+8）
  alerting.py                  # 飞书/邮件告警、连通性监控、订单异常告警（HTX 版）
  history.py                   # 历史数据下载器（HTX 1d/1h/mark/资金费/恐贪）
  config_htx_dynamic_1d_{btc,eth,sol}_{live,backtest}.json
  _run_coin.bat start_live.bat start_dryrun.bat update_live_data.bat menu.bat
  _linux_common.sh start_live.sh start_dryrun.sh update_live_data.sh start_webserver.sh services.sh install_linux.sh
  systemd/freqtrade-htx-dynamic@.service  freqtrade-htx-dynamic-data@.service  .timer

scripts/htx_dynamic_sell/
  download_data.py             # 下载回测历史数据（--coins btc,eth,sol --proxy ...）
  update_live_data.py          # 增量更新单个币种资金费/恐贪 CSV
  live_data_daemon.py          # 定时刷新守护（--once / --interval）
  launcher.py                  # 本机启动器（币种菜单/多币种）
  prepare_runtime_config.py    # 运行时配置生成（代理/端口/DB 覆盖）

user_data/data_htx/futures/            # 回测数据：<SYMBOL>_USDT_USDT-1d-futures.feather 等
user_data/data_htx_live/<coin>/        # 运行期辅助数据：funding_rate_<SYMBOL>.csv、fear_greed_index.csv、
                                       # live_state(_dryrun).json、sleeve(_dryrun).json、关键事件日志
```

---

## 2. 关键实现说明

### 2.1 UTC+8 日界（核心）

- HTX 1d K 线时间戳为 UTC 16:00（= 北京 00:00）。`freqtrade/exchange/htx.py` 在读取 `FUTURES/1d` 时
  把时间戳 **统一 +8h**（UTC 16:00 → 次日 00:00 UTC），得到"会话日标签"（北京自然日）。
- `_now_is_time_to_refresh` 对 `1d/FUTURES` 用 `now_utc + 8h` 判断换线，保证北京 00:00 后才拉新收盘 K 线。
- 策略内所有日期（信号日/生效日、入场闸门、状态文件、日志）统一用 `_session_day` / `_session_clock`
  （UTC+8 墙上时间）。`_session_days_from_dates` 对已平移或未平移的 date 列都能得到同一会话日，
  因此回测直接读原始时间戳的 feather 也一致。
- 资金费 CSV 的 `date` 存为北京时间字符串（HTX 8h 结算 → 北京 00:00/08:00/16:00）。
- 恐慌贪婪指数日期转为北京时间日期后合入。

### 2.2 全仓 cross 适配

- `Htx._supported_trading_mode_margin_pairs` 只保留 `(SPOT, NONE)` 与 `(FUTURES, CROSS)`；
  `_ccxt_config` 增加 `options.defaultMarginMode = "cross"`。
- `Htx.get_liquidation_price` 在 cross 下返回 `None`：freqtrade 基类只实现逐仓强平公式；
  全仓强平由 HTX 账户级风控引擎处理，本策略在回测/模拟中不额外模拟全仓强平（动态止损先触发）。

### 2.3 资金费与标记价

- 实盘/dry-run 资金费：由 freqtrade 通过 `fetch_funding_history`（HTX `v5/account/bills`）结算；
  dry-run 用本地 `-1h-mark.feather` + `-1h-funding_rate.feather` 估算。
- HTX 历史 mark kline 接口不支持 from/to（只返回最近 2000 根），因此回测的 `-1h-mark.feather`
  用 **1h 永续 K 线收盘价** 代理（与标记价偏差很小，只影响资金费估算，不影响信号）。
- HTX 资金费接口单页最多 100 条，下载器按 `end_time = 最早一条 - 1` 向前翻页拉全历史
  （BTC 自 2020-10-21 16:00 UTC 起 6755 条）。

### 2.4 辅助数据路径

- 默认 `user_data/data_htx_live/<coin>/funding_rate_<SYMBOL>.csv` 与 `fear_greed_index.csv`
  （可用 `ds_funding_csv` / `ds_fear_greed_csv` 覆盖）。
- 策略进程内 `AuxDataUpdater` 线程每 900s 检查，**到期才请求**（资金费 8h 结算 +10min 宽限，恐贪次日 UTC 00:10）。
- 入场闸门"今日开盘价"：取 HTX 1d 当前会话 K 线（未收盘）的 open，失败 5 分钟后重试，取不到则 fail-closed。

### 2.5 关键事件日志（logs/dynamic_sell/ds_htx_<coin>_*.log）

- 沿用 Binance 侧 `user_data/common/keylog.py`，按币种写独立文件：
  - 实盘：`logs/dynamic_sell/ds_htx_<coin>_live.log`（如 `logs/dynamic_sell/ds_htx_btc_live.log`、`logs/dynamic_sell/ds_htx_eth_live.log`、`logs/dynamic_sell/ds_htx_sol_live.log`）
  - dry-run：`logs/dynamic_sell/ds_htx_<coin>_dryrun.log`（每行带 `[模拟]` 标记）
- 记录内容：建仓（含初始止损/依据）、调整止损、平仓、非正常平仓、异常（同类当日一次）、未建仓/放弃建仓原因（当日一次）；
  同时以 `[KEY]` 前缀输出到普通日志（systemd stdout/`journalctl` 可见）。
- 轮转：北京时间跨天后首次写入时，把前一天文件重命名为 `logs/dynamic_sell/ds_htx_<coin>_live.YYYY-MM-DD.log`，默认保留 90 天（`ds_keylog_keep_days`）。
- 状态文件：`user_data/data_htx_live/<coin>/keylog_state.json`（持仓止损价/已记录平仓/待成交依据/对账水位）；
  当日去重状态：`logs/dynamic_sell/ds_htx_<coin>_live.log.state.json`。
- 配置开关：`ds_keylog_enabled`（默认 true）、`ds_keylog_file`（自定义完整路径，优先于命名规则）、
  `ds_keylog_prefix`（覆盖文件名前缀，默认 `ds_htx`）、`ds_keylog_keep_days`、`ds_keylog_state_file`。
- 服务日志（进程 stdout/stderr）仍由 systemd 写入 `logs/ds_htx_<coin>_live_stdout.log` / `logs/ds_htx_<coin>_live_stderr.log`。

---

## 3. 密钥与配置

3 个 live 配置已在本地写入 HTX API 的 `key`/`secret`（`user_data/*` 被 `.gitignore` 忽略，不会提交；
README 中不记录明文密钥）。实盘前请确认配置文件权限为 600、只下发给部署服务器，不要提交到任何仓库。
代理默认 `http://127.0.0.1:7890`（`http_proxy`/`https_proxy`/`ds_update_proxy` 与 ccxt `httpsProxy`/`wsProxy`）；
不需要代理时把这些字段改为 `""` 或删除对应 `httpsProxy`/`wsProxy`。

各币种配置差异：

| 币种 | 配置 | 端口 | stake | ds_scheme/ds_fold | ds_model_root |
| --- | --- | --- | --- | --- | --- |
| BTC | `config_htx_dynamic_1d_btc_live.json` | 9086 | 30 | annual / 2026 | `user_data/models/btc_dynamic_sell_btc` |
| ETH | `config_htx_dynamic_1d_eth_live.json` | 9087 | 20 | quarter_v6 / 2026-Q4 | `user_data/models/other_dynamic_sell_eth` |
| SOL | `config_htx_dynamic_1d_sol_live.json` | 9088 | 15 | quarter_v6 / 2026-Q4 | `user_data/models/other_dynamic_sell_sol` |

`sleeve`（滚仓账本）：`ds_sleeve_enabled=true`，`ds_sleeve_cap_mult=1.5`，`ds_sleeve_floor=5.0`
（保证金低于 5 USDT 暂停该币开仓；可按资金规模在配置里调整）。

---

## 4. 历史数据下载（回测/模拟估算用）

```bash
# 全量下载 BTC/ETH/SOL 的 1d、1h(mark 代理)、资金费 feather 与辅助 CSV（约 3 分钟）
.venv/Scripts/python.exe scripts/htx_dynamic_sell/download_data.py \
    --coins btc,eth,sol --proxy http://127.0.0.1:7890

# 只增量更新某币种资金费/恐贪 CSV
.venv/Scripts/python.exe scripts/htx_dynamic_sell/update_live_data.py \
    --config user_data/htx_dynamic_sell/config_htx_dynamic_1d_btc_live.json --force
```

产物：

- `user_data/data_htx/futures/BTC_USDT_USDT-1d-futures.feather`（**原始 UTC 16:00 时间戳**）
- `user_data/data_htx/futures/*-1h-mark.feather`、`*-1h-funding_rate.feather`
- `user_data/data_htx_live/<coin>/funding_rate_<SYMBOL>.csv`、`fear_greed_index.csv`

---

## 5. 回测

注意：freqtrade 的 `data_dir` 配置键不生效，数据目录由 `--datadir` 指定（或默认 `user_data/data/<exchange>`）。

```bash
# BTC（模型 annual/2026，回测 2026 年）
.venv/Scripts/python.exe -m freqtrade backtesting \
  -c user_data/htx_dynamic_sell/config_htx_dynamic_1d_btc_backtest.json \
  --datadir user_data/data_htx --timerange 20260101-20261219

# ETH / SOL（模型 quarter_v6/2026-Q4，有效区间 2026-10-01 ~ 2026-12-31）
.venv/Scripts/python.exe -m freqtrade backtesting \
  -c user_data/htx_dynamic_sell/config_htx_dynamic_1d_eth_backtest.json \
  --datadir user_data/data_htx --timerange 20261001-20261219
```

回测配置：`fee=0.0005`、`stake_amount=unlimited`（1x 全额复利，`ds_leverage=1.0`）、`ds_alignment_mode=false`、
`ds_model_mode=live`、`ds_sleeve_enabled=false`。

---

## 6. 运行（dry-run / 实盘）

### Windows

```bat
rem 模拟盘（交互选币种，独立 DB tradesv3_htx_dynamic_<coin>_dryrun.sqlite）
user_data\htx_dynamic_sell\start_dryrun.bat
user_data\htx_dynamic_sell\start_dryrun.bat btc eth

rem 实盘
user_data\htx_dynamic_sell\start_live.bat btc

rem 更新辅助数据（资金费/恐贪）
user_data\htx_dynamic_sell\update_live_data.bat btc
```

### Linux

```bash
# dry-run
DS_COIN=btc bash user_data/htx_dynamic_sell/start_dryrun.sh

# 实盘（单实例锁 logs/ds_htx_<coin>_live.lock）
DS_COIN=btc bash user_data/htx_dynamic_sell/start_live.sh

# systemd（多币种）
sudo cp user_data/htx_dynamic_sell/systemd/freqtrade-htx-dynamic* /etc/systemd/system/
sudo systemctl daemon-reload
sudo bash user_data/htx_dynamic_sell/services.sh start btc eth sol
sudo bash user_data/htx_dynamic_sell/services.sh status

# 修改代码或手动改 live 配置后，一键校验 + 重启 + 检查是否成功（默认重启当前已启用币种）
sudo bash user_data/htx_dynamic_sell/reset.sh
sudo bash user_data/htx_dynamic_sell/reset.sh btc        # 或指定币种 / all

# 清理 order_id='None'/空 且 amount=0 的幽灵 Trade（三币统一处理）
sudo bash user_data/htx_dynamic_sell/cleanup_invalid_orders.sh           # 仅检查，不改动
sudo bash user_data/htx_dynamic_sell/cleanup_invalid_orders.sh --apply   # 备份数据库、删除幽灵记录并重启
```

> 幽灵记录来源：HTX v5 下单返回 ccxt 未映射的业务错误码时，ccxt 4.5.98 不会抛异常，
> 而是返回 `id=None` 的空订单对象；旧代码将其存成 `order_id='None'`，随后每 30 秒查询报
> `1067 The order_id field is invalid`。代码侧已在下单后校验订单号并拒绝落库，同时打印 HTX
> 原始响应（`HTX raw response: ...`）。清理脚本只处理 `is_open=1、amount=0、订单号无效` 的记录，
> 清理前会检查 HTX 持仓/挂单，有持仓/挂单或接口失败时拒绝清理。
>
> 无法下单（`Exchange returned no valid order id ... HTX raw response: {"code":1497,...}`）：
> HTX 账户为**双向持仓（dual_side）**时，下单必须带 `position_side=long/short`。适配层启动时
> 自动查询持仓模式并按开/平仓方向补齐该参数（开空 `sell+short`、平空 `buy+short+reduceOnly`），
> 同时开启 ccxt `enableLastJsonResponse` 以保留 HTX 原始错误响应。

环境变量：`DS_COIN`（btc/eth/sol）、`DS_CONFIG`、`DS_PROXY`、`DS_API_PORT`、`DS_LISTEN_IP`、`DS_DB_URL`。

启动日志关键字：`[DATA]`（数据就绪/特征状态）、`[MODEL]`（模型有效期/完整性）、`[SIGNAL]`（每日信号）、
`[GATE]`（入场闸门）、`[SLEEVE]`（滚仓保证金）、`[KEY]`（关键事件日志）、`[ALERT]`（告警通道）。

---

## 7. 已知限制与提醒

1. **模型有效期**：BTC 模型有效至 2026-12-31，ETH/SOL 有效至 2026-12-31（quarter_v6/2026-Q4 自 2026-10-01 起）。
   到期只告警不拦截（沿用 Binance 侧行为），请尽快重训/导出新折模型并更新 registry。
2. **逐仓不支持**：HTX ccxt 无 `setMarginMode`，只启用全仓 cross。
3. **回测不模拟全仓强平**，也不模拟资金费在持仓中的实时扣减流程以外的交易所级风控；动态止损先于强平生效。
4. **mark 历史为 1h 永续收盘价代理**，仅影响 dry-run/回测资金费估算，实盘资金费以 HTX bills 为准。
5. **代理**：默认 `http://127.0.0.1:7890`，如服务器/本机无代理请改为直连（`""` 或删除代理字段）。
6. **API Secret** 必须由用户填写到 3 个 live 配置中；Access Key 已写入，请避免把含密钥配置提交到公开仓库。
