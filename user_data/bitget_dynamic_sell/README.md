# Bitget 版多币种日线动态止损策略（BitgetDynamicSell）

把 qlib `dynamic_sell` 策略（Binance 侧 `OtherDynamicSell` / `BtcDynamicSell`、HTX 侧 `HtxDynamicSell`）迁移到 **Bitget USDT 本位永续**。
交易期行情、资金费、下单全部走 Bitget API；模型与特征定义沿用 qlib 导出的 Binance 训练模型，不重训。

| 项目 | 取值 |
| --- | --- |
| 交易对 | `BTC/USDT:USDT`、`ETH/USDT:USDT`、`SOL/USDT:USDT`（BNB 不做） |
| 交易模式 | `futures` + **逐仓 `isolated`**（freqtrade 原生支持，启动时按配置设置逐仓/杠杆并切单向持仓） |
| 日线口径 | **Bitget 默认 `1Dutc`**：UTC 00:00 开盘/收盘 = **北京 08:00** 日界（对齐训练数据的 UTC 日线，无需时移） |
| 手续费 | `fee = 0.0006`（Bitget taker；maker 0.0002） |
| 资金分配 | BTC **28** / ETH **14** / SOL **14** USDT（合计 56；滚仓账本 `sleeve.json` 初始值） |
| 杠杆 | `ds_leverage = 5.0`（实盘 5x；回测配置 1.0） |
| API 端口 | BTC **7086** / ETH **7087** / SOL **7089** |
| 模型 | BTC `user_data/models/btc_dynamic_sell_btc`（annual/2026）；ETH/SOL `user_data/models/other_dynamic_sell_{coin}`（quarter_v6/2026-Q4） |
| 告警 | 沿用飞书 webhook + 阿里云邮箱配置 |
| 代理 | 默认 `http://127.0.0.1:7890` |

---

## 1. 目录与文件

```
user_data/bitget_dynamic_sell/
  BitgetDynamicSell.py          # 策略主文件（strategy_path 本目录 + strategy=BitgetDynamicSell）
  features.py exits.py models.py  # 与 Binance/HTX 版一致（特征/动态止损/模型推理）
  live_data.py                  # Bitget 资金费(8h)/恐慌贪婪 拉取与增量刷新（CSV 日期=UTC）
  entry_gate.py                 # 首次建仓闸门（UTC 00:00 日界）
  alerting.py                   # 飞书/邮件告警、连通性监控（Bitget 探针）
  history.py                    # 历史数据下载器（1d / 1h 真实标记价 / 资金费 / 恐贪）
  config_bitget_dynamic_1d_{btc,eth,sol}_{live,backtest}.json
  _run_coin.bat start_live.bat start_dryrun.bat update_live_data.bat menu.bat
  _linux_common.sh start_live.sh start_dryrun.sh update_live_data.sh start_webserver.sh services.sh install_linux.sh deploy.sh reset.sh
  systemd/freqtrade-bitget-dynamic@.service  freqtrade-bitget-dynamic-data@.service  .timer

scripts/bitget_dynamic_sell/
  download_data.py              # 下载回测历史数据（--coins btc,eth,sol --proxy ...）
  update_live_data.py           # 增量更新单个币种资金费/恐贪 CSV
  live_data_daemon.py           # 定时刷新守护（--once / --interval）
  launcher.py                   # 本机启动器（币种菜单/多币种）
  prepare_runtime_config.py     # 运行时配置生成（代理/端口/DB 覆盖）
  deploy_bitget.sh              # 服务器部署兼容入口（转发到 user_data/bitget_dynamic_sell/deploy.sh）

user_data/data_bitget/futures/          # 回测数据：<SYMBOL>_USDT_USDT-1d-futures.feather 等
user_data/data_bitget_live/<coin>/      # 运行期辅助数据：funding_rate_<SYMBOL>.csv、fear_greed_index.csv、
                                        # live_state(_dryrun).json、sleeve(_dryrun).json、关键事件日志
```

---

## 2. 关键实现说明

### 2.1 日界（1Dutc，UTC 00:00 = 北京 08:00）

- Bitget 1d 永续 K 线 ccxt 默认粒度即 `1Dutc`（时间戳 UTC 00:00），与 qlib 训练用的 Binance 日线口径一致。
- 策略全部日期（信号日/生效日、入场闸门、状态文件、日志）使用 UTC 自然日，会话偏移 `SESSION_OFFSET = 0`。
- 入场闸门窗口：信号日 T 收盘后，T+1 日开盘（UTC 00:00）起 2 小时内首次建仓，即 **北京 08:00~10:00**。
- 辅助数据 CSV（资金费、恐贪）`date` 也统一存 UTC 日期/时间。

### 2.2 交易所适配（`freqtrade/exchange/bitget.py` 两处小改）

