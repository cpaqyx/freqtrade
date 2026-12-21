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
