#!/usr/bin/env bash
# 日志统一命名迁移脚本：把本次 10 个策略相关的日志/锁/状态文件统一为 ds_<exchange>_<coin>_xxxx
#
# 目录：logs/dynamic_sell/ 目录名保持不变，仅重命名其中的关键日志文件；其余文件仍在 logs/ 下原地重命名。
# 范围：仅 Binance(BTC/ETH/BNB/SOL)、HTX(BTC/ETH/SOL)、Bitget(BTC/ETH/SOL) 10 个策略相关文件：
#   logs/：
#     live_stdout.log / live_stderr.log -> ds_binance_btc_live_stdout.log / ds_binance_btc_live_stderr.log
#     data_update.log -> ds_binance_btc_data_update.log
#     btc_live_data.log -> ds_binance_btc_live_data.log
#     btc_dynamic_live.lock -> ds_binance_btc_live.lock
#     other_<coin>_live_stdout.log / _live_stderr.log -> ds_binance_<coin>_live_stdout.log / _live_stderr.log
#     other_<coin>_data_update.log -> ds_binance_<coin>_data_update.log
#     other_dynamic_<coin>_live_data.log -> ds_binance_<coin>_live_data.log
#     other_dynamic_<coin>_live.lock -> ds_binance_<coin>_live.lock
#     <ex>_<coin>_live_stdout.log / _live_stderr.log -> ds_<ex>_<coin>_live_stdout.log / _live_stderr.log
#     <ex>_<coin>_data_update.log -> ds_<ex>_<coin>_data_update.log
#     <ex>_dynamic_<coin>_live_data.log -> ds_<ex>_<coin>_live_data.log
#     <ex>_dynamic_<coin>_live.lock -> ds_<ex>_<coin>_live.lock
#   logs/dynamic_sell/：
#     <ex>_<coin>_{live|dryrun}.log、轮转 .YYYY-MM-DD.log、.log.state.json、.log.lock -> ds_<ex>_<coin>_...
#   另兼容尚未迁移到子目录的旧关键日志：logs/key_<coin>_* -> logs/dynamic_sell/ds_binance_<coin>_*，
#   logs/{htx,bitget}_<coin>_{live|dryrun}.* -> logs/dynamic_sell/ds_{htx|bitget}_<coin>_*
#
# 不处理：无关文件（webserver_*、download_*、旧备份、脚本、tmp/ 等），不修改文件内容。
#
# 用法（服务器 /opt/git/freqtrade 下，请先停止全部策略服务与数据定时器）：
#   sudo bash scripts/migrate_logs_ds_prefix.sh --dry-run    # 仅预览，不移动任何文件
#   sudo bash scripts/migrate_logs_ds_prefix.sh              # 执行迁移
#   sudo bash scripts/migrate_logs_ds_prefix.sh --force      # 跳过运行中服务检查（不推荐）
#
# 选项：
#   --dry-run             只打印将要执行的操作，不修改文件
#   --root DIR            指定仓库目录（默认脚本上一级目录）
#   --force               服务/定时器仍在运行时也继续（默认拒绝执行）
#   -h, --help            显示本帮助
#
# 冲突规则：目标文件已存在且源文件也存在时，不覆盖、不合并，记录冲突并保留两个文件，最终退出码 2。
# 幂等：已符合 ds_ 命名或已无旧文件的，重复执行不会产生变化。
# 退出码：0=成功，1=参数/环境错误，2=存在冲突或移动失败。
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${APP_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)}"
DRY_RUN=0
FORCE=0

usage() {
    awk 'NR > 1 && /^#/ {sub(/^# ?/, ""); print; next} NR > 1 {exit}' "$0"
}

die() { echo "[错误] $*" >&2; exit 1; }

while [ "$#" -gt 0 ]; do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        --dry-run) DRY_RUN=1; shift ;;
        --force) FORCE=1; shift ;;
        --root)
            [ "$#" -ge 2 ] || die "--root 需要目录参数"
            ROOT="$2"; shift 2 ;;
        --root=*) ROOT="${1#*=}"; shift ;;
        *) die "未知参数: $1（--help 查看用法）" ;;
    esac
done

ROOT="$(cd "$ROOT" 2>/dev/null && pwd)" || die "仓库目录不存在: $ROOT"
SRC="$ROOT/logs"
DST="$SRC/dynamic_sell"

