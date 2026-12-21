#!/usr/bin/env bash
# 启动 Freqtrade WebServer（默认 9002，监控/回测页面可列出 user_data/bitget_dynamic_sell 下的 BitgetDynamicSell）
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_linux_common.sh"

_check_common
CFG="${1:-$ROOT/user_data/webserver_config.json}"
export FREQTRADE__ui__backtest_results_dir="${FREQTRADE__ui__backtest_results_dir:-user_data/backtest_results}"

echo "启动 FreqTrade WebServer: $CFG"
exec "$PY" -m freqtrade webserver -c "$CFG"
