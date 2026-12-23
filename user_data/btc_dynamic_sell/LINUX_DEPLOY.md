# BtcDynamicSell Linux 服务器部署步骤（/opt/git/freqtrade）

目标服务器：`VM-0-13-ubuntu`（Ubuntu，x86_64），部署目录 `/opt/git/freqtrade`。

## 0. 前置条件

- 系统已安装 `git`、`python3.12+`（或 3.13）、`python3-venv`、`build-essential`：
  ```bash
  sudo apt-get update
  sudo apt-get install -y git python3 python3-venv python3-pip build-essential
  python3 --version   # 需 >= 3.12
  ```
- 服务器需要能访问 Binance API 与 alternative.me：
  - 如果服务器自身有代理（如 Clash 127.0.0.1:7890），保持配置默认即可；
  - 如果代理地址不同，启动时用 `BTC_PROXY=http://代理IP:端口` 覆盖；
  - 如果服务器可直连，用 `BTC_PROXY=none` 覆盖（同时把配置里的代理字段清空/使用覆盖）。
- 币安合约 API key / secret 等凭据只保存在**本地与服务器**的生产配置 `user_data/config_btc_dynamic_1d_live.json` 中，**不随仓库提交**；部署/变更后需手动 `scp` 到服务器（见第 3 节），并确认该 key 的 IP 白名单包含服务器（或代理）出口 IP。

## 1. 获取代码

```bash
sudo mkdir -p /opt/git
sudo chown -R "$USER":"$USER" /opt/git
cd /opt/git
# 首次部署
git clone -b develop https://github.com/cpaqyx/freqtrade.git freqtrade
# 或已有仓库时更新
# cd /opt/git/freqtrade && git pull origin develop
cd /opt/git/freqtrade
```

> 如果是私有仓库/需要 token，请使用你自己的 GitHub 凭据或 SSH 方式克隆。

## 2. 安装依赖

```bash
cd /opt/git/freqtrade
bash user_data/btc_dynamic_sell/install_linux.sh
# 或手动：
# python3 -m venv .venv
# .venv/bin/pip install --upgrade pip wheel setuptools
# .venv/bin/pip install -r requirements.txt
# .venv/bin/pip install -e .
# .venv/bin/pip install "lightgbm==4.7.0"   # 策略模型推理必需；系统缺少 libgomp1 时先 sudo apt-get install -y libgomp1
# .venv/bin/python -m freqtrade install-ui
```

## 3. 生产配置（不入库，部署时手动同步）

`user_data/config_btc_dynamic_1d_live.json` 含币安 API key/secret、邮箱授权码、飞书 webhook 与 API 登录口令，**已从 Git 仓库移除并加入 `.gitignore`，不会随 `git clone` / `git pull` 下发**。配置文件只保存在本机（`E:\git\freqtrade\user_data\`）与服务器上；每次首次部署、换机或修改配置后，必须手动同步：

```powershell
# Windows 本机执行（按实际服务器用户/IP 调整）
scp user_data\config_btc_dynamic_1d_live.json <user>@<服务器IP>:/opt/git/freqtrade/user_data/
# 9002 监控页也会读取 user_data/webserver_config.json（含代理与 API 口令）
scp user_data\webserver_config.json <user>@<服务器IP>:/opt/git/freqtrade/user_data/
```

```bash
# 服务器上收紧权限（必须）
cd /opt/git/freqtrade
chmod 600 user_data/config_btc_dynamic_1d_live.json user_data/webserver_config.json
```

> 提醒：**不要把配置文件、密钥、数据库发给 GitHub**（仓库为 public）。`git status` 应看不到这些文件；如服务器缺配置，启动会失败或日志提示配置不存在，此时从本机 scp 即可。

仅在以下情况需要调整：

1. **代理**：配置默认 `http://127.0.0.1:7890`（`exchange.ccxt_config/ccxt_async_config`、`http_proxy`/`https_proxy`/`btc_update_proxy`）。
   - 若服务器本机 7890 有代理：保持不变；
   - 若代理地址不同：启动时设 `BTC_PROXY=http://IP:PORT`（systemd 里加 `Environment=BTC_PROXY=...`），会生成运行时配置覆盖，不改仓库文件；
   - 若服务器可直连 Binance：设 `BTC_PROXY=none`（systemd 里 `Environment=BTC_PROXY=none`）；
   - 9002 监控页读取 `user_data/webserver_config.json`，其 `httpsProxy`/`wsProxy` 不走 `BTC_PROXY` 覆盖，需单独修改。