1. `ohlcv_candle_limit`：1d（futures/mark/funding）单次上限设为 **90**。
   Bitget 日线接口单次最多返回 90 根（ccxt 即使传 limit=1000 也只回 90）；设为 90 后 freqtrade
   启动拉 400+ 根历史会自动分 5 次翻页，否则启动数据不足不会出信号。
2. `load_leverage_tiers`：Bitget 只有按 symbol 的杠杆档位接口且 USDT 永续有 900+ 个市场，
   启动时只加载配置白名单里的交易对（结果缓存到 `<datadir>/futures/leverage_tiers_USDT.json`），
   避免启动时上百次请求；逐仓强平价计算需要档位里的维持保证金率。

逐仓由 freqtrade 原生 `set_margin_mode` / `set_leverage` 处理；实盘启动时 `additional_exchange_init`
会调用 `set_position_mode(False)` 把账户切为单向持仓（下单前账户为空仓时执行）。dry-run 不下单、不改账户设置。

### 2.3 资金费与标记价

- 实盘/dry-run 资金费：freqtrade 通过 `fetch_funding_history`（Bitget 私有账单接口）结算；mark/funding_rate
  K 线用于估算，直接取 Bitget 接口。
- 回测/特征预热的数据：
  - `*-1h-funding_rate.feather`：Bitget `mix/market/history-fund-rate` 只提供近约 3 个月（8h 结算：00/08/16 UTC）；
    更早区间由 `download_data.py` 用本地已有资金费 feather 回填（默认 `user_data/data_htx/futures/`，
    仅用于特征预热与回测费用估算），重叠区间以 Bitget 为准。
  - `*-1h-mark.feather`：使用 Bitget **真实标记价**历史接口 `mix/market/history-mark-candles`
    （单页最多 200 根，按 endTime 向前翻页），不做代理。
- 资金费 CSV `date` 存 UTC 字符串；到期判断：最后一条 + 8h + 10min。

### 2.4 辅助数据路径

- 默认 `user_data/data_bitget_live/<coin>/funding_rate_<SYMBOL>.csv` 与 `fear_greed_index.csv`
  （可用 `ds_funding_csv` / `ds_fear_greed_csv` 覆盖）。
- 策略进程内 `AuxDataUpdater` 线程每 900s 检查，**到期才请求**（资金费 8h 结算 +10min 宽限，恐贪次日 UTC 00:10）。
- 入场闸门“今日开盘价”：取 Bitget 1d 当前会话 K 线（`1Dutc` 当日）的 open，失败 5 分钟后重试，取不到 fail-closed。
- 恐慌贪婪指数仍取 alternative.me，按 UTC 日期保存。

### 2.5 关键事件日志（logs/bitget_<coin>_*.log）

- 沿用 `user_data/common/keylog.py`，按币种写独立文件：
  - 实盘：`logs/bitget_<coin>_live.log`（如 `logs/bitget_btc_live.log`）
  - dry-run：`logs/bitget_<coin>_dryrun.log`（每行带 `[模拟]` 标记）
- 记录建仓（含初始止损/依据）、调整止损、平仓、非正常平仓、异常、未建仓原因；同时以 `[KEY]` 前缀输出到普通日志。
- 轮转：北京时间跨天后首次写入时重命名为 `logs/bitget_<coin>_live.YYYY-MM-DD.log`，默认保留 90 天（`ds_keylog_keep_days`）。
- 状态文件：`user_data/data_bitget_live/<coin>/keylog_state.json`；配置开关 `ds_keylog_enabled` 等与 HTX 版一致。

---

## 3. 密钥与配置

3 个 live 配置已在本地写入 Bitget API 凭据（`exchange.key` / `exchange.secret` / `exchange.password`(Passphrase)）。
`user_data/*` 被 `.gitignore` 忽略，不会提交；README 不记录明文密钥。实盘前请确认配置文件权限为 600、只下发给部署服务器。
密钥曾在对话中明文出现，建议实盘前在 Bitget 轮换一把新 key 并同步更新本地 live 配置。

各币种配置差异：

| 币种 | 配置 | 端口 | stake | ds_scheme/ds_fold | ds_model_root | ds_funding_csv |
| --- | --- | --- | --- | --- | --- | --- |
| BTC | `config_bitget_dynamic_1d_btc_live.json` | 7086 | 28 | annual / 2026 | `user_data/models/btc_dynamic_sell_btc` | `user_data/data_bitget_live/btc/funding_rate_BTCUSDT.csv` |
| ETH | `config_bitget_dynamic_1d_eth_live.json` | 7087 | 14 | quarter_v6 / 2026-Q4 | `user_data/models/other_dynamic_sell_eth` | `user_data/data_bitget_live/eth/funding_rate_ETHUSDT.csv` |
| SOL | `config_bitget_dynamic_1d_sol_live.json` | 7089 | 14 | quarter_v6 / 2026-Q4 | `user_data/models/other_dynamic_sell_sol` | `user_data/data_bitget_live/sol/funding_rate_SOLUSDT.csv` |

