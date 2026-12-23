#!/usr/bin/env bash
# 修改代码/配置或首次部署后，一键校验并启动/重启 Bitget 实盘服务，检查是否启动成功。
#
# 用法（需 root）:
#   sudo bash user_data/bitget_dynamic_sell/reset.sh            # 启动/重启当前已启用/运行的币种
#   sudo bash user_data/bitget_dynamic_sell/reset.sh btc        # 只处理 btc
#   sudo bash user_data/bitget_dynamic_sell/reset.sh btc eth    # 处理 btc 与 eth
#   sudo bash user_data/bitget_dynamic_sell/reset.sh all        # 处理全部已发现币种
#
# 说明:
# - 启动/重启前会校验 3 份 live 配置 JSON、策略/模块 Python 语法，并把配置权限收紧为 600；
# - start_live.sh 会用最新 live 配置重新生成运行时配置（.runtime_config_bitget_dynamic_<coin>_live.json）；
# - 启动/重启后会等待进程 active 并探测本地 API /api/v1/ping，最后打印每个币种是否成功；
# - 会同时启用服务与数据定时器的开机自启；
# - 重启进程不会平掉 Bitget 已开持仓；入场闸门只在每日 UTC 00:00~02:00（北京 08:00~10:00）窗口首次建仓。
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${APP_DIR:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
cd "$ROOT" || exit 1

PY="$ROOT/.venv/bin/python"
CFG_DIR="$ROOT/user_data/bitget_dynamic_sell"
LOG_DIR="$ROOT/logs"
UNIT_DIR="${DS_UNIT_DIR:-/etc/systemd/system}"
SERVICE_TMPL="freqtrade-bitget-dynamic@.service"
DATA_TIMER_TMPL="freqtrade-bitget-dynamic-data@.timer"
WAIT_SECS="${DS_RESET_WAIT_SECS:-45}"

usage() {
    awk 'NR > 1 && /^#/ {sub(/^# ?/, ""); print; next} NR > 1 {exit}' "$0"
}

die() { echo "[错误] $*" >&2; exit 1; }

if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then
    usage
    exit 0
fi

# 1. 权限检查
if [ "$(id -u)" -ne 0 ]; then
    die "需要 root 权限，请执行: sudo bash $0 $*"
fi
command -v systemctl >/dev/null 2>&1 || die "未找到 systemctl，本脚本仅支持 systemd 环境"
[ -x "$PY" ] || die "未找到 Python 虚拟环境: $PY（请先执行 install_linux.sh）"
[ -f "$CFG_DIR/BitgetDynamicSell.py" ] || die "未找到策略文件: $CFG_DIR/BitgetDynamicSell.py"
[ -f "$ROOT/scripts/bitget_dynamic_sell/prepare_runtime_config.py" ] || die "未找到运行时配置脚本"

# 2. 发现币种
discover_coins() {
    local f name
    for f in "$CFG_DIR"/config_bitget_dynamic_1d_*_live.json; do
        [ -e "$f" ] || continue
        name="$(basename "$f")"
        name="${name#config_bitget_dynamic_1d_}"
        name="${name%_live.json}"
        printf '%s\n' "$name"
    done | sort -u
}
ALL_COINS="$(discover_coins)"
[ -n "$ALL_COINS" ] || die "未发现配置文件: $CFG_DIR/config_bitget_dynamic_1d_*_live.json"

is_known_coin() { printf '%s\n' "$ALL_COINS" | grep -qx -- "$1"; }

expand_coins() {
    local c
    for c in "$@"; do
        if [ "$c" = "all" ]; then
            printf '%s\n' "$ALL_COINS"
        else
            printf '%s\n' "$c"
        fi
    done | awk 'NF && !seen[$0]++'
}

# 3. 选择要重启的币种：命令行指定 > 当前已启用/运行的币种
if [ "$#" -gt 0 ]; then
    SELECTED="$(expand_coins "$@")"
else
    selected=()
    for c in $ALL_COINS; do
        if systemctl is-enabled --quiet "freqtrade-bitget-dynamic@${c}.service" 2>/dev/null \
            || systemctl is-active --quiet "freqtrade-bitget-dynamic@${c}.service" 2>/dev/null; then
            selected+=("$c")
        fi
    done
    if [ "${#selected[@]}" -eq 0 ]; then
        die "没有检测到已启用的币种服务，请明确指定币种: sudo bash $0 $(printf '%s ' $ALL_COINS | sed 's/ $//')"
    fi
    SELECTED="$(printf '%s\n' "${selected[@]}")"
fi

for c in $SELECTED; do
    is_known_coin "$c" || die "未知币种: $c（已发现: $(printf '%s ' $ALL_COINS | sed 's/ $//')）"
done

# 4. 公共校验（任意一项失败则不重启，保留旧进程）
echo "========================================"
echo "BitgetDynamicSell 重启前检查（$(date '+%Y-%m-%d %H:%M:%S %Z')）"
echo "仓库: $ROOT"
echo "========================================"

echo "[1/4] 校验策略与模块 Python 语法 ..."
if ! "$PY" -m py_compile \
        "$CFG_DIR/BitgetDynamicSell.py" \
        "$CFG_DIR/features.py" \
        "$CFG_DIR/exits.py" \
        "$CFG_DIR/models.py" \
        "$CFG_DIR/live_data.py" \
        "$CFG_DIR/entry_gate.py" \
        "$CFG_DIR/alerting.py" \
        "$CFG_DIR/history.py" \
        "$ROOT/scripts/bitget_dynamic_sell/prepare_runtime_config.py" \
        "$ROOT/scripts/bitget_dynamic_sell/live_data_daemon.py" \
        "$ROOT/scripts/bitget_dynamic_sell/update_live_data.py"; then
    die "Python 语法检查失败，请先修复代码后再重启（旧进程未改动）"
fi
echo "      语法检查通过"

echo "[2/4] 校验 live 配置 JSON 与权限 ..."
for c in $SELECTED; do
    cfg="$CFG_DIR/config_bitget_dynamic_1d_${c}_live.json"
    [ -f "$cfg" ] || die "未找到配置文件: $cfg"
    chmod 600 "$cfg" 2>/dev/null || true
    if ! "$PY" - "$cfg" <<'PYEOF'
import json, sys
p = sys.argv[1]
with open(p, encoding="utf-8") as f:
    d = json.load(f)
required = ("exchange", "stake_amount", "api_server", "ds_coin", "ds_symbol", "ds_model_root")
missing = [k for k in required if k not in d]
if missing:
    raise SystemExit(f"缺少必需字段: {', '.join(missing)}")
if not d.get("exchange", {}).get("key") or not d.get("exchange", {}).get("secret"):
    raise SystemExit("exchange.key / exchange.secret 为空")
if not str(d.get("exchange", {}).get("password") or "").strip():
    raise SystemExit("exchange.password（Bitget Passphrase）为空")
if str(d.get("margin_mode", "")).lower() != "isolated":
    raise SystemExit(f"margin_mode 必须为 isolated（当前 {d.get('margin_mode')!r}）")
if d.get("strategy") != "BitgetDynamicSell":
    raise SystemExit(f"strategy 必须为 BitgetDynamicSell（当前 {d.get('strategy')!r}）")
port = d.get("api_server", {}).get("listen_port")
if not isinstance(port, int) or not (1 <= port <= 65535):
    raise SystemExit(f"api_server.listen_port 非法: {port!r}")
PYEOF
    then
        die "配置校验失败: $cfg（旧进程未改动）"
    fi
    echo "      $c 配置有效: $cfg"
done

echo "[3/4] 检查 systemd 单元 ..."
for u in "$SERVICE_TMPL" "$DATA_TIMER_TMPL"; do
    if [ ! -f "$UNIT_DIR/$u" ]; then
        die "缺少 systemd 单元 $UNIT_DIR/$u，请先安装：sudo cp $CFG_DIR/systemd/freqtrade-bitget-dynamic* $UNIT_DIR/ && sudo systemctl daemon-reload"
    fi
done
systemctl daemon-reload || true

# 5. 逐币种重启并校验
api_port_of() {
    "$PY" - "$1" <<'PYEOF'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
print(int(d.get("api_server", {}).get("listen_port", 0) or 0))
PYEOF
}

api_up() {
    local port="$1"
    "$PY" - "$port" <<'PYEOF' >/dev/null 2>&1
import sys, urllib.request
port = int(sys.argv[1])
# 显式禁用代理，避免 shell 里的 http_proxy 干扰本地探测
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with opener.open(f"http://127.0.0.1:{port}/api/v1/ping", timeout=2) as r:
    raise SystemExit(0 if r.status == 200 else 1)
PYEOF
}

echo "[4/4] 重启服务 ..."
fail_coins=()
declare -A RESULT
for c in $SELECTED; do
    unit="freqtrade-bitget-dynamic@${c}.service"
    timer="freqtrade-bitget-dynamic-data@${c}.timer"
    cfg="$CFG_DIR/config_bitget_dynamic_1d_${c}_live.json"
    port="$(api_port_of "$cfg")"
    echo "  - ${c}: 重启 ${unit}（API 端口 ${port}）..."

    t0=$(date +%s)
    if ! systemctl restart "$unit"; then
        RESULT["$c"]="失败（systemctl restart 返回非 0）"
        fail_coins+=("$c")
        echo "      [失败] $c 重启命令执行失败"
        continue
    fi
    # 定时器若未启用则启用（正常应已启用）；服务同时启用开机自启
    systemctl enable --now "$timer" >/dev/null 2>&1 || true
    systemctl enable "$unit" >/dev/null 2>&1 || true

    ok=0 pid="" reason=""
    while [ $(( $(date +%s) - t0 )) -lt "$WAIT_SECS" ]; do
        if ! systemctl is-active --quiet "$unit"; then
            reason="服务进程未保持 active"
        else
            pid="$(systemctl show -p MainPID --value "$unit" 2>/dev/null || true)"
            if [ -n "$pid" ] && [ "$pid" != "0" ] && api_up "$port"; then
                ok=1
                break
            fi
            reason="等待进程/API 就绪中"
        fi
        sleep 1
    done
    elapsed=$(( $(date +%s) - t0 ))

    if [ "$ok" -eq 1 ]; then
        RESULT["$c"]="成功"
        echo "      [成功] ${c} 重启成功：PID=${pid}，API 127.0.0.1:${port} 已响应，耗时 ${elapsed}s"
        echo "             日志: $LOG_DIR/ds_bitget_${c}_live_stdout.log（错误: ds_bitget_${c}_live_stderr.log）"
        echo "             关键日志: $LOG_DIR/dynamic_sell/ds_bitget_${c}_live.log"
        # 打印本次启动的关键行（如有）
        if [ -f "$LOG_DIR/ds_bitget_${c}_live_stdout.log" ]; then
            echo "             最近启动摘要:"
            tail -n 120 "$LOG_DIR/ds_bitget_${c}_live_stdout.log" 2>/dev/null \
                | grep -E "\[MODEL\]|\[DATA\] 模型有效期|\[ACCOUNT\] 余额|\[DATA\] 日线K线|Traceback|ERROR" \
                | tail -n 4 | sed 's/^/               /' || true
        fi
    else
        RESULT["$c"]="失败（${reason:-启动超时}）"
        fail_coins+=("$c")
        echo "      [失败] ${c} 重启未成功：${reason:-启动超时}（耗时 ${elapsed}s）"
        echo "             ---- systemctl status（末尾）----"
        systemctl status "$unit" --no-pager -l 2>&1 | tail -n 12 | sed 's/^/             /' || true
        echo "             ---- journalctl（最近 15 行）----"
        journalctl -u "$unit" -n 15 --no-pager 2>&1 | sed 's/^/             /' || true
        if [ -f "$LOG_DIR/ds_bitget_${c}_live_stderr.log" ]; then
            echo "             ---- stderr 日志（最近 10 行）----"
            tail -n 10 "$LOG_DIR/ds_bitget_${c}_live_stderr.log" 2>/dev/null | sed 's/^/             /' || true
        fi
    fi
done

# 6. 汇总
echo "========================================"
printf '%-6s %-28s %-10s %s\n' "COIN" "RESULT" "PID" "API"
for c in $SELECTED; do
    unit="freqtrade-bitget-dynamic@${c}.service"
    cfg="$CFG_DIR/config_bitget_dynamic_1d_${c}_live.json"
    port="$(api_port_of "$cfg")"
    pid="$(systemctl show -p MainPID --value "$unit" 2>/dev/null || true)"
    if [ "${RESULT[$c]:-}" = "成功" ]; then
        api_txt="http://127.0.0.1:${port} 正常"
    else
        api_txt="http://127.0.0.1:${port} 异常"
    fi
    printf '%-6s %-28s %-10s %s\n' "${c^^}" "${RESULT[$c]:-未知}" "${pid:-0}" "$api_txt"
done
if [ "${#fail_coins[@]}" -gt 0 ]; then
    echo "[结果] 失败币种: ${fail_coins[*]}（其余成功币种不受影响；先查看上面的日志定位）"
    echo "提示：重启只影响进程，不会平掉 Bitget 已开持仓。"
    exit 1
fi
echo "[结果] 全部处理成功"
echo "提示：重启只影响进程，不会平掉 Bitget 已开持仓；入场闸门仅在每日 UTC 00:00~02:00（北京 08:00~10:00）允许首次建仓。"
exit 0