2. **Binance API key 的 IP 白名单**：必须包含服务器（或代理）出口 IP，否则策略会告警 `auth_error` 并无法下单。
3. **API 公网访问**：配置默认监听 `0.0.0.0:8086`（`api_server.listen_ip_address=0.0.0.0`），腾讯云安全组需放行入站 TCP `8086`（如只允许自己的 IP 更安全）；如只需本机访问，启动时设 `BTC_LISTEN_IP=127.0.0.1`。公网访问地址 `http://<服务器公网IP>:8086/`，登录账号见配置 `api_server.username/password`（已改为强口令，不要使用 admin/admin123）。
4. **安全提醒**：仓库为 public，配置含 API key、邮箱授权码、飞书 webhook 与 API 登录口令；请把 API key 的 IP 白名单限制到服务器出口 IP，安全组尽量限制来源 IP，必要时轮换。

> 告警与监测：策略内置 `alerting.py`，每 300s 公有 ping、每 900s 私有 `fetch_balance`；
> 连续 4 小时无法连通、API 鉴权/IP 白名单报错、余额/交易接口错误、辅助数据更新失败时，
> 同时发飞书机器人和 `cpaqyx@gmail.com` 邮件；恢复后发送恢复通知。
> 入场闸门：UTC 00:00 后超过 2 小时或价格偏离当日开盘不利方向 2% 则放弃当日首次建仓；
> 当日已平仓后再入场不受 2h/2% 限制，但需冷却 `btc_reentry_cooldown_min`（默认 30 分钟）且当日最多
> `btc_reentry_max_per_day` 次（默认 1 次）；状态保存在 `user_data/data_btc_live/live_state.json`
> （dry-run 使用 `live_state_dryrun.json`，互不影响）。
> 数据质量与模型：资金费率超过 24h / 恐慌贪婪超过 2 天未更新，或末行关键特征为 NaN 时禁止新入场并告警；
> 模型启动/每日校验有效期（当前 annual/2026 至 2026-12-31）与 sha256：**过期仅每天日志 + 飞书/邮件告警，
> 不拦截交易**；模型加载/sha256/特征列完整性失败才会禁止新入场并告警。
> 历史止损补放：实盘逐根重放建仓日至当前所有已收盘 K 线 + 今日虚拟 K 线，重启/断线期间漏掉的止损会按市价补平。
> 单实例锁：`start_live.sh` 使用 `flock` 防止重复启动（锁文件 `logs/ds_binance_btc_live.lock`）。

> 模型、策略、脚本、`user_data/data_btc_live` 之外的辅助数据都会在首次启动时自动拉取/生成：
> 策略启动时会同步刷新资金费率/恐慌贪婪等辅助数据；若服务器首次没有 `user_data/data_btc_live/*.csv`，
> 启动脚本会全量拉取（资金费率约 8000 行，几秒完成）。

确认模型/策略文件已随 git 仓库到位：
```bash
ls user_data/models/btc_dynamic_sell_btc/registry.json
ls user_data/models/btc_dynamic_sell_btc/schemes/annual/2026/long/model.txt
ls user_data/strategies/BtcDynamicSell.py
```

## 4. 先 dry-run 验证（不下真实订单）

```bash
cd /opt/git/freqtrade
# 如服务器需要代理覆盖（示例）：
# BTC_PROXY=http://127.0.0.1:7890 bash user_data/btc_dynamic_sell/start_dryrun.sh
# 如直连：
# BTC_PROXY=none bash user_data/btc_dynamic_sell/start_dryrun.sh
bash user_data/btc_dynamic_sell/start_dryrun.sh
```

观察日志：应看到模型加载、`[DATA]` 数据就绪报告、`[SIGNAL]` 信号检查、`[ACCOUNT]` 账户与持仓、
`[ALERT] 通道初始化/连通性监控正常/私有接口探测正常`、`freqtrade` 启动、API 监听 8086；
`curl -u admin:<配置中的password> http://127.0.0.1:8086/api/v1/ping` 返回 `{"status":"pong"}`；
公网访问验证：`curl -u admin:<配置中的password> http://<服务器公网IP>:8086/api/v1/ping`。
按 `Ctrl+C` 结束 dry-run。

## 5. 启动实盘

前台试运行：
```bash
cd /opt/git/freqtrade
bash user_data/btc_dynamic_sell/start_live.sh
```

