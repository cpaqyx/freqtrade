#!/usr/bin/env bash
# 停止当前全部 DynamicSell 实盘策略（10 个币种策略服务 + 对应每日数据定时器）
#
# 覆盖范围（按仓库中实际存在的 live 配置自动发现，与 check_live_health.sh 一致）：
#   Binance : freqtrade-btc-dynamic.service + freqtrade-btc-data.timer
#             freqtrade-other-dynamic@{eth,bnb,sol}.service + freqtrade-other-dynamic-data@{eth,bnb,sol}.timer
#   HTX     : freqtrade-htx-dynamic@{btc,eth,sol}.service + freqtrade-htx-dynamic-data@{btc,eth,sol}.timer
#   Bitget  : freqtrade-bitget-dynamic@{btc,eth,sol}.service + freqtrade-bitget-dynamic-data@{btc,eth,sol}.timer
#
# 说明：
# - 仅执行 systemctl stop，不取消开机自启（enabled 状态保持不变，随后可用 dynamic_sell_start_all.sh 恢复）；
# - 不会平仓：停止进程不影响交易所已有持仓（但本地动态止损轮询会暂停，建议避开 08:00~10:00 入场窗口）；
# - 不操作 freqtrade webserver 等其他服务；
# - 停止后会检查是否仍有残留的 freqtrade trade 进程。
#
# 用法（服务器 /opt/git/freqtrade 下执行，非 root 会自动 sudo）：
#   bash scripts/dynamic_sell_stop_all.sh
#   bash scripts/dynamic_sell_stop_all.sh --wait 60   # 单个服务停止等待秒数（默认 45）
#
# 退出码：0=全部已停止，1=有服务仍处于活动/停止失败，2=参数/环境错误。
set -uo pipefail

ORIG_ARGS=("$@")
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT_PATH="$SCRIPT_DIR/$(basename "${BASH_SOURCE[0]}")"
ROOT="${APP_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)}"
STOP_WAIT="${DS_STOP_WAIT_SECS:-45}"

usage() {
    awk 'NR > 1 && /^#/ {sub(/^# ?/, ""); print; next} NR > 1 {exit}' "$0"
}

die() { echo "[错误] $*" >&2; exit 2; }

while [ "$#" -gt 0 ]; do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        --wait)
            [ "$#" -ge 2 ] || die "--wait 需要秒数"
            STOP_WAIT="$2"; shift 2 ;;
        --wait=*) STOP_WAIT="${1#*=}"; shift ;;
        *) die "未知参数: $1（--help 查看用法）" ;;
    esac
done

case "$STOP_WAIT" in
    ''|*[!0-9]*) die "--wait 必须是非负整数秒" ;;
esac

if [ "$(id -u)" -ne 0 ]; then
    if command -v sudo >/dev/null 2>&1; then
        echo "[信息] 停止 systemd 服务需要 root，改用 sudo 重新执行 ..."
        exec sudo env APP_DIR="$ROOT" DS_STOP_WAIT_SECS="$STOP_WAIT" bash "$SCRIPT_PATH" "${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"}"
    fi
    die "需要 root 权限，请执行: sudo bash $SCRIPT_PATH"
fi

command -v systemctl >/dev/null 2>&1 || die "未找到 systemctl，本脚本仅支持 systemd 环境"
ROOT="$(cd "$ROOT" 2>/dev/null && pwd)" || die "仓库目录不存在: $ROOT"

# ---------- 发现策略单元 ----------
# 每行格式：service|timer|label
discover_entries() {
    if [ -f "$ROOT/user_data/config_btc_dynamic_1d_live.json" ]; then
        printf 'freqtrade-btc-dynamic.service|freqtrade-btc-data.timer|Binance BTC (BtcDynamicSell)\n'
    fi
    local f name coin ex
    local old_nullglob
    shopt -s nullglob
    for f in "$ROOT"/user_data/config_other_dynamic_1d_*_live.json; do
        name="$(basename "$f")"
        coin="${name#config_other_dynamic_1d_}"
        coin="${coin%_live.json}"
        printf 'freqtrade-other-dynamic@%s.service|freqtrade-other-dynamic-data@%s.timer|Binance %s (OtherDynamicSell)\n' \
            "$coin" "$coin" "${coin^^}"
    done
    local ex_label
    for ex in htx bitget; do
        case "$ex" in
            htx) ex_label="HTX" ;;
            *) ex_label="Bitget" ;;
        esac
        for f in "$ROOT"/user_data/${ex}_dynamic_sell/config_${ex}_dynamic_1d_*_live.json; do
            name="$(basename "$f")"
            coin="${name#config_${ex}_dynamic_1d_}"
            coin="${coin%_live.json}"
            printf 'freqtrade-%s-dynamic@%s.service|freqtrade-%s-dynamic-data@%s.timer|%s %s\n' \
                "$ex" "$coin" "$ex" "$coin" "$ex_label" "${coin^^}"
        done
    done
    shopt -u nullglob
}

mapfile -t ENTRIES < <(discover_entries)
if [ "${#ENTRIES[@]}" -eq 0 ]; then
    die "未发现任何 DynamicSell live 配置（user_data 下配置是否已就位？）"
fi

