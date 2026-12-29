# OtherDynamicSell Linux 服务器部署步骤（/opt/git/freqtrade）

目标服务器同 BTC：`VM-0-13-ubuntu`（Ubuntu x86_64），部署目录 `/opt/git/freqtrade`。
支持 `eth` / `sol` / `bnb` 多币种实例（`systemd` 模板 `@<coin>`），各币种独立配置、独立 DB、独立端口。

## 0. 前置条件（与 BTC 相同）

- 系统已安装 `git`、`python3.12+`（或 3.13）、`python3-venv`、`build-essential`：
  ```bash
  sudo apt-get update
  sudo apt-get install -y git python3 python3-venv python3-pip build-essential
  python3 --version   # 需 >= 3.12
  ```
- 服务器可访问 Binance API 与 alternative.me（直连或本机代理 `127.0.0.1:7890`；代理不同用启动参数覆盖）。
- Binance API key 的 IP 白名单包含服务器（或代理）出口 IP；key/secret 与 BTC 共用时注意同一账户的保证金/持仓共享。

## 1. 获取代码

```bash
sudo mkdir -p /opt/git && sudo chown -R "$USER":"$USER" /opt/git
cd /opt/git
# 首次
git clone -b develop https://github.com/cpaqyx/freqtrade.git freqtrade
# 已有仓库更新
cd /opt/git/freqtrade && git pull origin develop
```

## 2. 安装依赖（若已为 BTC 安装过可跳过）

```bash
cd /opt/git/freqtrade
bash user_data/other_dynamic_sell/install_linux.sh
# 手动等价：
# python3 -m venv .venv && .venv/bin/pip install --upgrade pip wheel setuptools
# .venv/bin/pip install -r requirements.txt && .venv/bin/pip install -e .
# .venv/bin/pip install "lightgbm==4.7.0"   # 缺 libgomp1 时先 sudo apt-get install -y libgomp1
```

## 3. 复制配置文件（含密钥，不入 Git）

**配置文件不在仓库中**（`.gitignore` 忽略 `user_data/*`，且含 Binance key/secret、邮箱授权码、飞书 webhook、API 口令）。
从本机（Windows，仓库根目录 `E:\git\freqtrade`）复制需要的币种配置：

```powershell
# 在 Windows 本机执行（按实际服务器用户/ IP 调整；至少复制要上线的币种）
scp user_data\config_other_dynamic_1d_eth_live.json <user>@<服务器IP>:/opt/git/freqtrade/user_data/
scp user_data\config_other_dynamic_1d_sol_live.json <user>@<服务器IP>:/opt/git/freqtrade/user_data/
scp user_data\config_other_dynamic_1d_bnb_live.json <user>@<服务器IP>:/opt/git/freqtrade/user_data/
```

服务器上收紧权限（必须）：

```bash
cd /opt/git/freqtrade
chmod 600 user_data/config_other_dynamic_1d_{eth,sol,bnb}_live.json
```

配置默认值：
- `dry_run=false`、1 倍、`ds_entry_gate=true`、`ds_alert`（飞书 + 阿里云邮箱，收件人 `cpaqyx@gmail.com`）；
- API 端口：eth `8087`、sol `8088`、bnb `8089`，`api_server.listen_ip_address=0.0.0.0`；
- 代理：`127.0.0.1:7890`（`exchange.ccxt_config/ccxt_async_config`、`http_proxy`/`https_proxy`、`ds_update_proxy`）；
- 模型：`ds_model_root=user_data/models/other_dynamic_sell_<coin>`，`ds_scheme`/`ds_fold` 留空使用 `registry.live`
  （eth=`quarter_v6/2026-Q4`、sol=`quarter_v6/2026-Q4`、bnb=`annual/2026`，均为 2026-12-28 buffer10 推荐）；当前实盘配置显式写了 `ds_scheme/ds_fold`，升级 BNB 时需由 `month/2026-12` 改为 `annual/2026`。

按环境覆盖（无需改配置文件，启动时自动生成 `.runtime_config_other_dynamic_<coin>_live.json`，权限 600）：

| 环境变量 | 说明 |
|---|---|
| `DS_COIN` | `eth` / `sol` / `bnb`（脚本默认 `eth`） |
| `DS_CONFIG` | 自定义配置文件路径 |
| `DS_PROXY` | 代理覆盖，如 `http://127.0.0.1:7890`；`none` 表示直连 |
| `DS_API_PORT` | 覆盖 API 端口 |
| `DS_LISTEN_IP` | 覆盖监听地址（仅本机：`127.0.0.1`） |
| `DS_DB_URL` | 覆盖 DB 路径 |

