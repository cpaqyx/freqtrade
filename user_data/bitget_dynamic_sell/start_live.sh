#!/usr/bin/env bash
# 启动 BitgetDynamicSell 实盘（Linux，通用多币种，通过 DS_COIN/DS_CONFIG 切换币种）
# 环境变量：
#   APP_DIR        仓库根目录（默认脚本上级两级，即 /opt/git/freqtrade）
#   DS_COIN        币种（默认 btc；对应 config_bitget_dynamic_1d_<coin>_live.json）
#   DS_CONFIG      覆盖配置文件路径
#   PYTHON         指定 python 解释器（默认 $APP_DIR/.venv/bin/python）
#   DS_PROXY       覆盖代理，如 http://127.0.0.1:7890；设为 none 表示直连
#   DS_API_PORT    覆盖 API 监听端口（默认取配置，btc 7086 / eth 7087 / sol 7089）
#   DS_LISTEN_IP   覆盖 API 监听地址（配置默认 0.0.0.0）
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_linux_common.sh"

_check_common
_prepare_runtime_config

# 单实例锁：防止同一币种重复启动两个实盘进程共享 DB 与状态文件导致重复下单
LOCK_FILE="$ROOT/logs/bitget_dynamic_${COIN}_live.lock"
exec 9>"$LOCK_FILE"
if ! command -v flock >/dev/null 2>&1; then
    echo "[警告] 系统缺少 flock 命令，跳过单实例锁检查" >&2
elif ! flock -n 9; then
    echo "[错误] 检测到币种 ${COIN} 已有另一个实盘实例在运行（锁文件 $LOCK_FILE），本次启动退出" >&2
    exit 1
fi

echo "========================================"
echo "启动 BitgetDynamicSell 实盘 (coin=${COIN}, Bitget USDT 永续 逐仓 isolated / UTC 00:00 日界(北京 08:00))"
echo "仓库: $ROOT"
echo "配置: $BASE_CFG"
echo "运行时配置: $RUNTIME_CFG (权限 600，含 API 密钥)"
echo "辅助数据: 启动前同步检查/刷新一次（本地无 CSV 时全量拉取 Bitget 资金费历史）；策略进程内每 15 分钟检查，数据到期才请求"
echo "========================================"

if ! "$PY" "$ROOT/scripts/bitget_dynamic_sell/live_data_daemon.py" --once --config "$RUNTIME_CFG" \
        >> "$ROOT/logs/bitget_dynamic_${COIN}_live_data.log" 2>&1; then
    echo "[警告] 启动前辅助数据刷新失败，策略启动后会自动重试，请检查代理/网络（日志 logs/bitget_dynamic_${COIN}_live_data.log）" >&2
fi

exec "$PY" -m freqtrade trade \
    --config "$RUNTIME_CFG" \
    --strategy BitgetDynamicSell \
    --strategy-path "$STRATEGY_DIR"
