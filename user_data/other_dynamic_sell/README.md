# OtherDynamicSell —— 通用多币种日线动态止损策略（qlib `dynamic_sell` 迁移）

以已迁移的 BTC 策略 `user_data/btc_dynamic_sell` 为蓝本参数化而来：**策略代码完全通用，币种只由配置决定**。
当前已导出 ETH / SOL / BNB 三个币种的模型与本地生产配置，后续切换或新增币种只需改 `ds_*` 配置（或复制一份配置）。

核心规则与 BTC 一致：TA-Lib 74 列 + 资金费 17 列 + 恐慌贪婪 21 列 = 112 特征；LightGBM 对 LABEL0 打分；
T 日收盘出信号、T+1 开盘入场；1x 单边单仓；动态止损（MA6 与 ±4% 初始、2% 棘轮、1% 跟踪）；
趋势过滤 `trend=(ret20+ret30)/2`；`score >= threshold`。

---

## 1. 交付文件

| 路径 | 说明 |
|---|---|
| `user_data/strategies/OtherDynamicSell.py` | 通用策略主体（不含 BTC 硬编码；币种/模型/路径/杠杆全部取 `ds_*` 配置） |
| `user_data/other_dynamic_sell/__init__.py` | 包说明 |
| `user_data/other_dynamic_sell/features.py` | 112 列特征（与 qlib 逐值一致，币种无关） |
| `user_data/other_dynamic_sell/models.py` | 模型加载、LF 规范化 sha256 校验、`entry_for(scheme, fold)` 备选折选择 |
| `user_data/other_dynamic_sell/exits.py` | qlib base 动态止损重放（批量/实盘补放共用） |
| `user_data/other_dynamic_sell/entry_gate.py` | 入场闸门判定 |
| `user_data/other_dynamic_sell/alerting.py` | 飞书 + 邮箱告警与连通性/鉴权/交易错误监控（`ds_alert` 配置段） |
| `user_data/other_dynamic_sell/live_data.py` | 按 symbol 的资金费率/恐慌贪婪增量刷新（到期才请求、文件锁、原子替换） |
| `user_data/other_dynamic_sell/_linux_common.sh` | Linux 启动公共逻辑（`DS_COIN` 切换币种，对应 `config_other_dynamic_1d_<coin>_live.json`） |
| `user_data/other_dynamic_sell/*.bat` | Windows 本机启动：`start_live.bat` / `start_dryrun.bat` / `update_live_data.bat` / `menu.bat` / `_run_coin.bat`（启动时选币种，只启动所选币种）；根目录 `start_other_dynamic_sell.bat` 为快捷入口 |
| `user_data/other_dynamic_sell/services.sh` | Linux 按币种启停 systemd（`start eth` 只启动 eth，支持 `stop`/`restart`/`status`/`all`） |
| `user_data/other_dynamic_sell/start_live.sh` / `start_dryrun.sh` / `start_webserver.sh` / `update_live_data.sh` / `install_linux.sh` | Linux 启动、dry-run、WebServer、数据更新、环境安装 |
| `user_data/other_dynamic_sell/systemd/` | `freqtrade-other-dynamic@.service`（`@eth`/`@sol`/`@bnb`）、`freqtrade-other-dynamic-data@.service` + `.timer`（每日 00:10 UTC） |
| `user_data/other_dynamic_sell/README.md` | 本文件 |
| `user_data/other_dynamic_sell/LINUX_DEPLOY.md` | Linux 服务器部署步骤 |
| `user_data/models/other_dynamic_sell_eth/` | ETH 模型：`quarter_v6/2026-Q4`（live，buffer10，long 38 / short 36 特征）+ `annual/2026`（旧备选） |
| `user_data/models/other_dynamic_sell_sol/` | SOL 模型：`quarter_v6/2026-Q4`（live，buffer10，long 38 / short 37 特征）+ `annual/2026`（旧备选） |
| `user_data/models/other_dynamic_sell_bnb/` | BNB 模型：`annual/2026`（live，buffer10，long 37 / short 38 特征）；旧 `month/2026-12` 已废弃（模型文件保留，不再出现在 registry） |
| `scripts/other_dynamic_sell/export_qlib_models.py` | 从 qlib `.qlib/other/<coin>/freqtrade_export` 导出模型并生成 `registry.json` |
| `scripts/other_dynamic_sell/build_qlib_alignment_data.py` | 用 qlib ETH/BNB/SOL 同源 OHLCV/资金费构造合成永续对齐数据（逐笔验证） |
| `scripts/import_qlib_buf10_models.py` | 导入 2026-12-28 qlib buffer10 推荐模型（4 币）并更新 registry.live（校验 files_sha256） |
| `scripts/other_dynamic_sell/update_aux_data.py` | 拉取资金费/恐慌贪婪（`--full` 忽略已有 CSV 全量重拉，资金费从 2019-09-01 起） |
| `scripts/other_dynamic_sell/update_live_data.py` | 更新辅助数据 + `download-data`（1d/1h futures/mark + 1h funding） |
| `scripts/other_dynamic_sell/live_data_daemon.py` | 辅助数据守护（`--once` 或常驻） |
| `scripts/other_dynamic_sell/prepare_runtime_config.py` | 生成运行时配置（权限 600，可覆盖代理/端口/监听地址/DB） |
| `scripts/other_dynamic_sell/launcher.py` | Windows `.bat` 调用的本机启动器：自动发现币种配置、交互菜单/命令行选择、端口占用跳过、单币种当前窗口/多币种独立窗口 |

