#!/usr/bin/env bash
# 每日按天归档 10 个策略在 logs/ 顶层的 ds_*.log（copytruncate，无需停止/重启服务）。
# 归档文件：<原名去掉 .log>.YYYY-MM-DD.log；归档后清空当前文件，服务继续写同一 inode。
# 默认归档日期为北京时间“昨天”，保留 90 天。
set -uo pipefail
export TZ=Asia/Shanghai

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
DRY_RUN=0
KEEP_DAYS=90
ARCHIVE_DATE=""

usage() {
    cat <<'EOF'
用法: rotate_logs_ds.sh [选项]

选项:
  --dry-run            只预览，不修改任何文件
  --date YYYY-MM-DD    指定归档日期（默认：北京时间昨天）
  --keep-days N        归档保留天数（默认 90；早于 归档日期-N 天的归档会删除）
  --root DIR           指定项目根目录（默认脚本上级目录）
  -h, --help           显示帮助

归档对象（仅 logs/ 顶层）:
  ds_<exchange>_<coin>_live_stdout.log
  ds_<exchange>_<coin>_live_stderr.log
  ds_<exchange>_<coin>_data_update.log
  ds_<exchange>_<coin>_live_data.log
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DRY_RUN=1; shift ;;
        --date)
            [ $# -ge 2 ] || { echo "[错误] --date 需要参数 YYYY-MM-DD" >&2; exit 2; }
            ARCHIVE_DATE="$2"; shift 2 ;;
        --keep-days)
            [ $# -ge 2 ] || { echo "[错误] --keep-days 需要非负整数" >&2; exit 2; }
            KEEP_DAYS="$2"; shift 2 ;;
        --root)
            [ $# -ge 2 ] || { echo "[错误] --root 需要目录参数" >&2; exit 2; }
            ROOT="$2"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "[错误] 未知参数: $1" >&2; usage >&2; exit 2 ;;
    esac
done

if ! [[ "$KEEP_DAYS" =~ ^[0-9]+$ ]]; then
    echo "[错误] --keep-days 必须是非负整数: $KEEP_DAYS" >&2
    exit 2
fi

ROOT="$(cd "$ROOT" 2>/dev/null && pwd)" || { echo "[错误] 根目录不存在" >&2; exit 2; }
LOG_DIR="$ROOT/logs"
[ -d "$LOG_DIR" ] || { echo "[错误] 日志目录不存在: $LOG_DIR" >&2; exit 2; }

if [ -z "$ARCHIVE_DATE" ]; then
    ARCHIVE_DATE="$(date -d 'yesterday' +%F)"
fi
if ! [[ "$ARCHIVE_DATE" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || ! date -d "$ARCHIVE_DATE" +%F >/dev/null 2>&1; then
    echo "[错误] 非法归档日期: $ARCHIVE_DATE" >&2
    exit 2
fi

if [ "$DRY_RUN" -eq 0 ] && command -v flock >/dev/null 2>&1; then
    LOCK_FILE="$LOG_DIR/.rotate_logs_ds.lock"
    exec 9>"$LOCK_FILE"
    if ! flock -n 9; then
        echo "[跳过] 已有日志轮转任务在执行"
        exit 0
    fi
fi

archived=0
skipped_empty=0
skipped_exists=0
failed=0

shopt -s nullglob
for f in "$LOG_DIR"/ds_*.log; do
    [ -f "$f" ] || continue
    base="${f##*/}"
    case "$base" in
        ds_*_live_stdout.log|ds_*_live_stderr.log|ds_*_data_update.log|ds_*_live_data.log) ;;
        *) continue ;;
    esac
    if [ ! -s "$f" ]; then
        skipped_empty=$((skipped_empty + 1))
        continue
    fi
    stem="${base%.log}"
    target="$LOG_DIR/${stem}.${ARCHIVE_DATE}.log"
    if [ -e "$target" ]; then
        echo "[跳过] 目标归档已存在: ${target##*/}"
        skipped_exists=$((skipped_exists + 1))
        continue
    fi
    size="$(wc -c < "$f" | tr -d ' ')"
    if [ "$DRY_RUN" -eq 1 ]; then
        echo "[预览] ${base} -> ${target##*/} (${size} bytes)"
        archived=$((archived + 1))
        continue
    fi
    tmp="$LOG_DIR/.${stem}.${ARCHIVE_DATE}.log.tmp.$$"
    if ! cp -p -- "$f" "$tmp" || ! mv -- "$tmp" "$target"; then
        rm -f -- "$tmp"
        echo "[错误] 归档失败: ${base}" >&2
        failed=$((failed + 1))
        continue
    fi
    if command -v truncate >/dev/null 2>&1; then
        if ! truncate -s 0 -- "$f"; then
            echo "[错误] 清空原文件失败: ${base}（归档已生成: ${target##*/}）" >&2
            failed=$((failed + 1))
            continue
        fi
    else
        if ! : > "$f"; then
            echo "[错误] 清空原文件失败: ${base}（归档已生成: ${target##*/}）" >&2
            failed=$((failed + 1))
            continue
        fi
    fi
    echo "[归档] ${base} -> ${target##*/} (${size} bytes)"
    archived=$((archived + 1))
done

cutoff="$(date -d "$ARCHIVE_DATE - $KEEP_DAYS days" +%F)"
removed=0
for f in "$LOG_DIR"/ds_*.log; do
    [ -f "$f" ] || continue
    base="${f##*/}"
    if [[ "$base" =~ ^ds_.*_(live_stdout|live_stderr|data_update|live_data)\.([0-9]{4}-[0-9]{2}-[0-9]{2})\.log$ ]]; then
        adate="${BASH_REMATCH[2]}"
        if [[ "$adate" < "$cutoff" ]]; then
            if [ "$DRY_RUN" -eq 1 ]; then
                echo "[预览] 删除过期归档: ${base} (${adate} < ${cutoff})"
            else
                rm -f -- "$f" && echo "[清理] 删除过期归档: ${base} (${adate} < ${cutoff})" || {
                    echo "[错误] 删除过期归档失败: ${base}" >&2
                    failed=$((failed + 1))
                }
            fi
            removed=$((removed + 1))
        fi
    fi
done

echo "----"
echo "归档日期: ${ARCHIVE_DATE}（北京时间）  保留: ${KEEP_DAYS} 天  截止日期: ${cutoff}"
if [ "$DRY_RUN" -eq 1 ]; then
    echo "预览：待归档 ${archived}，空文件跳过 ${skipped_empty}，已存在跳过 ${skipped_exists}，待清理过期 ${removed}，失败 ${failed}"
else
    echo "完成：归档 ${archived}，空文件跳过 ${skipped_empty}，已存在跳过 ${skipped_exists}，清理过期 ${removed}，失败 ${failed}"
fi
[ "$failed" -eq 0 ] || exit 1
exit 0
