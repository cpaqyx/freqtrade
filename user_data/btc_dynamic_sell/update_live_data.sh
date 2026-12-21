#!/usr/bin/env bash
# 增量更新 BtcDynamicSell 数据（资金费率、恐慌贪婪指数、币安永续 1d/1h/mark/funding）
# 用法: update_live_data.sh [--skip-download] [其他 update_live_data.py 参数]
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_linux_common.sh"

_check_common
_prepare_runtime_config

"$PY" "$ROOT/scripts/btc_dynamic_sell/update_live_data.py" --config "$RUNTIME_CFG" "$@"
