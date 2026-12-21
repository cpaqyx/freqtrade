#!/usr/bin/env bash
# =============================================================================
# BitgetDynamicSell 服务器部署兼容入口（转发到 user_data/bitget_dynamic_sell/deploy.sh）
#
# 说明：本脚本与 deploy.sh 都不执行任何 git 操作，代码更新请先手动 git pull / reset。
#
# 用法（git 更新代码并上传 live 配置后执行）：
#   sudo bash scripts/bitget_dynamic_sell/deploy_bitget.sh [选项/币种...]
#   sudo bash user_data/bitget_dynamic_sell/deploy.sh [选项/币种...]
#
# 完整参数见：user_data/bitget_dynamic_sell/deploy.sh --help
# 环境变量：APP_DIR（默认 /opt/git/freqtrade）、COINS、PROXY
# =============================================================================
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/git/freqtrade}"
SCRIPT="$APP_DIR/user_data/bitget_dynamic_sell/deploy.sh"

if [ ! -f "$SCRIPT" ]; then
    echo "[ERROR] 未找到 $SCRIPT，请先手动更新代码（并确认 APP_DIR）" >&2
    exit 1
fi

exec env APP_DIR="$APP_DIR" bash "$SCRIPT" "$@"
