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

## 日志统一命名（scripts/migrate_logs_ds_prefix.sh）

所有 10 个策略相关的日志/锁/状态文件统一命名为 `ds_{交易所}_{币种}_xxxx`（交易所/币种小写）：

- 关键事件日志（目录仍为 `logs/dynamic_sell/`，目录名不变）：
  - Binance：`logs/dynamic_sell/ds_binance_{btc,eth,bnb,sol}_{live|dryrun}.log`
  - HTX：`logs/dynamic_sell/ds_htx_{btc,eth,sol}_{live|dryrun}.log`
  - Bitget：`logs/dynamic_sell/ds_bitget_{btc,eth,sol}_{live|dryrun}.log`
  - 关键日志现为单文件写入：不再按天生成日期归档；旧日期归档由 `merge_ds_logs.sh` 合并回主文件。去重状态 `ds_<ex>_<coin>_<live|dryrun>.log.state.json`、文件锁 `ds_<ex>_<coin>_<live|dryrun>.log.lock` 同目录。
- 普通日志/锁/辅助数据（`logs/` 根目录）：
  - `ds_binance_btc_live_stdout.log` / `ds_binance_btc_live_stderr.log`、`ds_binance_btc_live_data.log`、`ds_binance_btc_data_update.log`、`ds_binance_btc_live.lock`
  - `ds_binance_{eth,bnb,sol}_{live_stdout,live_stderr,live_data,data_update}.log`、`ds_binance_<coin>_live.lock`
  - `ds_{htx,bitget}_{btc,eth,sol}_{live_stdout,live_stderr,live_data,data_update}.log`、`ds_{htx,bitget}_<coin>_live.lock`

迁移旧命名（`logs/` 与 `logs/dynamic_sell/` 下 10 策略相关文件，含轮转/state/lock，不改文件内容）：

```bash
cd /opt/git/freqtrade

# 1) 停止全部策略服务与数据定时器
sudo bash scripts/dynamic_sell_stop_all.sh

# 2) 预览迁移（不修改文件）
sudo bash scripts/migrate_logs_ds_prefix.sh --dry-run

# 3) 执行迁移
sudo bash scripts/migrate_logs_ds_prefix.sh

# 4) 安装新的 systemd 单元并重载（stdout/stderr 路径已改为 ds_*）
cp user_data/btc_dynamic_sell/systemd/freqtrade-btc-* /etc/systemd/system/
cp user_data/other_dynamic_sell/systemd/freqtrade-other-dynamic* /etc/systemd/system/
cp user_data/htx_dynamic_sell/systemd/freqtrade-htx-dynamic* /etc/systemd/system/
cp user_data/bitget_dynamic_sell/systemd/freqtrade-bitget-dynamic* /etc/systemd/system/
systemctl daemon-reload

# 5) 启动全部策略
sudo bash scripts/dynamic_sell_start_all.sh

# 6) 健康检查
bash scripts/check_live_health.sh --no-color
```

说明：

- 迁移脚本默认检测到任一策略服务或数据定时器仍 active 会拒绝执行（`--force` 可跳过，不推荐）；可重复执行（幂等）。
- 目标同名文件已存在时保留新旧两份并报错（退出码 `2`），不覆盖、不合并。
- 仅处理上述 10 个策略相关文件；`webserver_*`、下载日志、脚本/备份等无关文件不动。
- `scripts/migrate_keylogs.sh` 为历史迁移脚本（旧 `logs/key_<coin>_*` 到 `logs/dynamic_sell/`），已完成使命，保留备查。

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

---

## 日志合并与每日累加（merge_ds_logs.sh / rotate_logs_ds.sh + systemd timer）

### 1. 关键事件日志（logs/dynamic_sell/）

- 每个策略只写一个文件：`logs/dynamic_sell/ds_<exchange>_<coin>_{live|dryrun}.log`；
- 不再按天拆分为 `.YYYY-MM-DD.log`（不再保留 90 天清理逻辑），后续追加到同一文件；
- 旧的日期归档由 `merge_ds_logs.sh` 按日期顺序合并回主文件并删除。

### 2. 普通日志（logs/ 顶层）

处理对象（仅这 4 类）：

- `logs/ds_<exchange>_<coin>_live_stdout.log`
- `logs/ds_<exchange>_<coin>_live_stderr.log`
- `logs/ds_<exchange>_<coin>_data_update.log`
- `logs/ds_<exchange>_<coin>_live_data.log`

- 当前文件只保存当天内容；
- 每天北京时间 00:00:05，`rotate_logs_ds.sh` 把当前文件内容追加到 `<原名去掉 .log>.his.log` 尾部，再清空当前文件（copytruncate，不重启服务）；
- 例如 `ds_binance_bnb_data_update.log` 追加到 `ds_binance_bnb_data_update.his.log`；
- 现有 `.YYYY-MM-DD.log` 由 `merge_ds_logs.sh` 按日期顺序合并进 `.his.log` 并删除。

