#!/usr/bin/env bash
# 关键事件日志迁移脚本：把旧位置/旧命名的关键日志移动到 logs/dynamic_sell/
#
# 旧路径 -> 新路径规则：
#   Binance：logs/key_<coin>_{live|dryrun}*.log[.state.json] -> logs/dynamic_sell/binance_<coin>_{live|dryrun}*.log[.state.json]
#   HTX    ：logs/htx_<coin>_{live|dryrun}*.log[.state.json] -> logs/dynamic_sell/htx_<coin>_{live|dryrun}*.log[.state.json]
#   Bitget ：logs/bitget_<coin>_{live|dryrun}*.log[.state.json] -> logs/dynamic_sell/bitget_<coin>_{live|dryrun}*.log[.state.json]
#   其中 <coin> 为 btc/eth/bnb/sol，轮转文件（.YYYY-MM-DD.log）与当日去重状态（.log.state.json）一并迁移；
#   *.log.lock 不迁移（服务启动后会在新目录自动重建），普通日志（*_stdout.log / *_stderr.log 等）不受影响；
#   user_data/data_*_live/<coin>/keylog_state.json 不迁移。
#
# 用法（服务器 /opt/git/freqtrade 下，请先停止全部策略服务）：
#   sudo bash scripts/migrate_keylogs.sh --dry-run    # 仅预览，不移动任何文件
#   sudo bash scripts/migrate_keylogs.sh              # 执行迁移
#   sudo bash scripts/migrate_keylogs.sh --force      # 跳过“服务仍在运行”检查（不推荐）
#
# 选项：
#   --dry-run             只打印将要执行的操作，不修改文件
#   --root DIR            指定仓库目录（默认脚本上一级目录）
#   --force               服务仍在运行时也继续（默认拒绝执行）
#   -h, --help            显示本帮助
#
# 同名冲突：目标文件不存在则移动；目标文件已存在且内容完全相同则删除旧文件（视为已迁移）；
#           目标文件已存在但内容不同则报错并保留新旧两个文件，不覆盖，最终退出码 2。
#
# 退出码：0=成功，1=参数/环境错误，2=存在冲突或移动失败。
set -uo pipefail

ORIG_ARGS=("$@")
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

# ---------- 1. 运行中的策略服务检查 ----------
active_units() {
    command -v systemctl >/dev/null 2>&1 || return 0
    systemctl list-units --type=service --state=active --no-legend 'freqtrade-*.service' 2>/dev/null \
        | awk '{print $1}' \
        | grep -E '^(freqtrade-btc-dynamic\.service|freqtrade-(other|htx|bitget)-dynamic@.+\.service)$' || true
}

RUNNING="$(active_units)"
if [ -n "$RUNNING" ] && [ "$FORCE" -ne 1 ]; then
    echo "[错误] 检测到以下实盘服务仍在运行，请先停止后再迁移（避免旧路径继续写入/文件被占用）：" >&2
    printf '%s\n' "$RUNNING" | sed 's/^/  - /' >&2
    echo "       可执行: sudo bash $ROOT/scripts/dynamic_sell_stop_all.sh" >&2
    echo "       或在确认安全后追加 --force（不推荐）" >&2
    exit 1
fi

MODE_NOTE=""
[ "$DRY_RUN" -eq 1 ] && MODE_NOTE="（预览模式，不修改文件）"
echo "======================================================================"
echo " 关键事件日志迁移${MODE_NOTE}"
echo " 仓库: $ROOT"
echo " 来源: $SRC"
echo " 目标: $DST"
echo " 时间: $(date '+%Y-%m-%d %H:%M:%S %Z')"
if [ -n "$RUNNING" ] && [ "$FORCE" -eq 1 ]; then
    echo " [警告] --force 已跳过运行检查，以下服务仍在运行："
    printf '%s\n' "$RUNNING" | sed 's/^/   - /'
fi
echo "======================================================================"

