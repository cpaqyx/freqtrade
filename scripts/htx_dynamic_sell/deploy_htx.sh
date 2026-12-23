#!/usr/bin/env bash
# =============================================================================
# HTX 动态止损策略（HtxDynamicSell）服务器一键安装/启动脚本
#
# 前提：3 份 live 配置已放到 /opt/git/freqtrade/user_data/htx_dynamic_sell/
#       （config_htx_dynamic_1d_{btc,eth,sol}_live.json）
#
# 直接运行（默认：装好环境 + 校验鉴权 + 同步辅助数据 + 启动 BTC 实盘）：
#     bash deploy_htx.sh
#
# 可选参数：
#     bash deploy_htx.sh --no-start   # 只安装，不启动
#     bash deploy_htx.sh --dryrun     # 安装后前台跑 BTC dry-run（模拟盘）
#     bash deploy_htx.sh --setup-only # 同 --no-start
#
# 可选环境变量：
#     APP_DIR=/opt/git/freqtrade      仓库路径
#     COINS="btc eth sol"             要启动的币种（默认只启动 btc）
#     PROXY=auto|http://ip:port|none  代理（默认 auto：先直连探测，失败再试 127.0.0.1:7890）
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -f "$SCRIPT_DIR/HtxDynamicSell.py" ] && [ -d "$SCRIPT_DIR/../.." ]; then
    DEFAULT_APP="$(cd "$SCRIPT_DIR/../.." && pwd)"     # 脚本就放在仓库 user_data/htx_dynamic_sell/ 内
else
    DEFAULT_APP="/opt/git/freqtrade"                    # 脚本单独拷贝到任意位置运行
fi
APP_DIR="${APP_DIR:-$DEFAULT_APP}"
STRATEGY_DIR="$APP_DIR/user_data/htx_dynamic_sell"
COINS="${COINS:-btc}"
PROXY="${PROXY:-auto}"
REPO_URL="${REPO_URL:-https://github.com/cpaqyx/freqtrade.git}"
BRANCH="${BRANCH:-develop}"
PY="${APP_DIR}/.venv/bin/python"
PYTHON_BIN="${PYTHON_BIN:-python3}"
export PYTHON_BIN

info() { printf '\033[32m[INFO]\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[WARN]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[31m[ERROR]\033[0m %s\n' "$*" >&2; exit 1; }
if [ "$(id -u)" = "0" ]; then SUDO=""; else SUDO="sudo"; fi

MODE="start"
case "${1:-}" in
    --no-start|--setup-only) MODE="none" ;;
    --dryrun)                MODE="dryrun" ;;
    "" )                     MODE="start" ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) die "未知参数: $1（可用: --no-start | --dryrun）" ;;
esac

# 0) 基本检查
command -v git >/dev/null || die "未安装 git"
command -v "$PYTHON_BIN" >/dev/null || die "未安装 $PYTHON_BIN（需要 >= 3.12）"
"$PYTHON_BIN" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' \
    || die "需要 Python >= 3.12，当前 $("$PYTHON_BIN" -V 2>&1)"
[ -f "$STRATEGY_DIR/config_htx_dynamic_1d_btc_live.json" ] \
    || die "未找到配置文件 $STRATEGY_DIR/config_htx_dynamic_1d_btc_live.json，请先把 live 配置复制到该目录"

# 1) 拉取/更新代码
info "== 1/5 更新代码 =="
if [ ! -d "$APP_DIR/.git" ]; then
    mkdir -p "$(dirname "$APP_DIR")"
    git clone -b "$BRANCH" "$REPO_URL" "$APP_DIR"
else
    cd "$APP_DIR"
    [ "$(git rev-parse --abbrev-ref HEAD)" = "$BRANCH" ] || git checkout "$BRANCH"
    git pull --ff-only origin "$BRANCH"
fi
cd "$APP_DIR"
info "当前版本: $(git log -1 --oneline)"

# 2) 安装环境（venv + 依赖 + lightgbm）
info "== 2/5 安装运行环境（首次约 2~5 分钟）=="
bash "$STRATEGY_DIR/install_linux.sh"

# 3) 权限 + 自动选择代理（直连优先，其次 127.0.0.1:7890，都不通则保留配置原值）
info "== 3/5 设置权限与代理（PROXY=$PROXY）=="
chmod 600 "$STRATEGY_DIR"/config_htx_dynamic_1d_*_live.json
"$PY" - "$PROXY" <<'PYEOF'
import glob, json, sys, urllib.request

mode = sys.argv[1].strip()
# ccxt htx 合约接口默认走 api.hbdm.vn；部分服务器只能连 vn 连不上 com，两个都探测
PINGS = (
    "https://api.hbdm.vn/api/v1/timestamp",
    "https://api.hbdm.com/api/v1/timestamp",
)
CANDIDATE = "http://127.0.0.1:7890"

def ping(proxy):
    handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {})
    opener = urllib.request.build_opener(handler)
    for url in PINGS:
        try:
            with opener.open(url, timeout=8) as r:
                if r.status == 200:
                    return True
        except Exception:
            continue
    return False