确认代码/模型已随 `git pull` 到位：

```bash
ls user_data/models/other_dynamic_sell_{eth,sol,bnb}/registry.json
ls user_data/strategies/OtherDynamicSell.py
```

## 4. 先 dry-run 验证（不下真实单）

```bash
cd /opt/git/freqtrade
# 按需覆盖代理/端口，例如：
# DS_COIN=eth DS_PROXY=http://127.0.0.1:7890 bash user_data/other_dynamic_sell/start_dryrun.sh
DS_COIN=eth bash user_data/other_dynamic_sell/start_dryrun.sh
```

预期日志（可 grep `[MODEL]` `[DATA]` `[SIGNAL]` `[ALERT]`）：
- `[MODEL] 模型校验通过: quarter_v6/2026-Q4 有效期 2026-10-11 ~ 2026-12-31，sha256 与特征列正常`
- `[DATA]` 112 列特征、数据质量通过、资金费/恐慌贪婪最新值；`[ALERT] 通道初始化: 启用=True 飞书=True 邮件=True`
- `[ALERT] 私有接口探测正常: fetch_balance 成功`
- 进程启动后：`curl -u admin:<配置中的api_server.password> http://127.0.0.1:8087/api/v1/ping` 返回 `{"status":"pong"}`；
  公网：`http://<服务器公网IP>:8087/api/v1/ping`（需安全组放行）。`Ctrl+C` 结束 dry-run。

切换币种只改 `DS_COIN=sol` / `DS_COIN=bnb`（对应端口 8088 / 8089）。

## 5. 启动实盘

前台试运行（确认无报错后改用 systemd）：

```bash
cd /opt/git/freqtrade
DS_COIN=eth bash user_data/other_dynamic_sell/start_live.sh
```

systemd 托管（模板在 `user_data/other_dynamic_sell/systemd/`，默认 `User=root Group=root`，按实际运行用户修改）：

按币种启停（**只操作明确选择的币种，不会自动启动其他币种**；币种自动发现 `user_data/config_other_dynamic_1d_*_live.json`）：

```bash
cd /opt/git/freqtrade
sudo bash user_data/other_dynamic_sell/services.sh start eth          # 只启动 ETH（端口 8087 + 数据定时器）
sudo bash user_data/other_dynamic_sell/services.sh start eth bnb      # 只启动 ETH 和 BNB；all=全部已发现币种
bash user_data/other_dynamic_sell/services.sh status                  # 查看所有币种 service / data timer 状态
sudo bash user_data/other_dynamic_sell/services.sh stop  sol          # 停止 SOL 并取消开机自启
sudo bash user_data/other_dynamic_sell/services.sh restart eth
```

> 首次使用需先安装 systemd 单元文件（见下方 `cp` + `daemon-reload`）；`services.sh start` 等价于
> `systemctl enable --now freqtrade-other-dynamic@<coin>.service` 与 `freqtrade-other-dynamic-data@<coin>.timer`。
> 未选择的币种保持原状（若原本未启用则不会启动）。仅想运行前台单币种调试仍可用 `DS_COIN=eth bash user_data/other_dynamic_sell/start_live.sh`。


```bash
cd /opt/git/freqtrade
sudo cp user_data/other_dynamic_sell/systemd/freqtrade-other-dynamic@.service /etc/systemd/system/
sudo cp user_data/other_dynamic_sell/systemd/freqtrade-other-dynamic-data@.service /etc/systemd/system/
sudo cp user_data/other_dynamic_sell/systemd/freqtrade-other-dynamic-data@.timer /etc/systemd/system/
sudo systemctl daemon-reload

# 只上线 ETH（端口 8087）：
sudo systemctl enable --now freqtrade-other-dynamic@eth.service
sudo systemctl enable --now freqtrade-other-dynamic-data@eth.timer   # 每天 00:10 UTC 刷新数据

# 同时上线 SOL（8088）/ BNB（8089）：
sudo systemctl enable --now freqtrade-other-dynamic@sol.service
sudo systemctl enable --now freqtrade-other-dynamic@bnb.service
sudo systemctl enable --now freqtrade-other-dynamic-data@sol.timer freqtrade-other-dynamic-data@bnb.timer
```

> 注意：同一个币种只能运行一个实例（`start_live.sh` 用 `flock logs/ds_binance_<coin>_live.lock` 防重）。
> 若服务器代理不同：`sudo systemctl edit freqtrade-other-dynamic@eth.service` 增加 `Environment=DS_PROXY=...` 或 `Environment=DS_PROXY=none`。
> 安全组放行所需端口（TCP 8087/8088/8089，建议限制来源 IP）；如仅需本机/内网访问可 `Environment=DS_LISTEN_IP=127.0.0.1`。

