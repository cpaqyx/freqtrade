#!/usr/bin/env bash
# 增量更新某 Bitget 币种的辅助数据（资金费率、恐慌贪婪指数）
# 用法: [DS_COIN=btc] update_live_data.sh [--force] [--full] [其他 update_live_data.py 参数]
# 注：历史 K 线/标记价/资金费 feather 回测数据请用 scripts/bitget_dynamic_sell/download_data.py 单独下载
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_linux_common.sh"

_check_common
_prepare_runtime_config

"$PY" "$ROOT/scripts/bitget_dynamic_sell/update_live_data.py" --config "$RUNTIME_CFG" --force "$@"