**不入 Git（本地/部署自行准备）**：
- `user_data/config_other_dynamic_1d_{eth,sol,bnb}_live.json`（含交易所密钥/邮箱授权码/飞书 webhook/API 口令，`.gitignore` 的 `user_data/*` 忽略；部署时 `scp` 复制并 `chmod 600`）；
- `user_data/config_other_dynamic_1d_eth_backtest_real.json`、`user_data/.tmp_eth_annual_backtest.json`（本地回测配置）；
- `user_data/data_other_live/{eth,sol,bnb}/funding_rate_*.csv`、`fear_greed_index.csv`（可由脚本重拉）；
- `user_data/data/binance/futures/` 行情数据、`logs/`、`user_data/backtest_results/`、SQLite DB、运行状态文件。

---

## 2. 币种与配置规则（`ds_*`）

常用键（以 `config_other_dynamic_1d_eth_live.json` 为例）：

| 键 | 示例/默认 | 说明 |
|---|---|---|
| `ds_coin` | `eth` | 币种标识（日志、默认路径、bot 区分） |
| `ds_symbol` | `ETHUSDT` | 资金费/数据文件名用，默认 `<COIN>USDT` |
| `ds_model_root` | `user_data/models/other_dynamic_sell_eth` | 模型根目录（必须含 `registry.json`） |
| `ds_scheme` / `ds_fold` | 留空/留空 | 留空用 `registry.live`；填写可切换到 `registry.schemes` 里任意方案/折，如 `annual` + `2026` |
| `ds_model_mode` | `live` | `live` 固定 registry；`rolling` 按日期选折（本仓库当前只导出 2026 折，实盘请用 `live`） |
| `ds_leverage` | `1.0` | 策略 `leverage()` 返回 `max(1.0, min(max_leverage, ds_leverage))`，默认 1 倍 |
| `ds_funding_csv` / `ds_fear_greed_csv` | `user_data/data_other_live/<coin>/funding_rate_<SYMBOL>.csv` 等 | 辅助数据路径（可显式覆盖） |
| `ds_alignment_mode` | `false` | **仅回测可 `true`**（exit=limit + `custom_exit_price` 精确止损价）；live/dry-run 为 true 会直接报错拒绝启动 |
| `ds_entry_gate*` / `ds_reentry_*` | `true` / 2h / 2% / 30min / 1 次 | 入场闸门参数 |
| `ds_max_funding_age_hours` / `ds_max_fg_age_days` | `24` / `2` | 辅助数据过期阈值（过期 fail-closed 禁止新入场） |
| `ds_auto_update` / `ds_update_interval_sec` | `true` / `900` | 策略内辅助数据自动刷新线程 |
| `ds_alert` | 同 BTC `btc_alert` | 飞书 + 阿里云邮箱（收件人 `cpaqyx@gmail.com`）、监控与重复提醒参数 |
| `ds_sleeve_enabled` | `false` | 按币种独立滚仓开关（live/dry-run 生效；回测忽略）；开启后每币种使用 `user_data/data_other_live/<coin>/sleeve.json` |
| `ds_sleeve_floor` / `ds_sleeve_cap_mult` | `20` / `1.5` | 滚仓下限（低于暂停开仓）与上限倍数（初始 `stake_amount` × 1.5，盈利超出转入 `reserve`） |
| `ds_sleeve_file` | 默认数据目录下 `sleeve.json` | 可显式覆盖账本路径 |