if [ ! -d "$DST" ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
        echo "[预览] 将创建目录: $DST"
    else
        mkdir -p "$DST" || die "无法创建目标目录: $DST"
        echo "[创建] $DST"
    fi
fi

# ---------- 2. 逐组匹配并迁移 ----------
moved=0
already=0
conflicts=0
failed=0
conflict_list=()

migrate_group() {
    local old="$1" new="$2"
    local patterns=(
        "${old}_live.log"
        "${old}_live."[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].log
        "${old}_live.log.state.json"
        "${old}_dryrun.log"
        "${old}_dryrun."[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].log
        "${old}_dryrun.log.state.json"
    )
    local pat f base newbase src dst
    shopt -s nullglob
    for pat in "${patterns[@]}"; do
        for f in "$SRC"/$pat; do
            [ -f "$f" ] || continue
            base="${f##*/}"
            newbase="${new}_${base#${old}_}"
            dst="$DST/$newbase"
            src="$f"
            if [ -e "$dst" ]; then
                if cmp -s "$src" "$dst"; then
                    already=$((already + 1))
                    if [ "$DRY_RUN" -eq 1 ]; then
                        echo "[预览] 目标已存在且内容一致，将删除旧文件: logs/$base"
                    else
                        rm -f "$src" && echo "[已迁移] logs/$base（目标已存在且内容一致，已清理旧文件）" && moved=$((moved + 1))
                    fi
                else
                    conflicts=$((conflicts + 1))
                    conflict_list+=("logs/$base -> logs/dynamic_sell/$newbase（内容不同）")
                    echo "[冲突] $base -> dynamic_sell/$newbase（目标已存在且内容不同，保留新旧文件不覆盖）" >&2
                fi
                continue
            fi
            if [ "$DRY_RUN" -eq 1 ]; then
                echo "[预览] logs/$base -> logs/dynamic_sell/$newbase"
                moved=$((moved + 1))
            else
                if mv -n -- "$src" "$dst"; then
                    echo "[已迁移] logs/$base -> logs/dynamic_sell/$newbase"
                    moved=$((moved + 1))
                else
                    failed=$((failed + 1))
                    echo "[失败] logs/$base 移动失败" >&2
                fi
            fi
        done
    done
    shopt -u nullglob
}

# Binance：key_<coin> -> binance_<coin>
for coin in btc eth bnb sol; do
    migrate_group "key_${coin}" "binance_${coin}"
done
# HTX / Bitget：仅移动到子目录，文件名不变
for ex in htx bitget; do
    for coin in btc eth sol; do
        migrate_group "${ex}_${coin}" "${ex}_${coin}"
    done
done

# ---------- 3. 汇总 ----------
echo "----------------------------------------------------------------------"
if [ "$DRY_RUN" -eq 1 ]; then
    echo "预览结果: 待迁移 ${moved} 个文件 | 已一致 ${already} 个 | 冲突 ${conflicts} 个 | 失败 ${failed} 个"
    echo "确认无误后去掉 --dry-run 正式执行。"
else
    echo "迁移结果: 迁移 ${moved} 个文件 | 已一致 ${already} 个 | 冲突 ${conflicts} 个 | 失败 ${failed} 个"
fi
if [ "${#conflict_list[@]}" -gt 0 ]; then
    echo "冲突明细（未覆盖，请人工核对后处理）："
    for c in "${conflict_list[@]}"; do echo "  - $c"; done
fi
echo "说明: 旧 *.log.lock 锁文件未迁移，服务启动后会在 logs/dynamic_sell/ 自动重建；普通日志（stdout/stderr）不受影响。"
if [ ! -d "$DST" ] || [ "$moved" -eq 0 ] && [ "$already" -eq 0 ] && [ "$conflicts" -eq 0 ] && [ "$failed" -eq 0 ]; then
    echo "提示: 未发现需要迁移的关键日志文件（可能已迁移或旧目录无关键日志）。"
fi

if [ "$conflicts" -gt 0 ] || [ "$failed" -gt 0 ]; then
    exit 2
fi
exit 0