确认正常后，建议用 systemd 托管（开机自启/异常重启）：
```bash
cd /opt/git/freqtrade
sudo cp user_data/btc_dynamic_sell/systemd/freqtrade-btc-dynamic.service /etc/systemd/system/
sudo cp user_data/btc_dynamic_sell/systemd/freqtrade-btc-data.service /etc/systemd/system/
sudo cp user_data/btc_dynamic_sell/systemd/freqtrade-btc-data.timer /etc/systemd/system/
# 若运行用户不是 ubuntu，请修改 service 中 User=/Group=
sudo systemctl daemon-reload
sudo systemctl enable --now freqtrade-btc-dynamic.service
sudo systemctl enable --now freqtrade-btc-data.timer

# 查看状态/日志
systemctl status freqtrade-btc-dynamic.service
tail -f logs/ds_binance_btc_live_stdout.log logs/ds_binance_btc_live_stderr.log logs/ds_binance_btc_live_data.log
```

### 监控站点（9002）

如需服务器也启动 9002 监控/回测 WebServer（会自动列出 `user_data/strategies` 下的 `BtcDynamicSell`）：
```bash
cd /opt/git/freqtrade
bash user_data/btc_dynamic_sell/start_webserver.sh
# 访问 http://<服务器IP或转发>:9002 ；注意 webserver_config.json 的监听地址为 127.0.0.1
```

## 6. 数据更新机制/时间点

- **实盘进程内置自动刷新线程**（`btc_auto_update=true`，默认开启）：
  - 启动时同步刷新一次资金费率、恐慌贪婪指数；
  - 运行期间每 `btc_update_interval_sec`（默认 900 秒 = 15 分钟）检查一次，但**到期才真正请求**：
    资金费率在“最后记录时间 + 8h + 10min”后刷新，恐慌贪婪指数在“最后日期次日 00:10 UTC”后刷新（UTC 00:00 后获取一次天维度数据），未到期仅读本地 CSV 并记录“跳过请求（已最新）”；
  - 策略读取 CSV 时会把文件 mtime 纳入特征缓存键，CSV 更新后下一轮循环自动重算信号/特征。
- **独立守护脚本**（可选）：`scripts/btc_dynamic_sell/live_data_daemon.py`，逻辑同上。
- **每日 UTC 00:10 定时更新行情/辅助数据**（可选，systemd timer `freqtrade-btc-data.timer`）：
  - 执行 `user_data/btc_dynamic_sell/update_live_data.sh`，更新资金费率/恐慌贪婪与本地永续 1d/1h/mark/funding 文件（回测用）；
  - 实盘交易本身由 freqtrade 实时从币安拉取 K 线/标记价/资金费，不依赖本地 K 线文件。
- 更新状态落盘：`user_data/data_btc_live/update_status.json`（最近更新时间、各数据最后日期、错误）。

## 7. 常见问题

- **代理不可用**：`BTC_PROXY=...` 覆盖；日志见 `logs/ds_binance_btc_live_data.log`、`user_data/data_btc_live/update_status.json`；
  连续 4 小时连不上代理/币安会收到飞书 + 邮件告警（`[ALERT]` 日志）。
- **收不到告警邮件**：授权码已写入配置 `btc_alert.email.password`，无需环境变量；如被环境变量 `BTC_ALERT_EMAIL_PASSWORD` 覆盖为空需取消；检查 `[ALERT]` 日志中的发送/重试结果及服务器到 `smtp.aliyun.com:465` 的出站连通性。
- **API key 权限/IP 白名单**：需开启合约交易权限，且服务器出口 IP 在 Binance API 白名单内。
- **资金不足/最小下单量**：`tradable_balance_ratio=0.99` 预留手续费；初始资金需满足 Binance BTCUSDT 永续最小名义金额。
- **`--dry-run` 与实盘数据库分离**：dry-run 默认使用 `tradesv3_btc_dynamic_dryrun.sqlite`，实盘使用 `tradesv3_btc_dynamic_live.sqlite`。
- **模型更新**：当前 `registry.live` 为 annual 2026 折（有效期 2026-12-31）；跨年后仅每天日志 + 飞书/邮件告警（`model_expired`），**不会拦截交易**，策略照常运行；建议用 qlib 重训并导出新折模型后更新 `user_data/models/btc_dynamic_sell_btc/`。
- **数据过期/特征异常**：查看 `[DATA] 数据质量检查` / `[DATA] 模型有效期检查` 日志与 `[ALERT] data_stale/model_expired`；数据恢复或更新模型后告警会自动解除。
- **启动报 lightgbm 导入错误**：执行 `.venv/bin/pip install "lightgbm==4.7.0"`，并 `sudo apt-get install -y libgomp1`。