三币 `registry.live`（2026-12-28 buffer10 推荐）：`eth` = `quarter_v6/2026-Q4`；`sol` = `quarter_v6/2026-Q4`；`bnb` = `annual/2026`。
- buffer10 测试窗口：ETH/SOL `quarter_v6` 为 `2026-10-11 ~ 2026-12-31`；BNB `annual` 为 `2026-01-11 ~ 2026-12-31`；
- 模型有效期均到 **2026-12-31**；ETH/SOL 的 `annual/2026` 仍作为旧备选仅保留参考，不参与实盘。

模型校验策略：
- **过期**（当前日期超过 `test_end`）：仅日志 + 每日飞书/邮件告警（`model_expired`），**不拦截新入场**，策略照常运行；
- **损坏/不完整**（加载失败、sha256 不符、特征列不一致、`ds_scheme/ds_fold` 不存在）：告警并禁止新入场（`model_invalid`），持仓止损继续管理；
- 数据过期/关键特征 NaN：告警并禁止新入场（`data_stale`），数据恢复自动解除。

---

## 3. 快速开始

```powershell
# 导出/更新三币模型（源 qlib 仓库存在 .qlib/other/<coin>/freqtrade_export）
.venv\Scripts\python.exe scripts\other_dynamic_sell\export_qlib_models.py --qlib-root E:\git\qlib --out user_data\models

# 重拉某币种辅助数据（--full 忽略已有 CSV 全量重拉）
.venv\Scripts\python.exe scripts\other_dynamic_sell\update_aux_data.py --config user_data\config_other_dynamic_1d_eth_live.json --full

# dry-run（强制模拟盘；Linux 用 start_dryrun.sh）
.venv\Scripts\python.exe -m freqtrade trade --config user_data\config_other_dynamic_1d_eth_live.json --strategy OtherDynamicSell --dry-run
```

> 配置文件不入库：克隆后用 `scp` 从本机复制 `config_other_dynamic_1d_{eth,sol,bnb}_live.json` 到服务器
> `user_data/` 并 `chmod 600`；两个文件都不提交 GitHub。

Linux 实盘（systemd 按币种实例化）：

```bash
cd /opt/git/freqtrade
bash user_data/other_dynamic_sell/install_linux.sh
sudo systemctl enable --now freqtrade-other-dynamic@eth.service   # 或 @sol / @bnb，端口分别 8087/8088/8089
sudo systemctl enable --now freqtrade-other-dynamic-data@eth.timer
```

详见 `user_data/other_dynamic_sell/LINUX_DEPLOY.md`。

### 3.1 Windows 本机启动（.bat，按需选择币种）

本机（仓库根目录 `E://git//freqtrade`）可用 `.bat` 启动，每次启动都可选择币种，**未选择的币种不会启动**：

| 文件 | 用途 |
|---|---|
| `start_other_dynamic_sell.bat`（根目录） | 快捷入口：先选操作（实盘 / 模拟盘 / 更新数据），再选币种 |
| `user_data/other_dynamic_sell/start_live.bat` | 直接进入实盘币种选择；也可 `start_live.bat eth` 免菜单只启动 ETH |
| `user_data/other_dynamic_sell/start_dryrun.bat` | 模拟盘：`--dry-run` + 独立数据库 `tradesv3_other_dynamic_<coin>_dryrun.sqlite`（状态 `live_state_dryrun.json`），不影响实盘 DB/状态 |
| `user_data/other_dynamic_sell/update_live_data.bat` | 更新所选币种的资金费/恐慌贪婪/币安永续行情（加 `--full` 全量重拉资金费） |
| `user_data/other_dynamic_sell/menu.bat` | 同根目录菜单入口 |