if mode == "auto":
    if ping(None):
        chosen = ""                                  # 直连可用
    elif ping(CANDIDATE):
        chosen = CANDIDATE                           # 走本机代理
    else:
        print("[WARN] 直连与 127.0.0.1:7890 均探测失败，保留配置文件现有代理设置")
        chosen = "keep"
elif mode.lower() in ("none", "off", "direct"):
    chosen = ""
else:
    chosen = mode

for p in sorted(glob.glob("user_data/htx_dynamic_sell/config_htx_dynamic_1d_*_live.json")):
    if chosen == "keep":
        break
    d = json.load(open(p, encoding="utf-8"))
    if chosen:
        d["http_proxy"] = d["https_proxy"] = d["ds_update_proxy"] = chosen
        for k in ("ccxt_config", "ccxt_async_config"):
            d["exchange"].setdefault(k, {})
            d["exchange"][k]["httpsProxy"] = d["exchange"][k]["wsProxy"] = chosen
    else:
        for k in ("http_proxy", "https_proxy", "ds_update_proxy"):
            d[k] = ""
        for k in ("ccxt_config", "ccxt_async_config"):
            ex = d["exchange"].get(k) or {}
            ex.pop("httpsProxy", None)
            ex.pop("wsProxy", None)
            d["exchange"][k] = ex
    json.dump(d, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("生效代理:", ("直连" if chosen == "" else chosen))
PYEOF
chmod 600 "$STRATEGY_DIR"/config_htx_dynamic_1d_*_live.json

# 4) 校验策略加载 + HTX 私有接口鉴权
info "== 4/5 校验策略与 HTX 鉴权 =="
strategies_out="$("$PY" -m freqtrade list-strategies --strategy-path "$STRATEGY_DIR" 2>&1 || true)"
grep -q "HtxDynamicSell" <<<"$strategies_out" || die "HtxDynamicSell 策略加载失败：$strategies_out"
"$PY" - <<'PYEOF'
import json, sys
sys.path.insert(0, ".")
from user_data.htx_dynamic_sell.live_data import _htx_exchange

cfg = json.load(open("user_data/htx_dynamic_sell/config_htx_dynamic_1d_btc_live.json", encoding="utf-8"))
ex = _htx_exchange(cfg.get("ds_update_proxy"))
ex.apiKey, ex.secret = cfg["exchange"]["key"], cfg["exchange"]["secret"]
b = ex.fetch_balance(params={"type": "swap"})
info = b.get("info") or {}
print("HTX fetch_balance:", info.get("code"), info.get("message"), "| USDT:", b.get("total", {}).get("USDT"))
if str(info.get("code")) != "200":
    print("鉴权失败：请检查配置里的 key/secret、API 权限与 IP 白名单", file=sys.stderr)
    raise SystemExit(1)
PYEOF

# 5) 同步辅助数据（资金费 / 恐慌贪婪），已有 CSV 时只增量
info "== 5/5 同步辅助数据 =="
for c in btc eth sol; do
    cfg="$STRATEGY_DIR/config_htx_dynamic_1d_${c}_live.json"
    [ -f "$cfg" ] || continue
    "$PY" scripts/htx_dynamic_sell/update_live_data.py --config "$cfg" --force \
        || warn "$c 辅助数据刷新失败（策略启动后会自动重试，请检查网络/代理）"
done

info "安装完成。"

if [ "$MODE" = "none" ]; then
    cat <<EOF

下一步（二选一）：
  dry-run:  DS_COIN=btc bash $STRATEGY_DIR/start_dryrun.sh
  实盘:     bash $0 && bash $STRATEGY_DIR/services.sh status
EOF
    exit 0
fi

if [ "$MODE" = "dryrun" ]; then
    info "启动 BTC dry-run（Ctrl+C 退出，不下真实订单）"
    exec env DS_COIN=btc bash "$STRATEGY_DIR/start_dryrun.sh"
fi

# 默认：安装 systemd 单元并启动实盘（默认只启动 BTC）
info "启动实盘（币种: $COINS）"
for u in freqtrade-htx-dynamic@.service freqtrade-htx-dynamic-data@.service freqtrade-htx-dynamic-data@.timer; do
    sed "s#/opt/git/freqtrade#${APP_DIR}#g" "$STRATEGY_DIR/systemd/$u" | $SUDO tee "/etc/systemd/system/$u" >/dev/null
done
$SUDO systemctl daemon-reload
read -r -a coin_arr <<< "$COINS"
$SUDO bash "$STRATEGY_DIR/services.sh" start "${coin_arr[@]}"
echo
$SUDO bash "$STRATEGY_DIR/services.sh" status "${coin_arr[@]}" || true
cat <<EOF

实盘已启动（$COINS）。日志：
  tail -f $APP_DIR/logs/ds_htx_btc_live_stdout.log
  journalctl -u freqtrade-htx-dynamic@btc -f
后续启停：
  sudo bash $STRATEGY_DIR/services.sh start eth sol
  sudo bash $STRATEGY_DIR/services.sh stop btc
提醒：停进程不会平掉 HTX 已开仓位；入场闸门只在每日北京时间 00:00~02:00 窗口首次建仓。
EOF