[ -d "$SRC" ] || die "未找到日志目录: $SRC"
[ -f "$ROOT/pyproject.toml" ] || echo "[警告] $ROOT 下未找到 pyproject.toml，请确认 --root 指向 freqtrade 仓库根目录"

# ---------- 1. 运行中的策略服务 / 数据定时器检查 ----------
active_units() {
    command -v systemctl >/dev/null 2>&1 || return 0
    {
        systemctl list-units --type=service --state=active --no-legend 'freqtrade-*.service' 2>/dev/null
        systemctl list-units --type=timer --state=active --no-legend 'freqtrade-*.timer' 2>/dev/null
    } | awk '{print $1}' \
      | grep -E '^(freqtrade-btc-(dynamic|data)\.service|freqtrade-btc-data\.timer|freqtrade-(other|htx|bitget)-dynamic(-data)?@(btc|eth|bnb|sol)\.(service|timer))$' \
      | sort -u || true
}

RUNNING="$(active_units)"
if [ -n "$RUNNING" ] && [ "$FORCE" -ne 1 ]; then
    echo "[错误] 检测到以下策略服务/数据定时器仍在运行，请先停止后再迁移（避免运行中重命名锁/日志文件）：" >&2
    printf '%s\n' "$RUNNING" | sed 's/^/  - /' >&2
    echo "       可执行: sudo bash $ROOT/scripts/dynamic_sell_stop_all.sh" >&2
    echo "       或在确认安全后追加 --force（不推荐）" >&2
    exit 1
fi

MODE_NOTE=""
[ "$DRY_RUN" -eq 1 ] && MODE_NOTE="（预览模式，不修改文件）"
echo "======================================================================"
echo " 日志统一命名迁移（ds_<exchange>_<coin>_xxxx）${MODE_NOTE}"
echo " 仓库: $ROOT"
echo " 目录: $SRC（关键日志在 $DST，目录名不变）"
echo " 时间: $(date '+%Y-%m-%d %H:%M:%S %Z')"
if [ -n "$RUNNING" ] && [ "$FORCE" -eq 1 ]; then
    echo " [警告] --force 已跳过运行检查，以下单元仍在运行："
    printf '%s\n' "$RUNNING" | sed 's/^/   - /'
fi
echo "======================================================================"

