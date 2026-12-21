#!/usr/bin/env bash
# =============================================================================
# BitgetDynamicSell 服务器一键部署脚本（首次部署 / 更新后重新部署）
#
# 流程：同步代码 -> 检查/安装 .venv 环境 -> 校验 live 配置(600) -> 按需调整代理
#       -> 安装 systemd 单元 -> 策略加载校验 + Bitget 私有接口鉴权
#       -> 同步资金费/恐贪辅助数据 -> 启动/重启服务并验证 /api/v1/ping
#
# 用法（服务器上执行，root 或 sudo）：
#   sudo bash user_data/bitget_dynamic_sell/deploy.sh               # 部署全部已配置币种并启动/重启
#   sudo bash user_data/bitget_dynamic_sell/deploy.sh btc           # 只处理 btc
#   sudo bash user_data/bitget_dynamic_sell/deploy.sh btc eth sol   # 指定多个币种
#   sudo bash user_data/bitget_dynamic_sell/deploy.sh --no-start    # 只部署校验/同步数据，不启动
#   sudo bash user_data/bitget_dynamic_sell/deploy.sh --dryrun btc  # 部署后前台跑 btc dry-run 冒烟
#
# 选项：
#   --no-start           只安装/校验/同步数据，不启动或重启 systemd 服务
#   --dryrun             校验与数据同步后，前台运行指定币种 dry-run（模拟盘，不下真实订单）
#   --reinstall-env      强制重新安装 Python 依赖（install_linux.sh）
#   --reset-if-diverged  本地与 origin/develop 分叉且工作区干净时，执行 git reset --hard 对齐
#   -h, --help           显示本帮助
#
# 环境变量：
#   APP_DIR=/opt/git/freqtrade   仓库路径（脚本在仓库内运行时自动识别）
#   COINS="btc eth sol"          默认处理所有发现 live 配置的币种
#   PROXY=auto                   代理：auto（直连优先，其次 127.0.0.1:7890，都失败保留原值）
#                                | keep（不改配置）| none（直连）| http://ip:port
#   REPO_URL / BRANCH            默认仓库地址 / develop
#   PYTHON_BIN=python3.12        系统 Python（>= 3.12，用于创建/检查 .venv）
# =============================================================================
set -euo pipefail

ORIG_ARGS=("$@")

SCRIPT_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]:-}" ]; then
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi

_detect_app() {
    if [ -n "$SCRIPT_DIR" ]; then
        local r=""
        r="$(cd "$SCRIPT_DIR/../.." 2>/dev/null && pwd || true)"
        if [ -n "$r" ] && [ -f "$r/pyproject.toml" ] && [ -d "$r/freqtrade" ]; then
            printf '%s\n' "$r"
            return 0
        fi
    fi
    printf '%s\n' "/opt/git/freqtrade"
}

APP_DIR="${APP_DIR:-$(_detect_app)}"
REPO_URL="${REPO_URL:-https://github.com/cpaqyx/freqtrade.git}"
BRANCH="${BRANCH:-develop}"
PROXY="${PROXY:-auto}"
MODE="start"
COINS_ARG=()
REINSTALL_ENV="${REINSTALL_ENV:-0}"
RESET_IF_DIVERGED="${RESET_IF_DIVERGED:-0}"

usage() {
    awk 'NR > 1 && /^#/ {sub(/^# ?/, ""); print; next} NR > 1 {exit}' "$0"
}

info() { printf '\033[32m[INFO]\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[WARN]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[31m[ERROR]\033[0m %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --no-start|--setup-only) MODE="none" ;;
        --dryrun)                MODE="dryrun" ;;
        --reinstall-env)         REINSTALL_ENV=1 ;;
        --reset-if-diverged)     RESET_IF_DIVERGED=1 ;;
        -h|--help)               usage; exit 0 ;;
        -*)                      die "未知参数: $1（--help 查看用法）" ;;
        *)                       COINS_ARG+=("$1") ;;
    esac
    shift
done