币种菜单（自动发现 `user_data/config_other_dynamic_1d_*_live.json`，示例为三币；新增币种会自动列在“全部”之前、序号顺延）：

```text
  1) ETH  端口 8087    模型 quarter_v6/2026-Q4
  2) SOL  端口 8088    模型 quarter_v6/2026-Q4
  3) BNB  端口 8089    模型 annual/2026
  4) 全部（ETH, SOL, BNB）
  0) 退出（不启动任何币种）
输入编号或币种（可多选，如 1 3 或 eth,sol；回车退出）:
```

- **只启动 ETH**：菜单输入 `1`（或命令行 `start_live.bat eth`）；直接回车 / 选 `0` 不启动任何币种。
- **多币种**：输入 `1 3` / `eth,bnb` / `all`（或菜单里最后一个“全部”序号）；每个币种在独立窗口运行（单币种在当前窗口运行），各自独立配置/DB/端口。
- **防重复**：启动前检查配置中的 API 端口，已被占用（该币种已有实盘或模拟盘实例在运行）则跳过并提示，不会重复下单；所选币种全部被占用时返回码 `1`。
- **新增币种**：准备好 `config_other_dynamic_1d_<coin>_live.json` 与 `models/other_dynamic_sell_<coin>/registry.json` 后会自动出现在菜单中，无需修改脚本。
- 实盘窗口 `Ctrl+C` 停止；`start_live.bat` 等要求仓库根目录已有 `.venv`（与 BTC 本机环境相同）。
- Linux 服务器按币种启停：`sudo bash user_data/other_dynamic_sell/services.sh start eth` 只启动 eth（`stop`/`restart`/`status`，支持多币种与 `all`）；`systemctl` 也不会自动启动未 enable 的其他币种。

---

## 4. 真实 ETH 永续数据回测 vs qlib 报告

配置：`user_data/config_other_dynamic_1d_eth_backtest_real.json`
（`ds_alignment_mode=true`、`fee=0.00035`、`ds_model_mode=live`、`ds_scheme=quarter_v6`、`ds_fold=2026-Q4`；
真实 `ETH/USDT:USDT` 1d 永续 + 1h mark + 1h funding，数据来自 Binance，本地 `user_data/data/binance/futures/`）。

> 注意：**回测必须 `ds_alignment_mode=true`**（与 BTC `config_btc_dynamic_1d_backtest_real.json` 一致）。
> 若误设为 `false`，`order_types.exit=market` 且 `custom_exit_price` 不生效，freqtrade 会在触发止损的 K 线上按
> 下一根开盘价成交（且 `custom_exit` 判定用到整根 K 线高低点），结果严重虚高（见 4.4）。
> 另外 freqtrade 计算资金费需要 **1h mark** 数据；只有 1d mark 时 `mark+fuding` 合并为空，资金费会静默按 0 计。

命令：

```bash
# Q4 折（同折同模型：quarter_v6 / 2026-Q4，2026-10-01 ~ 2026-12-09）
.venv/Scripts/python.exe -m freqtrade backtesting \
  --config user_data/config_other_dynamic_1d_eth_backtest_real.json --strategy OtherDynamicSell \
  --timerange 20261001-20261210 --cache none --export trades

# annual/2026（ds_scheme=annual, ds_fold=2026，2026-01-01 ~ 2026-12-09）
.venv/Scripts/python.exe -m freqtrade backtesting \
  --config user_data/.tmp_eth_annual_backtest.json --strategy OtherDynamicSell \
  --timerange 20260101-20261210 --cache none --export trades
```

### 4.1 结果对比（同折同模型）

| 口径 | 折/区间 | 笔数 | 胜率 | 最大回撤 | 收益率（复利） | 备注 |
|---|---|---:|---:|---:|---:|---|
| qlib 报告 | `quarter_v6` / 2026-Q4（10-01~12-09） | 14 | 71.4% | — | **+44.96%** | 现货 OHLCV + qlib 资金费 |
| freqtrade 真实永续 | `quarter_v6` / Q4（10-01~12-10） | 14 | 64.3% | 6.25% | **+40.92%** | 含资金费净 +0.26%，含 qlib 10-08 前持仓边界差异 |
| qlib 报告 | `annual` / 2026（01-01~12-09） | 74 | 63.5% | — | **+160.65%** | 同上 |
| freqtrade 真实永续 | `annual` / 2026（01-01~12-10） | 65 | 63.1% | 34.75% | **+52.04%** | 资金费净拖累 -1.00% |