if [ ! -d "$DST" ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
        echo "[预览] 目标目录不存在，正式执行时将创建: $DST"
    else
        mkdir -p "$DST" || die "无法创建目标目录: $DST"
        echo "[创建] $DST"
    fi
fi

# ---------- 2. 迁移基础函数 ----------
moved=0
conflicts=0
failed=0
conflict_list=()

rename_one() {
    local src="$1" dst="$2"
    [ -e "$src" ] || return 0
    [ -f "$src" ] || return 0
    local rel_src="${src#"$ROOT"/}" rel_dst="${dst#"$ROOT"/}"
    if [ -e "$dst" ]; then
        conflicts=$((conflicts + 1))
        conflict_list+=("$rel_src -> $rel_dst")
        echo "[冲突] $rel_src -> $rel_dst（目标已存在，保留新旧文件不覆盖）" >&2
        return 0
    fi
    if [ "$DRY_RUN" -eq 1 ]; then
        echo "[预览] $rel_src -> $rel_dst"
        moved=$((moved + 1))
    else
        if mv -n -- "$src" "$dst" && [ ! -e "$src" ]; then
            echo "[已迁移] $rel_src -> $rel_dst"
            moved=$((moved + 1))
        else
            failed=$((failed + 1))
            echo "[失败] $rel_src 重命名失败" >&2
        fi
    fi
}

map_root() {
    rename_one "$SRC/$1" "$SRC/$2"
}

# 关键日志分组迁移：oldprefix（如 binance_btc） -> newprefix（如 ds_binance_btc）
migrate_key_group() {
    local old="$1" new="$2" from_dir="$3" to_dir="$4"
    local -a patterns=(
        "${old}_live.log"
        "${old}_live."[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].log
        "${old}_live.log.state.json"
        "${old}_live.log.lock"
        "${old}_dryrun.log"
        "${old}_dryrun."[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].log
        "${old}_dryrun.log.state.json"
        "${old}_dryrun.log.lock"
    )
    local pat f base newbase
    shopt -s nullglob
    for pat in "${patterns[@]}"; do
        for f in "$from_dir"/$pat; do
            [ -f "$f" ] || continue
            base="${f##*/}"
            newbase="${new}${base#"${old}"}"
            rename_one "$f" "$to_dir/$newbase"
        done
    done
    shopt -u nullglob
}

# ---------- 3. logs/ 根目录：进程输出 / 数据更新 / 辅助数据 / 单实例锁 ----------
# Binance BTC
map_root "live_stdout.log" "ds_binance_btc_live_stdout.log"
map_root "live_stderr.log" "ds_binance_btc_live_stderr.log"
map_root "data_update.log" "ds_binance_btc_data_update.log"
map_root "btc_live_data.log" "ds_binance_btc_live_data.log"
map_root "btc_dynamic_live.lock" "ds_binance_btc_live.lock"

# Binance ETH / BNB / SOL
for coin in eth bnb sol; do
    map_root "other_dynamic_${coin}_live.lock" "ds_binance_${coin}_live.lock"
    map_root "other_dynamic_${coin}_live_data.log" "ds_binance_${coin}_live_data.log"
    map_root "other_${coin}_live_stdout.log" "ds_binance_${coin}_live_stdout.log"
    map_root "other_${coin}_live_stderr.log" "ds_binance_${coin}_live_stderr.log"
    map_root "other_${coin}_data_update.log" "ds_binance_${coin}_data_update.log"
done

# HTX / Bitget
for ex in htx bitget; do
    for coin in btc eth sol; do
        map_root "${ex}_${coin}_live_stdout.log" "ds_${ex}_${coin}_live_stdout.log"
        map_root "${ex}_${coin}_live_stderr.log" "ds_${ex}_${coin}_live_stderr.log"
        map_root "${ex}_${coin}_data_update.log" "ds_${ex}_${coin}_data_update.log"
        map_root "${ex}_dynamic_${coin}_live.lock" "ds_${ex}_${coin}_live.lock"
        map_root "${ex}_dynamic_${coin}_live_data.log" "ds_${ex}_${coin}_live_data.log"
    done
done

# ---------- 4. 关键日志：已是当前命名但缺 ds_ 前缀的文件 ----------
for coin in btc eth bnb sol; do
    migrate_key_group "binance_${coin}" "ds_binance_${coin}" "$DST" "$DST"
done
for ex in htx bitget; do
    for coin in btc eth sol; do
        migrate_key_group "${ex}_${coin}" "ds_${ex}_${coin}" "$DST" "$DST"
    done
done

# ---------- 5. 兼容尚未迁移到 logs/dynamic_sell/ 的旧关键日志 ----------
for coin in btc eth bnb sol; do
    migrate_key_group "key_${coin}" "ds_binance_${coin}" "$SRC" "$DST"
done
for ex in htx bitget; do
    for coin in btc eth sol; do
        migrate_key_group "${ex}_${coin}" "ds_${ex}_${coin}" "$SRC" "$DST"
    done
done

# ---------- 6. 汇总 ----------
echo "----------------------------------------------------------------------"
if [ "$DRY_RUN" -eq 1 ]; then
    echo "预览结果: 待重命名 ${moved} 个文件 | 冲突 ${conflicts} 个 | 失败 ${failed} 个"
    echo "确认无误后去掉 --dry-run 正式执行。"
else
    echo "迁移结果: 已重命名 ${moved} 个文件 | 冲突 ${conflicts} 个 | 失败 ${failed} 个"
fi
if [ "${#conflict_list[@]}" -gt 0 ]; then
    echo "冲突明细（未覆盖，请人工核对后处理）："
    for c in "${conflict_list[@]}"; do echo "  - $c"; done
fi
echo "说明: 未匹配上述 10 策略日志规则的文件保持不动；logs/dynamic_sell/ 目录名保持不变。"
if [ "$moved" -eq 0 ] && [ "$conflicts" -eq 0 ] && [ "$failed" -eq 0 ]; then
    echo "提示: 未发现需要重命名的旧文件（可能已完成迁移）。"
fi

if [ "$conflicts" -gt 0 ] || [ "$failed" -gt 0 ]; then
    exit 2
fi
exit 0