### 3. 合并现有历史日志（merge_ds_logs.sh）

```bash
cd /opt/git/freqtrade

# 建议先停止 10 个策略（合并关键日志时脚本本身也会获取对应文件锁）
sudo bash scripts/dynamic_sell_stop_all.sh

# 预览（不修改/删除任何文件）
bash scripts/merge_ds_logs.sh --dry-run

# 执行合并：关键日志并回主文件，普通日志并入 .his.log，并删除日期归档
bash scripts/merge_ds_logs.sh

sudo bash scripts/dynamic_sell_start_all.sh
bash scripts/check_live_health.sh --no-color
```

说明：

- 关键日志：把 `ds_<ex>_<coin>_<live|dryrun>.YYYY-MM-DD.log` 按日期从旧到新排列，拼在现有主文件内容之前，原子替换主文件，成功后删除日期归档；
- 普通日志：把日期归档按日期从旧到新追加到 `.his.log`（若 `.his.log` 已存在则保留其原有内容在前），当前 `ds_...log` 不动；
- 脚本与 `rotate_logs_ds.sh` 共用 `logs/.rotate_logs_ds.lock`，避免合并与每日追加同时执行；关键日志组内还会获取对应的 `.log.lock`；
- 幂等：没有日期归档时不修改任何文件；`--root DIR` 可指定其他根目录做测试。

### 4. 每日累加定时器

```bash
cd /opt/git/freqtrade

bash scripts/rotate_logs_ds.sh --dry-run
bash scripts/rotate_logs_ds.sh

# 若尚未安装 timer（之前已安装可只更新 service 描述后 daemon-reload）
cp scripts/systemd/freqtrade-log-rotate.service /etc/systemd/system/
cp scripts/systemd/freqtrade-log-rotate.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now freqtrade-log-rotate.timer
systemctl list-timers freqtrade-log-rotate.timer
```

说明：

- 只处理上述 4 类当天文件；`logs/dynamic_sell/`、`.his.log`、`.lock`、`webserver_*` 等不处理；
- 使用 copytruncate 而非 rename：systemd 的 `append:` 句柄不会跟随重命名，只有清空原文件进程才会继续写新内容；
- 空文件跳过；timer 每天北京时间 00:00:05 执行。


---

## qlib buffer10 推荐模型导入（scripts/import_qlib_buf10_models.py）

2026-12-28 qlib 按 buffer10 口径导出的 4 币推荐模型（BTC annual、ETH quarter_v6、BNB annual、SOL quarter_v6）迁移到 freqtrade：

```bash
# 本地（需要 qlib 仓库 + freqtrade .venv）
.venv/Scripts/python.exe scripts/import_qlib_buf10_models.py --qlib-root E:/git/qlib --dry-run
.venv/Scripts/python.exe scripts/import_qlib_buf10_models.py --qlib-root E:/git/qlib

# 仅校验模型库（可在服务器执行）
.venv/bin/python scripts/import_qlib_buf10_models.py --verify-only
```

脚本会校验 qlib `meta.json` 的 `files_sha256`，转换为 `schemes/<scheme>/<fold>/<side>/{model.txt,feature_list.json,scaler.json,meta.json}`，
更新对应 `schemes` 折与 `registry.live`（含 `buffer_days=10`、`buffer_end`、`test_start` 后移、版本号），并删除已废弃的 BNB `month` registry 项。

---

## 统一修改实盘杠杆（scripts/set_live_leverage.sh）

一个参数统一修改全部 10 个 live 配置中的杠杆倍数（Binance BTC 的 `btc_leverage`，其余 9 个的 `ds_leverage`）：

```bash
cd /opt/git/freqtrade

# 预览（不写文件）
bash scripts/set_live_leverage.sh 4 --dry-run

# 改为 4x（整数会格式化为 4.0；也支持 3.5 等小数，范围 1~125）
bash scripts/set_live_leverage.sh 4

# 改完重启 10 个策略后生效
bash scripts/dynamic_sell_stop_all.sh
bash scripts/dynamic_sell_start_all.sh
```

说明：

- 按仓库中实际存在的 live 配置自动发现（10 个：Binance 4 + HTX 3 + Bitget 3），只改杠杆字段，不改 `dry_run` 配置与其他内容；
- 幂等：已是目标值的文件跳过；
- 不自动重启：需重启策略服务后生效；已开仓位保持原杠杆，平仓后新开仓按新杠杆执行；
- `--root DIR` 可指定仓库根目录（测试用）。