Q4 折逐笔对齐：14 笔中 10 笔入场日期与方向完全一致（10-08、10-14、10-21、11-04、11-05、11-10、11-23、11-24、11-30、12-02），
匹配交易单笔收益差平均约 -0.03%（来自永续/现货 OHLC 造成的 MA6 止损价细微差异、手续费口径 `0.00035×2` vs `0.0002+0.0005`、
资金费计价基准 mark vs entry）。其余差异为 4 对日期错位：qlib 10-26 / 11-13 / 11-16 / 11-20 vs freqtrade 10-29 / 11-12 / 11-19（少一笔 16 日）；
10-02 多的一笔多单是边界差异：qlib 在 10-01 时仍持有 Q3 折 09-29 入场的多单（10-07 止损），10-08 才开始 Q4 交易，
而 freqtrade 从 10-01 起就用 Q4 折模型，于是 10-02 入场。

### 4.2 差异原因（数据源差异，不是策略逻辑错误）

1. **现货 vs 永续 OHLC 基差极小但足以扭转“临界触发”**：2021~2026 永续相对 qlib 现货日收盘基差中位数约 -0.04%，
   Q4 2026 日均约 -0.05%、最大 0.3% 级别；但动态止损是路径依赖 + 阈值判定，高低点差 0.05% 就会改变触发日。
2. **年度折最典型例子（2026-01-28 空单）**：qlib 现货 01-31 收盘 2451.95 → 02-01 止损价 `2451.95×1.01=2476.47`，
   02-01 现货最高 2475.98 **未触及**，持仓到 02-02 以 2292.85 止损（+24.17%）；
   永续 01-31 收盘 2450.38 → 02-01 止损价 2474.88，02-01 永续最高 2474.98 **刚好触及**，02-01 止损（+18.13%）。
   一步触发差异后路径分叉：freqtrade 随后 02-06 追空并在 03-16 止损（-21.28%），后续交易序列大面积偏移，
   最终 65 笔 vs 74 笔、+52.04% vs +160.65%（匹配的 59 笔平均差仅 -0.03%）。这是单次临界触发经复利放大的结果。
3. **实盘适用性**：真实永续数据回测更贴近实盘成交价格与资金费，但结果对路径极敏感，不能期待复现 qlib 现货报告的数字；
   若要对齐 qlib 数值应使用 qlib 同源合成数据（`ds_alignment_mode=true` + 同源 OHLC/资金费）。

### 4.3 全区间（2021~2026 滚动）为什么不能直接对比

qlib 报告 `quarter_v6` 全区间 518 笔（+3086.84%、年化 79.05%、夏普 1.308、最大回撤 -49.76%）是**滚动重训**结果：
每个季度折用该折独立训练的模型。本仓库只导出了各方案最新折（2026 折）用于实盘；若用 live 的 `2026-Q4` 模型跑 2022~2026，
属于**样本内回测（模型训练截止 2026-09-30）**，不具可比性也不代表实盘绩效，因此不提供全区间数字。
若需要全区间对齐，需从 qlib 导出全部历史折模型并实现按日期滚动选折（`ds_model_mode=rolling` 已支持按 `registry.schemes` 折日期匹配，当前 registry 只有 2026 折）。

### 4.4 已修正的两个回测数据问题

1. 首次真实永续回测误用 `ds_alignment_mode=false`：Q4 显示 14 笔 +86.33%、全区间 307 笔 +7.69e8%（严重失真），
   原因是 exit=market 时 `custom_exit_price` 被跳过，触发日按开盘价成交；改为 `true` 后 Q4 为 14 笔 +40.92%。
2. ETH 初始只下载了 1d mark（无 1h mark），资金费合并为空导致 `funding_fees=0`；已补下载 1h mark（2021-01-01~2026-12-20，52286 根），
   并将 `scripts/other_dynamic_sell/update_live_data.py` 的 `--timeframes` 改为 `1d 1h`（与 BTC 一致）。修正后 Q4 资金费净 +0.26%，annual 2026 资金费净 -1.00%。