`sleeve`（滚仓账本）：`ds_sleeve_enabled=true`，`ds_sleeve_cap_mult=1.5`，`ds_sleeve_floor=3.0`
（保证金低于 3 USDT 暂停该币开仓；可按资金规模在配置里调整）。

代理默认 `http://127.0.0.1:7890`（`http_proxy`/`https_proxy`/`ds_update_proxy` 与 ccxt `httpsProxy`/`wsProxy`）；
不需要代理时把这些字段改为 `""` 或删除对应 `httpsProxy`/`wsProxy`。

---

## 4. 历史数据下载（回测/特征预热用）

```bash
# 全量下载 BTC/ETH/SOL 的 1d、1h 真实标记价、资金费 feather 与辅助 CSV（约 3~5 分钟）
.venv/Scripts/python.exe scripts/bitget_dynamic_sell/download_data.py \
    --coins btc,eth,sol --proxy http://127.0.0.1:7890

# 只增量更新某币种资金费/恐贪 CSV（Bitget 接口）
.venv/Scripts/python.exe scripts/bitget_dynamic_sell/update_live_data.py \
    --config user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_btc_live.json --force
```

产物：

- `user_data/data_bitget/futures/BTC_USDT_USDT-1d-futures.feather`（UTC 00:00 时间戳，1Dutc）
- `user_data/data_bitget/futures/*-1h-mark.feather`（Bitget 真实标记价）、`*-1h-funding_rate.feather`
- `user_data/data_bitget_live/<coin>/funding_rate_<SYMBOL>.csv`、`fear_greed_index.csv`

说明：`--funding-backfill-dir` 默认 `user_data/data_htx/futures`（更早资金费回填源），传 `none` 表示只用 Bitget 近 3 个月。

---

## 5. 回测

freqtrade 的 `data_dir` 配置键不生效，数据目录由 `--datadir` 指定（或默认 `user_data/data/<exchange>`）。

```bash
# BTC（模型 annual/2026）
.venv/Scripts/python.exe -m freqtrade backtesting \
  -c user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_btc_backtest.json \
  --datadir user_data/data_bitget --timerange 20260101-20261221

# ETH / SOL（模型 quarter_v6/2026-Q4，有效区间 2026-10-01 ~ 2026-12-31）
.venv/Scripts/python.exe -m freqtrade backtesting \
  -c user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_eth_backtest.json \
  --datadir user_data/data_bitget --timerange 20261001-20261221
```

回测配置：`fee=0.0006`、`margin_mode=isolated`、`stake_amount=unlimited`（1x 全额复利，`ds_leverage=1.0`）、
`ds_alignment_mode=false`、`ds_model_mode=live`、`ds_sleeve_enabled=false`。

---

## 6. 运行（dry-run / 实盘）

### Windows

```bat
rem 模拟盘（交互选币种，独立 DB tradesv3_bitget_dynamic_<coin>_dryrun.sqlite）
user_data\bitget_dynamic_sell\start_dryrun.bat
user_data\bitget_dynamic_sell\start_dryrun.bat btc eth

rem 实盘
user_data\bitget_dynamic_sell\start_live.bat btc

rem 更新辅助数据（资金费/恐贪）
user_data\bitget_dynamic_sell\update_live_data.bat btc
```

### 服务器一键部署（`deploy.sh`）

首次部署或更新代码后，在服务器上执行（**root**；非 root 会自动 `sudo` 重新执行）：

```bash
# 1) 本机（Windows Git Bash）上传 3 份 live 配置（含 Bitget 密钥，不入 Git）到服务器
scp user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_btc_live.json \
    user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_eth_live.json \
    user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_sol_live.json \
    root@<服务器IP>:/opt/git/freqtrade/user_data/bitget_dynamic_sell/

# 2) 服务器上执行部署（自动 git 同步 -> 环境检查 -> 配置校验 -> 代理 -> systemd ->
#    鉴权 -> 辅助数据同步 -> 启动/重启并验证 /api/v1/ping）
cd /opt/git/freqtrade
sudo bash user_data/bitget_dynamic_sell/deploy.sh            # 全部 3 个币种
sudo bash user_data/bitget_dynamic_sell/deploy.sh btc        # 只处理 btc
sudo bash user_data/bitget_dynamic_sell/deploy.sh --no-start # 只部署校验，不启动
sudo bash user_data/bitget_dynamic_sell/deploy.sh --dryrun btc  # 前台 dry-run 冒烟
```

