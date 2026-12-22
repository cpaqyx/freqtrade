#!/usr/bin/env bash
# 检查/清理 HTX 实盘 SQLite 中 order_id 无效（'None'/空）且 amount=0 的幽灵记录。
#
# 用法（需 root）:
#   sudo bash user_data/htx_dynamic_sell/cleanup_invalid_orders.sh              # 仅检查全部币种
#   sudo bash user_data/htx_dynamic_sell/cleanup_invalid_orders.sh --apply      # 清理并重启
#   sudo bash user_data/htx_dynamic_sell/cleanup_invalid_orders.sh btc eth      # 只检查指定币种
#   sudo bash user_data/htx_dynamic_sell/cleanup_invalid_orders.sh btc --apply
#
# 安全约束:
# - 只删除 is_open=1、amount=0 且所有订单 order_id 都无效的幽灵 trade；
# - 清理前查询 HTX 持仓/挂单：存在持仓或挂单、或查询失败时拒绝清理；
# - 加 --apply 时会先停止对应服务、备份数据库（*.bak-YYYYMMDD_HHMMSS），删除后调用 reset.sh 重启校验。
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${APP_DIR:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
PY="$ROOT/.venv/bin/python"

if [ ! -x "$PY" ]; then
    echo "[错误] 未找到 Python 虚拟环境: $PY（请先执行 install_linux.sh）" >&2
    exit 1
fi

exec "$PY" "$SCRIPT_DIR/cleanup_invalid_orders.py" "$@"
