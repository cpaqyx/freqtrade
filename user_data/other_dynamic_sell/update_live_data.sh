#!/usr/bin/env bash
# 增量更新某币种数据（资金费率、恐慌贪婪指数、币安永续 1d/mark/funding）
# 用法: [DS_COIN=eth] update_live_data.sh [--skip-download] [--full] [其他 update_live_data.py 参数]
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_linux_common.sh"

_check_common
_prepare_runtime_config

"$PY" "$ROOT/scripts/other_dynamic_sell/update_live_data.py" --config "$RUNTIME_CFG" "$@"