---

## 5. 实盘 / dry-run 说明

- 配置：`user_data/config_other_dynamic_1d_{eth,sol,bnb}_live.json`（本地生成、不入库；`dry_run=false`、`ds_entry_gate=true`、`ds_alert` 同 BTC）。当前建议按 $285 权益分配：BTC 105、ETH 70、BNB 40（均为 5x 杠杆、`tradable_balance_ratio=1.0`、开启独立滚仓 sleeve），合计保证金占用 215 USDT（约 75%），保留约 70 USDT 手续费/资金费/止损缓冲；若账户权益变化，按上述比例或改 `sleeve.json` 调整。
  - API 端口：`eth` 8087、`sol` 8088、`bnb` 8089，均监听 `0.0.0.0`，登录账号见配置 `api_server.username/password`（独立强口令）。
  - 三个策略共用同一 Binance API key/邮箱/飞书（`bot_name` 分别 `other_dynamic_sell_<coin>_live`，告警标题带币种区分）；同账户多币种同时实盘的保证金/持仓会共享账户权益，上线前请按资金规模评估。
- 代理：配置内置 `http://127.0.0.1:7890`；Linux 启动可用 `DS_PROXY=http://ip:port` 或 `DS_PROXY=none` 覆盖（写入运行时配置，不改仓库文件）。
- 单实例锁：`start_live.sh` 使用 `flock logs/ds_binance_${COIN}_live.lock`，防止同一币种重复启动共享 DB；Windows `.bat` 通过 `launcher.py` 检查 API 端口占用并跳过已运行的币种。
- 辅助数据：默认 `user_data/data_other_live/<coin>/funding_rate_<SYMBOL>.csv`、`fear_greed_index.csv`；
  `start_live.sh` 启动前执行一次 `live_data_daemon.py --once`；策略进程内每 900s 检查，资金费到期（最后记录+8h+10min）、恐慌贪婪到期（次日 00:10 UTC）才请求；
  缺 CSV 或 `--full` 时全量重拉（资金费从 2019-09-01 起）。
  手动全量：`.venv/Scripts/python.exe scripts/other_dynamic_sell/update_aux_data.py --config user_data/config_other_dynamic_1d_eth_live.json --full`。
- 日志（北京时间戳、前缀可 grep）：`logs/ds_binance_<coin>_live_stdout.log` / `..._stderr.log`（systemd），
  `logs/ds_binance_<coin>_live_data.log`（辅助数据），`logs/ds_binance_<coin>_data_update.log`（timer）；
  策略输出 `[DATA]`、`[SIGNAL]`、`[GATE]`、`[ACCOUNT]`、`[TRADE]`、`[MODEL]`、`[EXIT]`、`[ALERT]`。
- 状态文件：入场闸门状态 `ds_live_state_file`（默认与 `ds_coin` 相关），DB `tradesv3_other_dynamic_<coin>_live.sqlite`。
- **按币种独立滚仓（sleeve）**：开启 `ds_sleeve_enabled=true` 后，开仓保证金由账本 `user_data/data_other_live/<coin>/sleeve.json` 的 `balance` 决定（不再固定 `stake_amount`，`stake_amount` 仅作首次建账的初始值）；平仓后净盈亏（含手续费/资金费）自动滚入 `balance`，超过 `cap` 的部分转入 `reserve`（仅记账，资金仍在合约账户作缓冲），低于 `floor` 暂停该币种开仓并告警日志。日志前缀 `[SLEEVE]`。
  - **手动加资/减资**：直接编辑对应 `sleeve.json` 的 `balance`（例如加 50 就改为当前值 +50；若超过原 `cap`，同步把 `cap` 改大）。保存后下一次开仓读取生效，无需重启；请保持 JSON 合法，文件损坏时策略会 fail-closed 拒绝开仓而不会覆盖重建。`last_trade_id`/`reserve` 由程序维护，请勿手改；不要删除文件（删除后按 `stake_amount` 重新建账，会丢失滚仓累积）。
  - 三个币种当前建议初始账本：BTC 105 / ETH 70 / BNB 40（5x），合计 215，账户 285 留 70 缓冲；账本字段示例：`balance=70, floor=20, cap=105`（ETH）。