# 0) root 检查：非 root 时尽量自动 sudo 重新执行（保留关键环境变量）
if [ "$(id -u)" -ne 0 ]; then
    if command -v sudo >/dev/null 2>&1 && [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/deploy.sh" ]; then
        echo "[INFO] 需要 root 权限，自动改用 sudo 执行 ..."
        exec sudo env \
            APP_DIR="$APP_DIR" REPO_URL="$REPO_URL" BRANCH="$BRANCH" \
            PROXY="$PROXY" COINS="${COINS:-}" PYTHON_BIN="${PYTHON_BIN:-}" \
            REINSTALL_ENV="$REINSTALL_ENV" RESET_IF_DIVERGED="$RESET_IF_DIVERGED" \
            bash "$SCRIPT_DIR/deploy.sh" "${ORIG_ARGS[@]}"
    fi
    die "需要 root 权限，请执行: sudo bash $0 ${ORIG_ARGS[*]:-}"
fi

# 系统 Python（用于创建/检查 .venv）
if [ -z "${PYTHON_BIN:-}" ]; then
    PYTHON_BIN=""
    for cand in python3.12 python3.13 python3; do
        if command -v "$cand" >/dev/null 2>&1 \
            && "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
            PYTHON_BIN="$cand"
            break
        fi
    done
fi
[ -n "$PYTHON_BIN" ] || die "未找到 Python >= 3.12（请安装 python3.12 或设置 PYTHON_BIN）"
command -v git >/dev/null 2>&1 || die "未安装 git"
command -v systemctl >/dev/null 2>&1 || die "未找到 systemctl，本脚本仅支持 systemd Linux 服务器"

# 1) 同步代码
info "== 1/8 同步代码（$APP_DIR，分支 $BRANCH）=="
if [ ! -d "$APP_DIR/.git" ]; then
    mkdir -p "$(dirname "$APP_DIR")"
    git clone -b "$BRANCH" "$REPO_URL" "$APP_DIR"
    cd "$APP_DIR"
else
    cd "$APP_DIR"
    dirty="$(git status --porcelain --untracked-files=no)"
    if [ -n "$dirty" ]; then
        die "仓库存在未提交的已跟踪文件改动，请先在 $APP_DIR 处理（git status）后重试：$dirty"
    fi
    cur_branch="$(git rev-parse --abbrev-ref HEAD)"
    if [ "$cur_branch" != "$BRANCH" ]; then
        info "当前分支 $cur_branch，切换到 $BRANCH ..."
        git checkout "$BRANCH"
    fi
    git fetch origin "$BRANCH"
    local_sha="$(git rev-parse HEAD)"
    remote_sha="$(git rev-parse "origin/$BRANCH")"
    if [ "$local_sha" = "$remote_sha" ]; then
        info "代码已是最新（未更新）"
    elif git merge-base --is-ancestor HEAD "origin/$BRANCH"; then
        git merge --ff-only "origin/$BRANCH"
        info "已快进更新到 $(git log -1 --oneline)"
    elif [ "$RESET_IF_DIVERGED" = "1" ]; then
        info "本地与 origin/$BRANCH 分叉，执行 git reset --hard origin/$BRANCH（未跟踪的 live 配置不受影响）"
        git reset --hard "origin/$BRANCH"
    else
        die "本地分支与 origin/$BRANCH 分叉（或有本地未推送提交），请人工处理；确认无本地提交需要保留时可加 --reset-if-diverged（不会删除未跟踪的 live 配置）"
    fi
fi
info "当前版本: $(git log -1 --oneline)"

STRATEGY_DIR="$APP_DIR/user_data/bitget_dynamic_sell"
SCRIPTS_DIR="$APP_DIR/scripts/bitget_dynamic_sell"
PY="$APP_DIR/.venv/bin/python"
UNIT_DIR="${DS_UNIT_DIR:-/etc/systemd/system}"
[ -f "$STRATEGY_DIR/BitgetDynamicSell.py" ] || die "仓库中未找到策略文件: $STRATEGY_DIR/BitgetDynamicSell.py"
[ -f "$SCRIPTS_DIR/update_live_data.py" ] || die "仓库中未找到脚本: $SCRIPTS_DIR/update_live_data.py"

# 2) 运行环境
info "== 2/8 检查运行环境（.venv）=="
env_ok=0
if [ "$REINSTALL_ENV" != "1" ] && [ -x "$PY" ]; then
    if "$PY" -c "import freqtrade, lightgbm, ccxt, pandas, numpy, requests, talib" >/dev/null 2>&1; then
        env_ok=1
    fi
fi
if [ "$env_ok" != "1" ]; then
    if [ "$REINSTALL_ENV" = "1" ]; then
        info "按要求强制重装 Python 依赖（首次约 2~5 分钟）..."
    else
        info "虚拟环境缺失或依赖不完整，开始安装（首次约 2~5 分钟）..."
    fi
    PYTHON_BIN="$PYTHON_BIN" bash "$STRATEGY_DIR/install_linux.sh"
else
    info "Python 环境已就绪: $("$PY" -V 2>&1)（跳过安装，可用 --reinstall-env 强制重装）"
fi
chmod +x "$STRATEGY_DIR"/*.sh "$SCRIPTS_DIR"/*.sh 2>/dev/null || true
mkdir -p "$APP_DIR/logs"

# 3) live 配置发现与校验
info "== 3/8 检查 live 配置 =="
discover_coins() {
    local f name
    for f in "$STRATEGY_DIR"/config_bitget_dynamic_1d_*_live.json; do
        [ -e "$f" ] || continue
        name="$(basename "$f")"
        name="${name#config_bitget_dynamic_1d_}"
        name="${name%_live.json}"
        printf '%s\n' "$name"
    done | sort -u
}
ALL_COINS="$(discover_coins || true)"
if [ -z "$ALL_COINS" ]; then
    cat >&2 <<EOF
[ERROR] 未找到任何 live 配置: $STRATEGY_DIR/config_bitget_dynamic_1d_*_live.json

live 配置含 Bitget API 凭据（不入 Git），请先在本机（Windows Git Bash）上传到服务器：
  scp user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_btc_live.json \\
      user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_eth_live.json \\
      user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_sol_live.json \\
      root@<服务器IP>:$STRATEGY_DIR/

上传后在服务器执行：
  chmod 600 $STRATEGY_DIR/config_bitget_dynamic_1d_*_live.json
  sudo bash $STRATEGY_DIR/deploy.sh
EOF
    exit 1
fi

if [ "${#COINS_ARG[@]}" -gt 0 ]; then
    RAW_COINS=("${COINS_ARG[@]}")
elif [ -n "${COINS:-}" ]; then
    read -r -a RAW_COINS <<< "$COINS"
else
    RAW_COINS=("all")
fi

SELECTED_LIST=()
for c in "${RAW_COINS[@]}"; do
    c="${c,,}"
    if [ "$c" = "all" ]; then
        while IFS= read -r x; do
            [ -n "$x" ] && SELECTED_LIST+=("$x")
        done <<< "$ALL_COINS"
    else
        if ! printf '%s\n' "$ALL_COINS" | grep -qx -- "$c"; then
            die "未知或未配置的币种: $c（已发现: $(printf '%s ' $ALL_COINS)）"
        fi
        SELECTED_LIST+=("$c")
    fi
done
declare -A _SEEN=()
DEDUP=()
for c in "${SELECTED_LIST[@]}"; do
    if [ -z "${_SEEN[$c]:-}" ]; then
        _SEEN[$c]=1
        DEDUP+=("$c")
    fi
done
SELECTED_LIST=("${DEDUP[@]}")
[ "${#SELECTED_LIST[@]}" -gt 0 ] || die "未选择任何币种"

if [ "$MODE" = "dryrun" ] && [ "${#SELECTED_LIST[@]}" -gt 1 ]; then
    if printf '%s\n' "$ALL_COINS" | grep -qx btc; then
        SELECTED_LIST=(btc)
    else
        SELECTED_LIST=("${SELECTED_LIST[0]}")
    fi
    info "--dryrun 一次只运行一个币种，已选择: ${SELECTED_LIST[0]}"
fi

SELECTED_CFG=()
for c in "${SELECTED_LIST[@]}"; do
    cfg="$STRATEGY_DIR/config_bitget_dynamic_1d_${c}_live.json"
    [ -f "$cfg" ] || die "缺少配置文件: $cfg"
    SELECTED_CFG+=("$cfg")
done

"$PY" - "$STRATEGY_DIR" "${SELECTED_CFG[@]}" <<'PYEOF'
import json
import os
import sys
from pathlib import Path

strategy_dir = Path(sys.argv[1])
root = strategy_dir.parents[1]
paths = [Path(p) for p in sys.argv[2:]]
ports = {}
ok = True
for p in paths:
    coin = p.name.replace("config_bitget_dynamic_1d_", "").replace("_live.json", "")
    errs = []
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"  - {coin}: 校验失败：JSON 解析错误 {exc}")
        ok = False
        continue
    ex = d.get("exchange") or {}
    if ex.get("name") != "bitget":
        errs.append(f"exchange.name 必须为 bitget（当前 {ex.get('name')!r}）")
    for key, label in (
        ("key", "exchange.key"),
        ("secret", "exchange.secret"),
        ("password", "exchange.password(Passphrase)"),
    ):
        if not str(ex.get(key) or "").strip():
            errs.append(f"{label} 为空")
    if str(d.get("trading_mode", "")).lower() != "futures":
        errs.append(f"trading_mode 必须为 futures（当前 {d.get('trading_mode')!r}）")
    if str(d.get("margin_mode", "")).lower() != "isolated":
        errs.append(f"margin_mode 必须为 isolated（当前 {d.get('margin_mode')!r}）")
    if d.get("dry_run") is not False:
        errs.append("live 配置 dry_run 必须为 false")
    if d.get("strategy") != "BitgetDynamicSell":
        errs.append(f"strategy 必须为 BitgetDynamicSell（当前 {d.get('strategy')!r}）")
    sp = str(d.get("strategy_path", "")).replace("\\", "/").rstrip("/")
    if sp != "user_data/bitget_dynamic_sell":
        errs.append(f"strategy_path 必须为 user_data/bitget_dynamic_sell（当前 {sp!r}）")
    if str(d.get("ds_coin", "")).lower() != coin:
        errs.append(f"ds_coin 必须为 {coin!r}（当前 {d.get('ds_coin')!r}）")
    pwl = ex.get("pair_whitelist") or d.get("pair_whitelist") or []
    sym = str(d.get("ds_symbol", ""))
    expected_pair = f"{sym[:3]}/{sym[3:]}:USDT" if len(sym) > 3 else ""
    if not pwl or (expected_pair and pwl[0] != expected_pair):
        errs.append(f"pair_whitelist/ds_symbol 不一致（pair_whitelist={pwl!r}, ds_symbol={sym!r}）")
    mroot = str(d.get("ds_model_root") or "")
    reg = root / mroot / "registry.json" if mroot else None
    if not mroot or not reg.is_file():
        errs.append(f"模型 registry 不存在: {root / mroot / 'registry.json' if mroot else '(ds_model_root 为空)'}")
    api = d.get("api_server") or {}
    port = api.get("listen_port")
    if not isinstance(port, int) or not (1 <= port <= 65535):
        errs.append(f"api_server.listen_port 非法: {port!r}")
    else:
        if port in ports:
            errs.append(f"api_server.listen_port {port} 与 {ports[port]} 冲突")
        ports[port] = coin
    if not api.get("username") or not api.get("password"):
        errs.append("api_server.username / password 未配置")
    if errs:
        ok = False
        print(f"  - {coin}: 校验失败")
        for e in errs:
            print(f"      * {e}")
        continue
    print(
        f"  - {coin}: OK | 交易对 {pwl[0]} | 端口 {port} | stake {d.get('stake_amount')} "
        f"| 杠杆 {d.get('ds_leverage')}x | 模型 {mroot}"
    )
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
if not ok:
    raise SystemExit(1)
PYEOF

# 4) 代理（默认 auto）
info "== 4/8 检查代理设置（PROXY=$PROXY）=="
"$PY" - "$PROXY" "${SELECTED_CFG[@]}" <<'PYEOF'
import json
import os
import shutil
import sys
import urllib.request

mode = sys.argv[1].strip()
paths = sys.argv[2:]
CANDIDATE = "http://127.0.0.1:7890"
PING_URL = "https://api.bitget.com/api/v2/public/time"


def ping(proxy):
    handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {})
    opener = urllib.request.build_opener(handler)
    try:
        with opener.open(PING_URL, timeout=8) as r:
            if r.status != 200:
                return False
            try:
                code = str((r.json() or {}).get("code", ""))
            except Exception:
                code = ""
            return code in ("", "00000")
    except Exception:
        return False


if mode == "auto":
    if ping(""):
        chosen = ""
        print("  探测结果: 直连 api.bitget.com 可用 -> 使用直连")
    elif ping(CANDIDATE):
        chosen = CANDIDATE
        print(f"  探测结果: 直连不可用，本机代理 {CANDIDATE} 可用 -> 使用 {CANDIDATE}")
    else:
        chosen = "keep"
        print("  [WARN] 直连与 127.0.0.1:7890 均探测失败，保留配置文件现有代理设置", file=sys.stderr)
elif mode == "keep":
    chosen = "keep"
    print("  按要求保留配置文件现有代理设置")
elif mode.lower() in ("none", "off", "direct", ""):
    chosen = ""
    print("  按要求使用直连（清空代理配置）")
else:
    chosen = mode
    print(f"  按要求使用指定代理: {chosen}")

for p in paths:
    d = json.loads(open(p, encoding="utf-8").read())
    old = json.dumps(d, ensure_ascii=False, sort_keys=True)
    if chosen == "keep":
        eff = str(d.get("ds_update_proxy") or "").strip() or "直连"
        print(f"  - {os.path.basename(p)}: 保持代理={eff}")
        continue
    if chosen:
        d["http_proxy"] = chosen
        d["https_proxy"] = chosen
        d["ds_update_proxy"] = chosen
        for k in ("ccxt_config", "ccxt_async_config"):
            sub = d.setdefault("exchange", {}).setdefault(k, {})
            sub["httpsProxy"] = chosen
            sub["wsProxy"] = chosen
    else:
        for k in ("http_proxy", "https_proxy", "ds_update_proxy"):
            d[k] = ""
        for k in ("ccxt_config", "ccxt_async_config"):
            sub = (d.get("exchange") or {}).get(k)
            if isinstance(sub, dict):
                sub.pop("httpsProxy", None)
                sub.pop("wsProxy", None)
    new = json.dumps(d, ensure_ascii=False, sort_keys=True)
    if new == old:
        print(f"  - {os.path.basename(p)}: 代理配置未变化")
        continue
    bak = p + ".bak"
    if not os.path.exists(bak):
        shutil.copy2(p, bak)
        try:
            os.chmod(bak, 0o600)
        except OSError:
            pass
    with open(p, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
        f.write("\n")
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    print(f"  - {os.path.basename(p)}: 已更新为代理={chosen or '直连'}（原配置备份: {os.path.basename(bak)}）")
PYEOF

# 5) 安装 systemd 单元
info "== 5/8 安装 systemd 单元（$UNIT_DIR）=="
units_changed=0
for u in freqtrade-bitget-dynamic@.service freqtrade-bitget-dynamic-data@.service freqtrade-bitget-dynamic-data@.timer; do
    src="$STRATEGY_DIR/systemd/$u"
    [ -f "$src" ] || die "缺少 systemd 单元模板: $src"
    tmp="$(mktemp)"
    sed "s#/opt/git/freqtrade#${APP_DIR}#g" "$src" > "$tmp"
    dst="$UNIT_DIR/$u"
    if [ -f "$dst" ] && cmp -s "$tmp" "$dst"; then
        echo "  - $u: 已是最新"
    else
        install -m 644 "$tmp" "$dst"
        echo "  - $u: 已安装/更新"
        units_changed=1
    fi
    rm -f "$tmp"
done
systemctl daemon-reload

# 6) 策略加载 + Bitget 私有接口鉴权
info "== 6/8 校验策略加载与 Bitget 鉴权 =="
strategies_out="$("$PY" -m freqtrade list-strategies --strategy-path "$STRATEGY_DIR" 2>&1 || true)"
if ! grep -q "BitgetDynamicSell" <<<"$strategies_out"; then
    die "策略加载失败（未在 list-strategies 输出中找到 BitgetDynamicSell）：
$strategies_out"
fi
echo "  - BitgetDynamicSell 策略加载 OK"

if ! "$PY" - "${SELECTED_CFG[@]}" <<'PYEOF'
import json
import sys

import ccxt

failed = []
for p in sys.argv[1:]:
    d = json.loads(open(p, encoding="utf-8").read())
    ex = d.get("exchange") or {}
    proxy = str(d.get("ds_update_proxy") or "").strip()
    if proxy.lower() in ("none", "off"):
        proxy = ""
    params = {
        "apiKey": str(ex.get("key") or ""),
        "secret": str(ex.get("secret") or ""),
        "password": str(ex.get("password") or ""),
        "enableRateLimit": True,
        "timeout": 20000,
        "options": {"defaultType": "swap"},
    }
    if proxy:
        params["httpsProxy"] = proxy
        params["wsProxy"] = proxy
    coin = d.get("ds_coin", p)
    try:
        client = ccxt.bitget(params)
        bal = client.fetch_balance()
        usdt = (bal.get("total") or {}).get("USDT")
        print(f"  - {coin}: 私有接口鉴权通过，账户 USDT 余额 = {usdt}（代理={proxy or '直连'}）")
    except Exception as exc:
        failed.append((coin, f"{type(exc).__name__}: {exc}"))
if failed:
    for coin, msg in failed:
        print(f"  [ERROR] {coin}: Bitget 鉴权失败: {msg}", file=sys.stderr)
    print("  排查: 1) exchange.key/secret/password(passphrase) 是否正确 "
          "2) Bitget API 是否绑定当前服务器出口 IP 白名单 3) 代理是否可用", file=sys.stderr)
    raise SystemExit(1)
PYEOF
then
    die "Bitget 私有接口鉴权失败（旧服务未重启，仍在运行原进程）"
fi

# 7) 辅助数据（资金费 / 恐贪）
info "== 7/8 同步辅助数据（资金费率 / 恐慌贪婪指数）=="
data_failed=()
for c in "${SELECTED_LIST[@]}"; do
    cfg="$STRATEGY_DIR/config_bitget_dynamic_1d_${c}_live.json"
    echo "  - $c: 更新中 ..."
    if ! "$PY" "$SCRIPTS_DIR/update_live_data.py" --config "$cfg" --force 2>&1 | sed 's/^/      /'; then
        warn "$c 辅助数据同步失败（服务启动后每 15 分钟会自动重试，请检查日志/代理）"
        data_failed+=("$c")
    fi
done
if [ "${#data_failed[@]}" -gt 0 ]; then
    warn "辅助数据同步失败币种: ${data_failed[*]}（继续后续步骤）"
fi

# 8) 启动 / 重启
if [ "$MODE" = "none" ]; then
    info "== 8/8 已按 --no-start 跳过服务启动 =="
    echo "部署校验完成。可用以下命令启动/重启："
    echo "  sudo bash $STRATEGY_DIR/reset.sh ${SELECTED_LIST[*]}"
    exit 0
fi

if [ "$MODE" = "dryrun" ]; then
    info "== 8/8 启动 ${SELECTED_LIST[0]} dry-run（前台运行，Ctrl+C 结束；模拟盘不下真实订单）=="
    exec env DS_COIN="${SELECTED_LIST[0]}" bash "$STRATEGY_DIR/start_dryrun.sh"
fi

info "== 8/8 启动/重启服务（${SELECTED_LIST[*]}）=="
if ! bash "$STRATEGY_DIR/reset.sh" "${SELECTED_LIST[@]}"; then
    echo
    bash "$STRATEGY_DIR/services.sh" status "${SELECTED_LIST[@]}" || true
    die "部分币种启动/校验失败，请查看上方日志"
fi
echo
bash "$STRATEGY_DIR/services.sh" status "${SELECTED_LIST[@]}" || true

cat <<EOF

========================================
BitgetDynamicSell 部署完成（${SELECTED_LIST[*]}）
版本: $(git log -1 --oneline)

常用命令：
  查看状态:   bash $STRATEGY_DIR/services.sh status
  重启/校验:  sudo bash $STRATEGY_DIR/reset.sh ${SELECTED_LIST[*]}
  重新部署:   sudo bash $STRATEGY_DIR/deploy.sh
  查看日志:   tail -f $APP_DIR/logs/bitget_<coin>_live_stdout.log
  关键事件:   tail -f $APP_DIR/logs/bitget_<coin>_live.log
  查看错误:   tail -n 100 $APP_DIR/logs/bitget_<coin>_live_stderr.log
  停止币种:   sudo bash $STRATEGY_DIR/services.sh stop <coin>

提示：
  - 日界为 Bitget 默认 1Dutc（UTC 00:00 = 北京 08:00），首次建仓闸门窗口 UTC 00:00~02:00（北京 08:00~10:00）；
  - 重启只影响进程，不会平掉 Bitget 已开持仓；
  - live 配置与数据文件不入 Git，后续更新代码不会覆盖配置。
EOF
