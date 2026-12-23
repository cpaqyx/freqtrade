#!/usr/bin/env bash
# 启动 BtcDynamicSell 实盘（Linux）
# 环境变量：
#   APP_DIR        仓库根目录（默认脚本上级两级，即 /opt/git/freqtrade）
#   PYTHON         指定 python 解释器（默认 $APP_DIR/.venv/bin/python）
#   BTC_CONFIG      配置文件（默认 user_data/config_btc_dynamic_1d_live.json）
#   BTC_PROXY       覆盖代理，如 http://127.0.0.1:7890；设为 none 表示直连
#   BTC_API_PORT    覆盖 API 监听端口（默认 8086）
#   BTC_LISTEN_IP   覆盖 API 监听地址（配置默认 0.0.0.0 公网可访问；仅本机可设 127.0.0.1）
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_linux_common.sh"

_check_common
_prepare_runtime_config

# 单实例锁：防止手工/脚本重复启动两个实盘进程共享 DB 与状态文件导致重复下单
LOCK_FILE="$ROOT/logs/ds_binance_btc_live.lock"
exec 9>"$LOCK_FILE"
if ! command -v flock >/dev/null 2>&1; then
    echo "[警告] 系统缺少 flock 命令，跳过单实例锁检查" >&2
elif ! flock -n 9; then
    echo "[错误] 检测到已有另一个实盘实例在运行（锁文件 $LOCK_FILE），本次启动退出" >&2
    exit 1
fi

echo "========================================"
echo "启动 BtcDynamicSell 实盘"
echo "仓库: $ROOT"
echo "配置: $BASE_CFG"
echo "运行时配置: $RUNTIME_CFG (权限 600，含 API 密钥)"
echo "辅助数据: 启动前同步检查/刷新一次；策略进程内每 15 分钟检查一次，数据到期才请求（资金费 8h+10min、恐慌贪婪每日 UTC 00:10 后）"
echo "========================================"

# 启动前同步刷新一次辅助数据；失败不阻塞，策略进程内后台线程会继续重试
if ! "$PY" "$ROOT/scripts/btc_dynamic_sell/live_data_daemon.py" --once --config "$RUNTIME_CFG" \
        >> "$ROOT/logs/ds_binance_btc_live_data.log" 2>&1; then
    echo "[警告] 启动前辅助数据刷新失败，策略启动后会自动重试，请检查代理/网络（日志 logs/ds_binance_btc_live_data.log）" >&2
fi

exec "$PY" -m freqtrade trade \
    --config "$RUNTIME_CFG" \
    --strategy BtcDynamicSell \
    --strategy-path "$STRATEGY_DIR"