- BTC 策略（`BtcDynamicSell`）对应配置键为 `btc_sleeve_enabled` / `btc_sleeve_floor` / `btc_sleeve_cap_mult`，账本在 `user_data/data_btc_live/sleeve.json`。
- 模型过期只告警不拦截（`model_expired`），建议年底前后导出 2027 折并更新 `registry.live`（或配置 `ds_scheme/ds_fold` 切到备选折）。

## 关键事件日志（按币种独立文件）

- 目录：统一存放于 `logs/dynamic_sell/`；文件名为 `ds_{交易所}_{coin}_{live|dryrun}.log`（如 `logs/dynamic_sell/ds_binance_eth_live.log`、`ds_binance_bnb_live.log`、`ds_binance_sol_live.log`；BTC 为 `ds_binance_btc_live.log`；HTX 为 `ds_htx_<coin>_live.log`，Bitget 为 `ds_bitget_<coin>_live.log`；服务器路径 `/opt/git/freqtrade/logs/dynamic_sell/`）；写入时加文件锁；每条同时以 `[KEY]` 前缀输出到普通日志（站点可见）。
- 单文件：始终追加到 `ds_<exchange>_<coin>_live.log`，不再按天拆分为日期文件。
- 记录内容：
  - `[建仓]` / `[建仓·止损]` / `[建仓·依据]`：建仓时间、交易对、方向、杠杆、保证金、名义金额、数量、成交价、手续费、初始止损价、止损价格偏离%、止损保证金亏损%、信号日/模型/多空 score 与门槛/趋势过滤/入场闸门/今日开盘/滚仓账本等依据；
  - `[调整止损]`：调整时间、交易对、触发参照日线、当前价、当前浮盈%与金额、调整前后止损价；
  - `[平仓]`：平仓时间、交易对、方向、盈亏%（亏损为负）、盈亏金额、成交价、原因与平仓依据、最近止损价及滑点；
  - `[非正常平仓]`：交易所侧平仓（人工手动平仓或爆仓/强平）等非策略原因，只记一次，并注明本地 sqlite 已由 freqtrade 自动对账同步；
  - `[异常]`：网络/接口/模型/数据/策略/数据库/其他异常，同一类别北京时间当日只记录一次（跨进程、跨重启）；
  - `[未建仓]`：闸门放弃/拒绝、数据质量或模型校验未通过等原因，同类原因当日只记录一次。
- 止损只在 UTC 日线收盘后按收盘价更新，因此 `[调整止损]` 通常出现在每日数据刷新（北京时间 08:10 左右）后的首轮判断；盘中不会移动止损价。
- 状态文件：各币 `user_data/data_other_live/<coin>/keylog_state.json`（BTC 为 `user_data/data_btc_live/keylog_state.json`）；当日去重状态 `logs/dynamic_sell/ds_<exchange>_<coin>_live.log.state.json`（按币种独立）；dry-run 行带 `[模拟]` 标记。可用配置 `ds_keylog_enabled`（BTC 为 `btc_keylog_enabled`）关闭。

## 6. 风险提示

1. 模型为 2026 折静态模型，有效期至 2026-12-31，跨年后仅告警不拦截；请及时重训/导出新折。
2. 实盘用永续数据、回测/训练用现货数据，存在基差与插针差异；真实永续回测与 qlib 报告收益可能相差很大（见第 4 节），属路径依赖差异。
3. 交易所实际手续费/资金费与回测 `fee=0.00035` 不同，实盘以账户实际费率为准；固定 `stake_amount` 时多币种共享可用余额，`stake_amount=unlimited` + `tradable_balance_ratio=0.99` 则先触发信号的实例占用约 99% 可用余额，受交易所持仓上限约束。
4. 配置文件含密钥，不入 Git；仓库为 public 时请勿把配置/数据/日志提交，泄露后及时轮换密钥与口令。
5. 三币 live 配置均设置 `fiat_display_currency: ""`（USDT 显示，不访问 CoinGecko 做 USD 换算）；若改回 `USD` 且服务器无法访问 CoinGecko，freqUI/API 轮询会长时间重试并占用 SQLite 连接，触发连接池耗尽导致主进程退出（连接池已调为 20+40/60s）。
