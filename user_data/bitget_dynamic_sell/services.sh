#!/usr/bin/env bash
# BitgetDynamicSell Linux systemd 按币种启停脚本（只操作明确选择的币种，不会自动启动其他币种）
#
# 用法:
#   sudo bash user_data/bitget_dynamic_sell/services.sh start btc          # 仅启动 btc（实盘 + 数据定时器）
#   sudo bash user_data/bitget_dynamic_sell/services.sh start btc eth      # 启动 btc 与 eth
#   sudo bash user_data/bitget_dynamic_sell/services.sh start all          # 启动全部已发现币种
#   sudo bash user_data/bitget_dynamic_sell/services.sh stop  sol          # 停止 sol 并取消开机自启
#   sudo bash user_data/bitget_dynamic_sell/services.sh restart btc
#        bash user_data/bitget_dynamic_sell/services.sh status [btc ...]   # 查看状态（不指定币种则显示全部）
#
# 动作: start | stop | restart | status
# 币种: 自动发现 user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_<coin>_live.json；可用 btc / eth / sol / all
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${APP_DIR:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
cd "$ROOT"

UNIT_DIR="${DS_UNIT_DIR:-/etc/systemd/system}"
SERVICE_TMPL="freqtrade-bitget-dynamic@.service"
DATA_SERVICE_TMPL="freqtrade-bitget-dynamic-data@.service"
DATA_TIMER_TMPL="freqtrade-bitget-dynamic-data@.timer"

usage() {
    awk 'NR > 1 && /^#/ {sub(/^# ?/, ""); print; next} NR > 1 {exit}' "$0"
}

discover_coins() {
    local f name
    for f in "$ROOT"/user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_*_live.json; do
        [ -e "$f" ] || continue
        name="$(basename "$f")"
        name="${name#config_bitget_dynamic_1d_}"
        name="${name%_live.json}"
        printf '%s\n' "$name"
    done | sort -u
}

ALL_COINS="$(discover_coins || true)"

is_known_coin() {
    local c="$1"
    printf '%s\n' "$ALL_COINS" | grep -qx -- "$c"
}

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

check_units_installed() {
    local missing=()
    for u in "$SERVICE_TMPL" "$DATA_SERVICE_TMPL" "$DATA_TIMER_TMPL"; do
        [ -f "$UNIT_DIR/$u" ] || missing+=("$u")
    done
    if [ "${#missing[@]}" -gt 0 ]; then
        echo "[错误] 缺少 systemd 单元文件: ${missing[*]}" >&2
        echo "       请先安装：" >&2
        echo "       sudo cp $ROOT/user_data/bitget_dynamic_sell/systemd/freqtrade-bitget-dynamic* $UNIT_DIR/" >&2
        echo "       sudo systemctl daemon-reload" >&2
        exit 1
    fi
}

require_root() {
    if [ "$(id -u)" -ne 0 ]; then
        echo "[错误] 该操作需要 root，请使用: sudo bash $0 $*" >&2
        exit 1
    fi
}

unit_state() {
    # 输出 "active(enabled)" 形式的状态；单元未加载/未安装也不报错
    local unit="$1" active enabled
    if systemctl is-active --quiet "$unit" 2>/dev/null; then active="active"; else active="inactive"; fi
    if systemctl is-enabled --quiet "$unit" 2>/dev/null; then enabled="enabled"; else enabled="disabled"; fi
    printf '%s(%s)' "$active" "$enabled"
}

show_status() {
    local coins="$1" c svc timer
    printf '%-6s %-20s %-20s\n' "COIN" "SERVICE" "DATA_TIMER"
    for c in $coins; do
        svc="freqtrade-bitget-dynamic@${c}.service"
        timer="freqtrade-bitget-dynamic-data@${c}.timer"
        printf '%-6s %-20s %-20s\n' "${c^^}" "$(unit_state "$svc")" "$(unit_state "$timer")"
    done
}

start_one() {
    local c="$1" failed=0
    systemctl enable --now "freqtrade-bitget-dynamic@${c}.service" || failed=1
    systemctl enable --now "freqtrade-bitget-dynamic-data@${c}.timer" || failed=1
    if [ "$failed" -eq 0 ]; then
        echo "[已启动] $c（freqtrade-bitget-dynamic@${c}.service + 数据定时器）"
    else
        echo "[失败] $c 启动失败，请查看: journalctl -u freqtrade-bitget-dynamic@${c}.service -n 50" >&2
    fi
    return "$failed"
}

stop_one() {
    local c="$1" failed=0
    systemctl disable --now "freqtrade-bitget-dynamic-data@${c}.timer" || failed=1
    systemctl disable --now "freqtrade-bitget-dynamic@${c}.service" || failed=1
    if [ "$failed" -eq 0 ]; then
        echo "[已停止] $c（已停止服务并取消开机自启）"
    else
        echo "[警告] $c 停止过程中有错误，请检查: systemctl status freqtrade-bitget-dynamic@${c}.service" >&2
    fi
    return "$failed"
}

restart_one() {
    local c="$1" failed=0
    systemctl enable "freqtrade-bitget-dynamic@${c}.service" || failed=1
    systemctl enable "freqtrade-bitget-dynamic-data@${c}.timer" || failed=1
    systemctl restart "freqtrade-bitget-dynamic@${c}.service" || failed=1
    systemctl restart "freqtrade-bitget-dynamic-data@${c}.timer" || failed=1
    if [ "$failed" -eq 0 ]; then
        echo "[已重启] $c"
    else
        echo "[失败] $c 重启失败，请查看: journalctl -u freqtrade-bitget-dynamic@${c}.service -n 50" >&2
    fi
    return "$failed"
}

main() {
    local action="${1:-}" coins_raw=()
    if [ -z "$action" ] || [ "$action" = "-h" ] || [ "$action" = "--help" ]; then
        usage
        exit 0
    fi
    case "$action" in
        start|stop|restart|status) ;;
        *) echo "[错误] 未知动作: $action" >&2; usage >&2; exit 2 ;;
    esac
    shift || true
    coins_raw=("$@")

    if [ -z "$ALL_COINS" ]; then
        echo "[错误] 未发现配置文件 user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_*_live.json" >&2
        echo "       请先将对应币种的 live 配置复制到 $ROOT/user_data/bitget_dynamic_sell/ 并 chmod 600" >&2
        exit 1
    fi

    if [ "$action" = "status" ] && [ "${#coins_raw[@]}" -eq 0 ]; then
        coins_raw=("all")
    fi
    if [ "${#coins_raw[@]}" -eq 0 ]; then
        echo "[错误] 请明确指定要${action}的币种（可用: $(printf '%s ' $ALL_COINS | sed 's/ $//') 或 all）" >&2
        usage >&2
        exit 2
    fi

    local selected c bad=0
    selected="$(expand_coins "${coins_raw[@]}")"
    for c in $selected; do
        if ! is_known_coin "$c"; then
            echo "[错误] 未知币种: $c（已发现: $(printf '%s ' $ALL_COINS | sed 's/ $//')）" >&2
            bad=1
        fi
    done
    [ "$bad" -eq 0 ] || exit 2

    case "$action" in
        status)
            show_status "$selected"
            ;;
        start|restart)
            require_root "$action" "${coins_raw[@]}"
            check_units_installed
            local failed=0
            for c in $selected; do
                if [ "$action" = "start" ]; then start_one "$c" || failed=1; else restart_one "$c" || failed=1; fi
            done
            if [ "$action" = "start" ]; then
                echo "[提示] 未选择的币种不会启动；查看全部状态: bash $0 status"
            fi
            exit "$failed"
            ;;
        stop)
            require_root stop "${coins_raw[@]}"
            local failed=0
            for c in $selected; do stop_one "$c" || failed=1; done
            exit "$failed"
            ;;
    esac
}

main "$@"