declare -a SERVICES=() TIMERS=() LABELS=()
for line in "${ENTRIES[@]}"; do
    IFS='|' read -r svc tmr label <<<"$line"
    SERVICES+=("$svc")
    TIMERS+=("$tmr")
    LABELS+=("$label")
done

echo "======================================================================"
echo " DynamicSell 全部策略停止"
echo " 时间: $(date '+%Y-%m-%d %H:%M:%S %Z') | 主机: $(hostname)"
echo " 仓库: $ROOT"
echo " 策略数: ${#SERVICES[@]}（同时停止对应数据定时器）"
echo "======================================================================"

unit_exists() {
    systemctl show -p LoadState --value "$1" 2>/dev/null | grep -qv '^not-found$'
}

unit_active() {
    systemctl is-active --quiet "$1" 2>/dev/null
}

# ---------- 停止定时器（先停，避免迁移/重启期间触发数据更新） ----------
echo "[1/3] 停止数据定时器 ..."
for tmr in "${TIMERS[@]}"; do
    if ! unit_exists "$tmr"; then
        echo "   - [跳过] $tmr（未安装）"
        continue
    fi
    if unit_active "$tmr"; then
        systemctl stop "$tmr" 2>&1 | sed 's/^/       /' || true
        echo "   - [已停止] $tmr"
    else
        echo "   - [无需操作] $tmr（当前已停止）"
    fi
done

# ---------- 停止策略服务 ----------
echo "[2/3] 停止策略服务 ..."
declare -a FAILURES=()
for i in "${!SERVICES[@]}"; do
    svc="${SERVICES[$i]}"
    label="${LABELS[$i]}"
    if ! unit_exists "$svc"; then
        echo "   - [跳过] $label：$svc 未安装"
        continue
    fi
    if ! unit_active "$svc"; then
        echo "   - [无需操作] $label：$svc 当前未运行"
        continue
    fi
    echo "   - 正在停止 $label：$svc ..."
    if ! systemctl stop "$svc" 2>&1 | sed 's/^/       /'; then
        FAILURES+=("$label（systemctl stop 返回失败）")
        continue
    fi
done

# ---------- 等待并校验 ----------
echo "[3/3] 校验停止状态（最多等待 ${STOP_WAIT}s）..."
deadline=$(( $(date +%s) + STOP_WAIT ))
while :; do
    pending=0
    for svc in "${SERVICES[@]}"; do
        if unit_exists "$svc" && unit_active "$svc"; then
            pending=1
            break
        fi
    done
    [ "$pending" -eq 0 ] && break
    [ "$(date +%s)" -ge "$deadline" ] && break
    sleep 1
done

declare -a STILL_ACTIVE=()
printf ' %-34s %-10s %-8s %s\n' "STRATEGY" "SERVICE" "STATE" "PID"
for i in "${!SERVICES[@]}"; do
    svc="${SERVICES[$i]}"
    label="${LABELS[$i]}"
    if ! unit_exists "$svc"; then
        state="not-found"; pid="-"
    elif unit_active "$svc"; then
        state="active"; pid="$(systemctl show -p MainPID --value "$svc" 2>/dev/null || echo '?')"
        STILL_ACTIVE+=("$label：$svc（PID=$pid）")
    else
        state="inactive"; pid="0"
    fi
    printf ' %-34s %-10s %-8s %s\n' "$label" "${svc}" "$state" "$pid"
done

if [ "${#STILL_ACTIVE[@]}" -gt 0 ]; then
    echo "----------------------------------------------------------------------"
    echo "[失败] 以下服务仍未停止：" >&2
    for x in "${STILL_ACTIVE[@]}"; do echo "  - $x" >&2; done
    echo "       请排查: systemctl status <unit> / journalctl -u <unit> -n 50" >&2
fi
if [ "${#FAILURES[@]}" -gt 0 ]; then
    echo "[失败] 以下服务停止命令报错：" >&2
    for x in "${FAILURES[@]}"; do echo "  - $x" >&2; done
fi

# 残留的 freqtrade trade 进程检查（可能包含未纳入 systemd 的手工/dry-run 进程）
LEFTOVER=""
if command -v pgrep >/dev/null 2>&1; then
    LEFTOVER="$(pgrep -af 'freqtrade( |.* )trade' 2>/dev/null || true)"
fi

echo "======================================================================"
if [ "${#STILL_ACTIVE[@]}" -eq 0 ] && [ "${#FAILURES[@]}" -eq 0 ]; then
    if [ -n "$LEFTOVER" ]; then
        echo "[提示] 全部 ${#SERVICES[@]} 个 systemd 策略服务已停止，但检测到以下残留进程（可能是手工启动或 dry-run）："
        printf '%s\n' "$LEFTOVER" | sed 's/^/  - /'
        echo "       如需彻底停止请人工确认后处理；若为实盘进程请务必停止后再迁移关键日志。"
    else
        echo "[完成] 全部 ${#SERVICES[@]} 个策略服务及对应数据定时器已停止（开机自启状态未改动，持仓不受影响）。"
        echo "       下一步可执行: sudo bash $ROOT/scripts/migrate_keylogs.sh --dry-run"
    fi
    exit 0
fi

echo "[结果] 停止未完全成功，请先处理上面的失败项。" >&2
exit 1
