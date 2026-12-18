#!/usr/bin/env bash
# BtcDynamicSell Linux 启动公共逻辑（被 start_live.sh / start_dryrun.sh / update_live_data.sh source）
# 约定：仓库根目录默认脚本所在目录的上两级（/opt/git/freqtrade/user_data/btc_dynamic_sell -> /opt/git/freqtrade）

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${APP_DIR:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
cd "$ROOT"

PY="${PYTHON:-$ROOT/.venv/bin/python}"
BASE_CFG="${BTC_CONFIG:-$ROOT/user_data/config_btc_dynamic_1d_live.json}"
RUNTIME_CFG="${RUNTIME_CONFIG:-$ROOT/user_data/.runtime_config_btc_dynamic_live.json}"
MODEL_REGISTRY="$ROOT/user_data/models/btc_dynamic_sell_btc/registry.json"
STRATEGY_DIR="$ROOT/user_data/strategies"

_check_common() {
    if [ ! -x "$PY" ]; then
        echo "[错误] 未找到 Python 虚拟环境: $PY" >&2
        echo "       请先执行: bash $ROOT/user_data/btc_dynamic_sell/install_linux.sh" >&2
        exit 1
    fi
    if [ ! -f "$BASE_CFG" ]; then
        echo "[错误] 未找到配置文件: $BASE_CFG" >&2
        echo "       可从 user_data/config_btc_dynamic_1d_live.example.json 复制并填入 API key/secret" >&2
        exit 1
    fi
    if [ ! -f "$MODEL_REGISTRY" ]; then
        echo "[错误] 未找到模型 registry: $MODEL_REGISTRY" >&2
        exit 1
    fi
    if [ ! -f "$STRATEGY_DIR/BtcDynamicSell.py" ]; then
        echo "[错误] 未找到策略文件: $STRATEGY_DIR/BtcDynamicSell.py" >&2
        exit 1
    fi
    mkdir -p "$ROOT/logs"
}

_prepare_runtime_config() {
    local extra=("$@")
    local args=(--base "$BASE_CFG" --out "$RUNTIME_CFG")
    if [ "${BTC_PROXY+x}" = "x" ]; then
        args+=(--proxy "$BTC_PROXY")
    fi
    if [ -n "${BTC_API_PORT:-}" ]; then
        args+=(--api-port "$BTC_API_PORT")
    fi
    if [ -n "${BTC_LISTEN_IP:-}" ]; then
        args+=(--listen-ip "$BTC_LISTEN_IP")
    fi
    if [ -n "${BTC_DB_URL:-}" ]; then
        args+=(--db-url "$BTC_DB_URL")
    fi
    "$PY" "$ROOT/scripts/btc_dynamic_sell/prepare_runtime_config.py" "${args[@]}" "${extra[@]}" >/dev/null
}
