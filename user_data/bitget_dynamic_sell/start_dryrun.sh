#!/usr/bin/env bash
# 启动 BitgetDynamicSell dry-run 模拟盘（Linux，强制 --dry-run，不会下真实订单）
# 币种通过 DS_COIN 切换（默认 btc）
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_linux_common.sh"

_check_common
export DS_DB_URL="${DS_DB_URL:-sqlite:///tradesv3_bitget_dynamic_${COIN}_dryrun.sqlite}"
_prepare_runtime_config --dry-run 1

echo "========================================"
echo "启动 BitgetDynamicSell dry-run（coin=${COIN}，模拟盘）"
echo "配置: $RUNTIME_CFG"
echo "========================================"

if ! "$PY" "$ROOT/scripts/bitget_dynamic_sell/live_data_daemon.py" --once --config "$RUNTIME_CFG" \
        >> "$ROOT/logs/bitget_dynamic_${COIN}_live_data.log" 2>&1; then
    echo "[警告] 启动前辅助数据刷新失败，策略启动后会自动重试" >&2
fi

exec "$PY" -m freqtrade trade \
    --config "$RUNTIME_CFG" \
    --strategy BitgetDynamicSell \
    --strategy-path "$STRATEGY_DIR" \
    --dry-run
