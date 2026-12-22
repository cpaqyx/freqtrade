# Freqtrade Git 工具

本目录包含 freqtrade 项目专用的 Git 同步和策略更新工具。

## ⚠️ 重要说明

**这些脚本仅用于 freqtrade 项目！**

- 必须在 `/opt/git/freqtrade` 项目根目录下执行
- 脚本会自动检查项目标识，防止在其他项目中误用

## 脚本列表

### 1. git-sync.sh - Git 同步工具

自动提交、拉取、推送代码到 GitHub。

**用法：**

```bash
# 在项目根目录执行
cd /opt/git/freqtrade

# 完整同步（提交+拉取+推送）
./scripts/git-sync.sh

# 带提交信息
./scripts/git-sync.sh "你的提交信息"

# 仅推送
./scripts/git-sync.sh --push-only

# 仅拉取
./scripts/git-sync.sh --pull-only
```

### 2. strategy-pull.sh - 策略更新工具

拉取策略仓库的最新代码。

**用法：**

```bash
# 在项目根目录执行
cd /opt/git/freqtrade

# 拉取最新代码
./scripts/strategy-pull.sh

# 指定分支
./scripts/strategy-pull.sh --branch=main
```

## 功能特性

- ✅ 自动检测并设置代理（127.0.0.1:7890）
- ✅ 网络重试机制（最多3次）
- ✅ 项目标识检查（防止误用）
- ✅ 彩色日志输出
- ✅ 智能提交信息生成

## 示例

### 提交新策略

```bash
cd /opt/git/freqtrade
./scripts/git-sync.sh "新增策略：HighRateSowingSL"
```

### 获取最新策略

```bash
cd /opt/git/freqtrade
./scripts/strategy-pull.sh
```

## 注意事项

1. 必须在 `/opt/git/freqtrade` 根目录执行
2. 如果在其他目录执行，脚本会报错退出
3. 网络失败会自动重试，最多3次
4. 存在冲突时需要手动解决

---

## 实盘健康检查脚本（check_live_health.sh）

只读检查当前 10 个实盘策略（Binance BTC/ETH/BNB/SOL、HTX BTC/ETH/SOL、Bitget BTC/ETH/SOL；后续新增 live 配置会自动纳入），不修改配置、不重启服务、不下单。

逐个策略检查：配置/权限、systemd 服务（active/enabled/PID/运行时长/重启次数/重复进程）、本地 API ping 与心跳、主日志更新与近期 ERROR（区分网络波动/鉴权/其他）、数据定时器与上次更新结果、SQLite 持仓与平仓、关键事件日志异常、模型有效期、磁盘空间。

### 用法

```bash
cd /opt/git/freqtrade

# 检查全部策略（非 root 会自动 sudo）
bash scripts/check_live_health.sh

# 只检查某个交易所或币种
bash scripts/check_live_health.sh bitget
bash scripts/check_live_health.sh binance:eth

# 调整日志错误统计窗口（默认近 60 分钟）或关闭颜色
bash scripts/check_live_health.sh --window 30 --no-color
```

### 输出与退出码

- 每个策略单独输出 `[ 正常 ]` / `[ 警告 ]` / `[ 异常 ]`，异常时列出具体原因；末尾给出汇总和异常/警告明细。
- 退出码：`0` 全部正常，`1` 存在警告（核心进程仍运行），`2` 存在异常或参数/环境错误。
- 脚本为只读操作，可反复手动执行。

---

## 关键事件日志目录与迁移（migrate_keylogs.sh）

关键事件日志统一存放到 `logs/dynamic_sell/`，文件名规则为 `{交易所}_{coin}_{live|dryrun}.log`：

- Binance：`logs/dynamic_sell/binance_{btc,eth,bnb,sol}_{live|dryrun}.log`
- HTX：`logs/dynamic_sell/htx_{btc,eth,sol}_{live|dryrun}.log`
- Bitget：`logs/dynamic_sell/bitget_{btc,eth,sol}_{live|dryrun}.log`
- 轮转文件 `<name>.YYYY-MM-DD.log` 与当日去重状态 `<name>.log.state.json` 同目录；`*.log.lock` 自动重建；普通 stdout/stderr 日志仍在 `logs/`。

迁移旧日志（旧路径 `logs/key_<coin>_live.log` → `binance_<coin>_live.log`，`logs/htx_*.log` / `logs/bitget_*.log` → 仅移动目录）：

```bash
cd /opt/git/freqtrade

# 1) 停止全部策略服务与数据定时器
sudo bash scripts/dynamic_sell_stop_all.sh

# 2) 预览迁移（不修改文件）
sudo bash scripts/migrate_keylogs.sh --dry-run

# 3) 执行迁移
sudo bash scripts/migrate_keylogs.sh

# 4) 启动全部策略
sudo bash scripts/dynamic_sell_start_all.sh

# 5) 健康检查
bash scripts/check_live_health.sh --no-color
```

说明：

- 迁移脚本默认检测到任一实盘服务仍 active 会拒绝执行（`--force` 可跳过，不推荐）；可重复执行（幂等）。
- 目标同名文件已存在时：内容一致则清理旧文件；内容不同则保留两份并报错（退出码 `2`），不覆盖。
- 不迁移 `user_data/data_*_live/<coin>/keylog_state.json`（止损价/已平仓记录等状态文件，与日志目录无关）。

---

## 全部策略停止 / 启动（dynamic_sell_stop_all.sh / dynamic_sell_start_all.sh）

按仓库中实际存在的 live 配置自动发现当前 10 个策略服务与对应每日数据定时器（Binance BTC + ETH/BNB/SOL、HTX BTC/ETH/SOL、Bitget BTC/ETH/SOL；后续新增 live 配置会自动纳入）。

### dynamic_sell_stop_all.sh

```bash
# 停止全部策略服务 + 数据定时器（保留开机自启状态，不平仓）
sudo bash scripts/dynamic_sell_stop_all.sh
```

- 先停数据定时器，再停策略服务；校验每个单元是否已变为 `inactive`；残留 `freqtrade trade` 进程会列出提示。
- 等待单个服务停止的秒数默认 45，可用 `--wait 60` 或环境变量 `DS_STOP_WAIT_SECS=60` 调整。
- 退出码：`0` 全部已停止，`1` 有服务未停止/停止失败，`2` 参数或环境错误。

### dynamic_sell_start_all.sh

```bash
# 启动全部策略服务 + 数据定时器，并探测本地 API /api/v1/ping
sudo bash scripts/dynamic_sell_start_all.sh
```

- 先 `systemctl enable`（保持开机自启）并启动数据定时器，再逐个启动策略服务；随后等待每个服务 `active` 且本地 API `ping` 成功。
- 等待就绪秒数默认 90（启动前会预刷新辅助数据），可用 `--wait 120` 或环境变量 `DS_START_WAIT_SECS=120` 调整。
- 输出每个策略的 PID 与 API 端口探测结果；退出码：`0` 全部 active 且 API 正常，`1` 有服务未 active 或 API 探测失败，`2` 参数或环境错误。