若服务器尚未拉取新代码，可直接用引导命令（脚本会先 `git pull --ff-only origin develop`）：

```bash
sudo bash -c 'curl -fsSL https://raw.githubusercontent.com/cpaqyx/freqtrade/develop/user_data/bitget_dynamic_sell/deploy.sh -o /tmp/bitget_deploy.sh && bash /tmp/bitget_deploy.sh'
```

说明：
- 代理默认 `PROXY=auto`（直连优先，其次 `127.0.0.1:7890`，都不通则保留配置原值；可设 `PROXY=keep|none|http://ip:port`），修改前自动备份 `*.json.bak`；
- 若本地与 `origin/develop` 分叉，默认中止并提示；确认无本地提交需保留时可加 `--reset-if-diverged`（`git reset --hard origin/develop`，未跟踪的 live 配置不受影响）；
- 配置校验：`key/secret/password` 非空、`margin_mode=isolated`、`strategy=BitgetDynamicSell`、模型 registry 存在、端口不冲突，并把配置权限收紧为 `600`；
- 鉴权失败会在重启服务前中止（旧进程不受影响）；
- 部署是幂等的，后续更新代码/配置后重复执行即可；只重启并验证可单独用 `reset.sh`。

### 启动/重启/校验（`reset.sh`）

```bash
sudo bash user_data/bitget_dynamic_sell/reset.sh            # 当前已启用/运行的币种
sudo bash user_data/bitget_dynamic_sell/reset.sh btc eth    # 指定币种
sudo bash user_data/bitget_dynamic_sell/reset.sh all        # 全部已发现币种
```

`reset.sh` 会先校验配置与 Python 语法、启用服务与数据定时器、重启 systemd 服务，并等待进程 active 且本地 `/api/v1/ping` 返回 200，失败时输出 `systemctl status` / `journalctl` / stderr 末尾（旧服务不会因校验失败被重启）。

### Linux 手动命令（参考）

```bash
# dry-run
DS_COIN=btc bash user_data/bitget_dynamic_sell/start_dryrun.sh

# 实盘前台（非 systemd；单实例锁 logs/bitget_dynamic_<coin>_live.lock）
DS_COIN=btc bash user_data/bitget_dynamic_sell/start_live.sh

# systemd 单元安装（deploy.sh 已自动完成）
sudo cp user_data/bitget_dynamic_sell/systemd/freqtrade-bitget-dynamic* /etc/systemd/system/
sudo systemctl daemon-reload
sudo bash user_data/bitget_dynamic_sell/services.sh start btc eth sol
sudo bash user_data/bitget_dynamic_sell/services.sh status
```

环境变量：`DS_COIN`（btc/eth/sol）、`DS_CONFIG`、`DS_PROXY`、`DS_API_PORT`、`DS_LISTEN_IP`、`DS_DB_URL`。

启动日志关键字：`[DATA]`、`[MODEL]`、`[SIGNAL]`、`[GATE]`、`[SLEEVE]`、`[KEY]`、`[ALERT]`。
时间均为北京时间显示，但周期口径是 UTC 日（北京 08:00 日界）。

---

## 7. 已知限制与提醒

1. **模型有效期**：BTC 模型有效至 2026-12-31，ETH/SOL 有效至 2026-12-31（quarter_v6/2026-Q4 自 2026-10-01 起）。
   到期只告警不拦截（沿用 Binance/HTX 侧行为），请尽快重训/导出新折模型并更新 registry。
2. **资金费历史缺口**：Bitget 只保留近约 3 个月资金费；更早区间（180 天特征预热、2026 全年回测）依赖本地历史
   feather 回填（默认来自 HTX 数据），不是 Bitget 原生数据；实时更新与近 3 个月以 Bitget 为准。
3. **逐仓强平**：回测/dry-run 使用 freqtrade 逐仓强平公式（Bitget 适配公式 + 杠杆档位维持保证金率），
   实盘强平价以 Bitget 返回的持仓强平价为准；动态止损先于强平生效。
4. **账户设置切换**：实盘启动会为配置交易对设置逐仓（`set_margin_mode("isolated")`）并调用
   `set_position_mode(False)` 将 USDT 永续账户切为单向持仓（账户级设置，空仓时无冲突）；dry-run 不改账户。
5. **代理**：默认 `http://127.0.0.1:7890`，如服务器/本机无代理请改为直连（`""` 或删除代理字段）。
6. **API Secret** 由用户填写到 3 个 live 配置中；请避免把含密钥配置提交到公开仓库。
7. **日线接口限制**：Bitget 1d 单次最多 90 根，已在适配层处理；架盘初段的 400+ 根由 freqtrade 分 5 次拉取，
   启动日志可见分段请求，若历史接口限频失败会自动重试。