查看状态/日志：

```bash
sudo systemctl status freqtrade-other-dynamic@eth.service
sudo journalctl -u freqtrade-other-dynamic@eth.service -n 100 --no-pager
tail -f logs/ds_binance_eth_live_stdout.log logs/ds_binance_eth_live_stderr.log
tail -f logs/ds_binance_eth_live_data.log
```

## 5.1 按币种独立滚仓（sleeve）与手动加资

配置键（BTC 用 `btc_sleeve_*`，其他币种用 `ds_sleeve_*`）：

```json
"stake_amount": 70,                  // 仅作首次建账的初始保证金；开启 sleeve 后实际以 sleeve.json 为准
"ds_leverage": 5.0,
"tradable_balance_ratio": 1.0,
"ds_sleeve_enabled": true,
"ds_sleeve_floor": 20.0,             // 低于此值暂停该币种开仓
"ds_sleeve_cap_mult": 1.5            // cap = 初始 stake_amount × 1.5；盈利超出部分转 reserve
```

账本文件（首次启动自动创建；BTC 在 `data_btc_live`，其他币种在 `data_other_live/<coin>`）：

```text
user_data/data_btc_live/sleeve.json
user_data/data_other_live/eth/sleeve.json
user_data/data_other_live/bnb/sleeve.json
```

示例：

```json
{
  "balance": 70.0,   // 下一次开仓保证金；手动加资/减资直接改这里
  "floor": 20.0,     // 手动可改：低于该值暂停开仓
  "cap": 105.0,      // 手动可改：单币保证金上限；加资后若 balance 超过 cap 请同步调大 cap
  "reserve": 0.0,    // 自动维护：超出 cap 的盈利记录
  "last_trade_id": 0 // 自动维护：已结算 trade id，勿手改
}
```

- 平仓后策略在 `order_filled` 里把 `trade.close_profit_abs`（已含手续费与资金费）滚入 `balance`，下一笔开仓自动使用新值，日志 tag `[SLEEVE]`。
- 手动加资：先向合约账户充值，再编辑对应 `sleeve.json` 的 `balance`（加多少就加多少）；如超过 `cap` 同步改大 `cap`。保存即生效（下一次信号读取），无需重启服务；建议在空仓时修改。
- 账本损坏会拒绝开仓（fail-closed）并打日志，不会静默重建；请保证 JSON 格式合法，改前可 `cp sleeve.json sleeve.json.bak`。
- 手工减资/抽利润：把 `balance` 改小（或把 `cap` 改小，之后盈利自动进 `reserve`），并把资金从合约账户转出即可。

## 6. 数据与辅助数据

- 首次无 CSV 时 `start_live.sh` 启动前会全量拉取资金费率（2019-09-01 起）与恐慌贪婪；
  也可手动全量/增量：
  ```bash
  cd /opt/git/freqtrade
  DS_COIN=eth bash user_data/other_dynamic_sell/update_live_data.sh --full
  DS_COIN=eth bash user_data/other_dynamic_sell/update_live_data.sh
  ```
- 主要产物：`user_data/data_other_live/<coin>/funding_rate_<SYMBOL>.csv`、`fear_greed_index.csv`；
  `user_data/data/binance/futures/` 永续 1d/1h 数据（回测需 1h mark 计算资金费）。
- 数据过期（资金费 > `ds_max_funding_age_hours=24`、恐慌贪婪 > `ds_max_fg_age_days=2`、末行关键特征 NaN）会告警并禁止新入场。
- 状态/DB：`tradesv3_other_dynamic_<coin>_live.sqlite`、`user_data/data_other_live/<coin>/live_state.json`（默认，以配置 `ds_live_state_file` 为准）。

## 7. 更新与运维

```bash
cd /opt/git/freqtrade
git pull origin develop
sudo systemctl restart freqtrade-other-dynamic@eth.service   # 按需重启各币种
```

- 模型有效期到 2026-12-31：跨年后仅每天日志 + 飞书/邮件告警（`model_expired`），**不拦截交易**；
  请及时从 qlib 导出 2027 折并用 `scripts/other_dynamic_sell/export_qlib_models.py` 更新 `registry.json` / `registry.live` 后重启。
- 模型损坏/sha256 不符/特征列不一致会禁止新入场（`model_invalid`）；数据过期/NaN 同样 fail-closed，恢复后自动解除。
- 配置文件与密钥不入 Git：不要 `git add -f` 配置文件/数据/日志/DB；若怀疑泄露，轮换 Binance key、邮箱授权码、飞书 webhook 与 API 口令。
