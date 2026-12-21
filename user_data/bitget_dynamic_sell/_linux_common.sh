#!/usr/bin/env bash
# BitgetDynamicSell Linux 启动公共逻辑（被 start_live.sh / start_dryrun.sh / update_live_data.sh source）
# 约定：仓库根目录默认脚本所在目录的上两级（/opt/git/freqtrade/user_data/bitget_dynamic_sell -> /opt/git/freqtrade）
# 币种通过 DS_COIN 切换（默认 btc），对应配置 user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_<coin>_live.json。

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${APP_DIR:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
cd "$ROOT"

COIN="${DS_COIN:-btc}"
PY="${PYTHON:-$ROOT/.venv/bin/python}"
BASE_CFG="${DS_CONFIG:-$ROOT/user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_${COIN}_live.json}"
RUNTIME_CFG="${RUNTIME_CONFIG:-$ROOT/user_data/.runtime_config_bitget_dynamic_${COIN}_live.json}"
if [ "$COIN" = "btc" ]; then
    MODEL_REGISTRY="$ROOT/user_data/models/btc_dynamic_sell_btc/registry.json"
else
    MODEL_REGISTRY="$ROOT/user_data/models/other_dynamic_sell_${COIN}/registry.json"
fi
STRATEGY_FILE="$ROOT/user_data/bitget_dynamic_sell/BitgetDynamicSell.py"
STRATEGY_DIR="$ROOT/user_data/bitget_dynamic_sell"

_check_common() {
    if [ ! -x "$PY" ]; then
        echo "[错误] 未找到 Python 虚拟环境: $PY" >&2
        echo "       请先执行: bash $ROOT/user_data/bitget_dynamic_sell/install_linux.sh" >&2
        exit 1
    fi
    if [ ! -f "$BASE_CFG" ]; then
        echo "[错误] 未找到配置文件: $BASE_CFG" >&2
        echo "       该配置含密钥、不入 Git，请从本机复制到服务器：" >&2
        echo "       scp user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_${COIN}_live.json <user>@<host>:$ROOT/user_data/bitget_dynamic_sell/" >&2
        echo "       chmod 600 $BASE_CFG" >&2
        exit 1
    fi
    if [ ! -f "$MODEL_REGISTRY" ]; then
        echo "[错误] 未找到模型 registry: $MODEL_REGISTRY" >&2
        echo "       模型沿用 qlib 导出目录，请确认已随仓库同步" >&2
        exit 1
    fi
    if [ ! -f "$STRATEGY_FILE" ]; then
        echo "[错误] 未找到策略文件: $STRATEGY_FILE" >&2
        exit 1
    fi
    mkdir -p "$ROOT/logs"
}

_prepare_runtime_config() {
    local extra=("$@")
    local args=(--base "$BASE_CFG" --out "$RUNTIME_CFG")
    if [ "${DS_PROXY+x}" = "x" ]; then
        args+=(--proxy "$DS_PROXY")
    fi
    if [ -n "${DS_API_PORT:-}" ]; then
        args+=(--api-port "$DS_API_PORT")
    fi
    if [ -n "${DS_LISTEN_IP:-}" ]; then
        args+=(--listen-ip "$DS_LISTEN_IP")
    fi
    if [ -n "${DS_DB_URL:-}" ]; then
        args+=(--db-url "$DS_DB_URL")
    fi
    "$PY" "$ROOT/scripts/bitget_dynamic_sell/prepare_runtime_config.py" "${args[@]}" "${extra[@]}" >/dev/null
}
