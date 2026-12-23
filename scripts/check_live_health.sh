#!/usr/bin/env bash
# Freqtrade 实盘策略健康检查脚本（只读：不修改配置、不重启服务、不下单）
#
# 检查对象（当前 10 个实盘策略；也会自动纳入后续新增的 live 配置）：
#   Binance : BTC / ETH / BNB / SOL（BtcDynamicSell + OtherDynamicSell）
#   HTX     : BTC / ETH / SOL（HtxDynamicSell）
#   Bitget  : BTC / ETH / SOL（BitgetDynamicSell）
#
# 逐个策略检查：
#   1) live 配置 / 运行时配置是否存在、可解析、权限是否过宽
#   2) systemd 服务是否 active / enabled、PID、运行时长、自动重启次数、是否有重复进程
#   3) 本地 API /api/v1/ping 与 /api/v1/health 心跳是否正常
#   4) 主日志是否持续更新、近 N 分钟是否有 ERROR/CRITICAL（区分网络波动与鉴权/其他错误）
#   5) 每日辅助数据定时器与上次数据更新结果
#   6) SQLite 数据库持仓/已平仓概况
#   7) 关键事件日志（近 24 小时异常 / 非正常平仓）
#   8) 模型 registry 有效期（到期前 14 天提醒）
#   9) 全局：磁盘可用空间、git 版本等
#
# 用法（在服务器 /opt/git/freqtrade 下执行，会自动使用 sudo 获取 root）：
#   bash scripts/check_live_health.sh                 # 检查全部策略
#   bash scripts/check_live_health.sh bitget          # 只检查 Bitget 的 3 个策略
#   bash scripts/check_live_health.sh binance:eth     # 只检查 Binance ETH
#   bash scripts/check_live_health.sh --window 30     # 日志错误统计窗口改为近 30 分钟（默认 60）
#   bash scripts/check_live_health.sh --no-color      # 不输出颜色（重定向到文件时自动禁用）
#   bash scripts/check_live_health.sh --help
#
# 退出码：
#   0 = 全部正常
#   1 = 有警告（WARN），核心进程仍在运行
#   2 = 有异常（FAIL）或参数/环境错误
#
# 环境变量：
#   APP_DIR=/opt/git/freqtrade    仓库根目录（默认脚本上一级）
#   CHECK_WINDOW_MIN=60           日志错误统计窗口（分钟，1~1440）
set -uo pipefail

ORIG_ARGS=("$@")
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT_PATH="$SCRIPT_DIR/$(basename "${BASH_SOURCE[0]}")"
ROOT="${APP_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)}"

usage() {
    awk 'NR > 1 && /^#/ {sub(/^# ?/, ""); print; next} NR > 1 {exit}' "$0"
}

die() { echo "[错误] $*" >&2; exit 2; }

WINDOW_MIN="${CHECK_WINDOW_MIN:-60}"
COLOR_MODE="auto"
FILTERS=()

while [ "$#" -gt 0 ]; do
    case "$1" in
        -h|--help)
            usage
            exit 0
            ;;
        --window)
            [ "$#" -ge 2 ] || die "选项 --window 需要一个分钟数"
            WINDOW_MIN="$2"
            shift 2
            ;;
        --window=*)
            WINDOW_MIN="${1#*=}"
            shift
            ;;
        --no-color)
            COLOR_MODE="never"
            shift
            ;;
        --color)
            COLOR_MODE="always"
            shift
            ;;
        --)
            shift
            while [ "$#" -gt 0 ]; do FILTERS+=("$1"); shift; done
            ;;
        -*)
            die "未知选项: $1（--help 查看用法）"
            ;;
        *)
            FILTERS+=("$1")
            shift
            ;;
    esac
done

if ! [[ "$WINDOW_MIN" =~ ^[0-9]+$ ]] || [ "$WINDOW_MIN" -lt 1 ] || [ "$WINDOW_MIN" -gt 1440 ]; then
    die "--window 必须是 1~1440 之间的整数（当前: $WINDOW_MIN）"
fi

OS_NAME="$(uname -s 2>/dev/null || echo 未知)"
if [ "$OS_NAME" != "Linux" ]; then
    echo "[错误] 本脚本用于 Linux 服务器（systemd）上的实盘健康检查。" >&2
    echo "       当前系统: $OS_NAME。请同步到服务器后执行: sudo bash scripts/$(basename "$0")" >&2
    exit 2
fi
command -v systemctl >/dev/null 2>&1 || die "未找到 systemctl，仅支持 systemd 环境"

if [ ! -d "$ROOT/freqtrade" ] || [ ! -f "$ROOT/pyproject.toml" ]; then
    die "未找到 freqtrade 仓库: $ROOT（可用 APP_DIR=/opt/git/freqtrade 指定）"
fi

if [ "$(id -u)" -ne 0 ]; then
    if command -v sudo >/dev/null 2>&1; then
        echo "[信息] 读取配置/日志与 systemd 状态需要 root，改用 sudo 重新执行 ..."
        exec sudo env APP_DIR="$ROOT" bash "$SCRIPT_PATH" "${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"}"
    fi
    die "需要 root 权限，请执行: sudo bash $SCRIPT_PATH"
fi

PY="$ROOT/.venv/bin/python"
if [ ! -x "$PY" ]; then
    PY="$(command -v python3 || command -v python || true)"
fi
[ -n "$PY" ] && [ -x "$PY" ] || die "未找到 Python（$ROOT/.venv/bin/python 或 python3）"

USE_COLOR=0
if [ "$COLOR_MODE" = "always" ] || { [ "$COLOR_MODE" = "auto" ] && [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; }; then
    USE_COLOR=1
fi

"$PY" - "$ROOT" "$WINDOW_MIN" "$USE_COLOR" "${FILTERS[@]+"${FILTERS[@]}"}" <<'PYEOF'
import base64
import json
import os
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib import error as urlerror
from urllib import request as urlrequest

ROOT = Path(sys.argv[1]).resolve()
WINDOW_MIN = int(sys.argv[2])
USE_COLOR = sys.argv[3] == "1"
FILTERS = [x.strip().lower() for x in sys.argv[4:] if x.strip()]

EXPECTED = [
    ("binance", "btc"),
    ("binance", "eth"),
    ("binance", "bnb"),
    ("binance", "sol"),
    ("htx", "btc"),
    ("htx", "eth"),
    ("htx", "sol"),
    ("bitget", "btc"),
    ("bitget", "eth"),
    ("bitget", "sol"),
]

DEFAULT_PORTS = {
    ("binance", "btc"): 8086,
    ("binance", "eth"): 8087,
    ("binance", "sol"): 8088,
    ("binance", "bnb"): 8089,
    ("htx", "btc"): 9086,
    ("htx", "eth"): 9087,
    ("htx", "sol"): 9088,
    ("bitget", "btc"): 7086,
    ("bitget", "eth"): 7087,
    ("bitget", "sol"): 7089,
}

EXCHANGE_LABEL = {"binance": "Binance", "htx": "HTX", "bitget": "Bitget"}
HEARTBEAT_WARN_SEC = 180
HEARTBEAT_FAIL_SEC = 600
LOG_STALE_WARN_SEC = 900
MODEL_WARN_DAYS = 14

OPENER = urlrequest.build_opener(urlrequest.ProxyHandler({}))


def paint(text, code):
    return f"\033[{code}m{text}\033[0m" if USE_COLOR else text


def c_green(t):
    return paint(t, "32")


def c_yellow(t):
    return paint(t, "33")


def c_red(t):
    return paint(t, "31")


def c_bold(t):
    return paint(t, "1")


def c_dim(t):
    return paint(t, "2")


def run_cmd(args, timeout=5):
    try:
        env = os.environ.copy()
        env["LC_ALL"] = "C"
        env.pop("LANGUAGE", None)
        p = subprocess.run(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except Exception as exc:
        return 127, "", str(exc)


def load_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except FileNotFoundError:
        return None, "文件不存在"
    except PermissionError:
        return None, "无权限读取"
    except Exception as exc:
        return None, f"JSON 解析失败: {exc}"


def relpath(path):
    try:
        return str(Path(path).relative_to(ROOT))
    except Exception:
        return str(path)


def short_err(text, limit=140):
    text = " ".join(str(text).split())
    for old, new in (
        ("<urlopen error ", ""),
        ("Connection refused", "连接被拒绝（端口未监听）"),
        ("No connection could be made because the target machine actively refused it", "连接被拒绝（端口未监听）"),
        ("timed out", "超时"),
    ):
        text = text.replace(old, new)
    if text.endswith(">"):
        text = text[:-1]
    return text if len(text) <= limit else text[: limit - 3] + "..."


def fmt_age(seconds):
    sec = max(0.0, float(seconds))
    if sec < 60:
        return f"{int(sec)}秒"
    if sec < 3600:
        return f"{sec / 60:.1f}分钟"
    if sec < 86400:
        return f"{sec / 3600:.1f}小时"
    return f"{sec / 86400:.1f}天"


def fmt_duration(seconds):
    sec = int(max(0.0, float(seconds)))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    if days > 0:
        return f"{days}天{hours}小时"
    if hours > 0:
        return f"{hours}小时{mins}分"
    if mins > 0:
        return f"{mins}分{int(rem % 60)}秒"
    return f"{sec}秒"


def fmt_epoch(ts):
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return "-"


def fmt_systemd_time(value):
    value = (value or "").strip()
    if not value or value.lower() in ("n/a", "never", "0"):
        return None
    if value.isdigit():
        try:
            return datetime.fromtimestamp(int(value) / 1_000_000).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return value
    m = re.match(r"^[A-Za-z]{3}\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\s+\S+)$", value)
    if m:
        return m.group(1)
    return value


def read_tail_lines(path, max_bytes=512 * 1024):
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - max_bytes)
            fh.seek(start)
            data = fh.read()
        if not data:
            return []
        lines = data.decode("utf-8", "replace").splitlines()
        if start > 0 and lines:
            lines = lines[1:]
        return lines
    except Exception:
        return []


def tail_nonempty(path, n=1):
    if not Path(path).exists():
        return ""
    lines = [ln.strip() for ln in read_tail_lines(path, 128 * 1024) if ln.strip()]
    if not lines:
        return ""
    return short_err(" | ".join(lines[-n:]), 220)


def last_error_snippet(path):
    if not Path(path).exists():
        return ""
    lines = [ln.strip() for ln in read_tail_lines(path, 128 * 1024) if ln.strip()]
    for ln in reversed(lines):
        if re.search(r" - (?:ERROR|CRITICAL|FATAL) - |Traceback|(?:Error|Exception|Timeout)", ln):
            return short_err(ln, 220)
    return short_err(lines[-1], 220) if lines else ""


def systemctl_show(unit, props):
    args = ["systemctl", "--no-pager", "show"] + [f"--property={p}" for p in props] + [unit]
    rc, out, _ = run_cmd(args, timeout=6)
    if rc != 0 and not out:
        return {}
    data = {}
    for line in out.splitlines():
        if "=" in line:
            key, val = line.split("=", 1)
            data[key.strip()] = val.strip()
    return data


def http_get_json(port, path, username=None, password=None, timeout=4.0):
    url = f"http://127.0.0.1:{port}{path}"
    req = urlrequest.Request(url, method="GET")
    if username is not None or password is not None:
        token = base64.b64encode(f"{username or ''}:{password or ''}".encode("utf-8")).decode("ascii")
        req.add_header("Authorization", f"Basic {token}")
    try:
        with OPENER.open(req, timeout=timeout) as resp:
            body = resp.read(200000).decode("utf-8", "replace")
            try:
                data = json.loads(body)
            except Exception:
                data = None
            return True, getattr(resp, "status", 200), data, body
    except urlerror.HTTPError as exc:
        try:
            body = exc.read(4096).decode("utf-8", "replace")
        except Exception:
            body = ""
        return False, exc.code, None, body
    except Exception as exc:
        return False, None, None, str(exc)


_PROC_CACHE = None


def proc_cmds():
    global _PROC_CACHE
    if _PROC_CACHE is not None:
        return _PROC_CACHE
    result = []
    proc = Path("/proc")
    if proc.exists():
        for d in proc.iterdir():
            if not d.name.isdigit():
                continue
            try:
                raw = (d / "cmdline").read_bytes()
            except Exception:
                continue
            if raw:
                result.append((int(d.name), raw.replace(b"\0", b" ").decode("utf-8", "replace")))
    _PROC_CACHE = result
    return result


def find_procs_by_runtime(runtime_path):
    target = str(runtime_path)
    return [
        pid
        for pid, cmd in proc_cmds()
        if pid != os.getpid() and "freqtrade" in cmd and "trade" in cmd and target in cmd
    ]


def build_spec(exchange, coin):
    coin = coin.lower()
    label = f"{EXCHANGE_LABEL.get(exchange, exchange)} · {coin.upper()}/USDT:USDT"
    if exchange == "binance" and coin == "btc":
        cfg = ROOT / "user_data/config_btc_dynamic_1d_live.json"
        runtime = ROOT / "user_data/.runtime_config_btc_dynamic_live.json"
        strategy = "BtcDynamicSell"
        service = "freqtrade-btc-dynamic.service"
        timer = "freqtrade-btc-data.timer"
        data_service = "freqtrade-btc-data.service"
        stdout_log = ROOT / "logs/ds_binance_btc_live_stdout.log"
        stderr_log = ROOT / "logs/ds_binance_btc_live_stderr.log"
        keylog = ROOT / "logs/dynamic_sell/ds_binance_btc_live.log"
        data_update_log = ROOT / "logs/ds_binance_btc_data_update.log"
        live_data_log = ROOT / "logs/ds_binance_btc_live_data.log"
        model_registry = ROOT / "user_data/models/btc_dynamic_sell_btc/registry.json"
    elif exchange == "binance":
        cfg = ROOT / f"user_data/config_other_dynamic_1d_{coin}_live.json"
        runtime = ROOT / f"user_data/.runtime_config_other_dynamic_{coin}_live.json"
        strategy = "OtherDynamicSell"
        service = f"freqtrade-other-dynamic@{coin}.service"
        timer = f"freqtrade-other-dynamic-data@{coin}.timer"
        data_service = f"freqtrade-other-dynamic-data@{coin}.service"
        stdout_log = ROOT / f"logs/ds_binance_{coin}_live_stdout.log"
        stderr_log = ROOT / f"logs/ds_binance_{coin}_live_stderr.log"
        keylog = ROOT / f"logs/dynamic_sell/ds_binance_{coin}_live.log"
        data_update_log = ROOT / f"logs/ds_binance_{coin}_data_update.log"
        live_data_log = ROOT / f"logs/ds_binance_{coin}_live_data.log"
        model_registry = ROOT / f"user_data/models/other_dynamic_sell_{coin}/registry.json"
    else:
        dirname = "htx_dynamic_sell" if exchange == "htx" else "bitget_dynamic_sell"
        cfg_dir = ROOT / "user_data" / dirname
        cfg = cfg_dir / f"config_{exchange}_dynamic_1d_{coin}_live.json"
        runtime = ROOT / f"user_data/.runtime_config_{exchange}_dynamic_{coin}_live.json"
        strategy = "HtxDynamicSell" if exchange == "htx" else "BitgetDynamicSell"
        service = f"freqtrade-{exchange}-dynamic@{coin}.service"
        timer = f"freqtrade-{exchange}-dynamic-data@{coin}.timer"
        data_service = f"freqtrade-{exchange}-dynamic-data@{coin}.service"
        stdout_log = ROOT / f"logs/ds_{exchange}_{coin}_live_stdout.log"
        stderr_log = ROOT / f"logs/ds_{exchange}_{coin}_live_stderr.log"
        keylog = ROOT / f"logs/dynamic_sell/ds_{exchange}_{coin}_live.log"
        data_update_log = ROOT / f"logs/ds_{exchange}_{coin}_data_update.log"
        live_data_log = ROOT / f"logs/ds_{exchange}_{coin}_live_data.log"
        if coin == "btc":
            model_registry = ROOT / "user_data/models/btc_dynamic_sell_btc/registry.json"
        else:
            model_registry = ROOT / f"user_data/models/other_dynamic_sell_{coin}/registry.json"
    return {
        "exchange": exchange,
        "coin": coin,
        "label": label,
        "cfg": cfg,
        "runtime": runtime,
        "strategy": strategy,
        "service": service,
        "timer": timer,
        "data_service": data_service,
        "stdout_log": stdout_log,
        "stderr_log": stderr_log,
        "keylog": keylog,
        "data_update_log": data_update_log,
        "live_data_log": live_data_log,
        "model_registry": model_registry,
    }


def discover_specs():
    found = set(EXPECTED)
    user_data = ROOT / "user_data"
    for p in user_data.glob("config_other_dynamic_1d_*_live.json"):
        coin = p.name[len("config_other_dynamic_1d_") : -len("_live.json")].lower()
        if coin:
            found.add(("binance", coin))
    for exchange, dirname in (("htx", "htx_dynamic_sell"), ("bitget", "bitget_dynamic_sell")):
        prefix = f"config_{exchange}_dynamic_1d_"
        for p in (user_data / dirname).glob(f"{prefix}*_live.json"):
            coin = p.name[len(prefix) : -len("_live.json")].lower()
            if coin:
                found.add((exchange, coin))
    ordered = [key for key in EXPECTED if key in found]
    ordered.extend(sorted(found - set(EXPECTED), key=lambda x: (x[0], x[1])))
    specs = [build_spec(ex, coin) for ex, coin in ordered]
    if not FILTERS:
        return specs, []

    selected = []
    unmatched_filters = set(FILTERS)
    for spec in specs:
        names = {
            spec["exchange"].lower(),
            spec["coin"].lower(),
            f"{spec['exchange'].lower()}:{spec['coin'].lower()}",
            f"{spec['exchange'].lower()}-{spec['coin'].lower()}",
        }
        if names & set(FILTERS):
            selected.append(spec)
            unmatched_filters -= set(FILTERS) & names
    return selected, sorted(unmatched_filters)


def check_config_perms(path, warns, label):
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except Exception:
        return
    if mode & 0o077:
        warns.append(f"{label}权限为 {mode:o}（含组/其他权限，建议 chmod 600）")


TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})[,.]\d+")
LEVEL_RE = re.compile(r"\s+-\s+(ERROR|CRITICAL|FATAL)\s+-\s+(.*)$")
EXC_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Timeout|Exceeded|Unavailable|Interrupt))\b")
AUTH_RE = re.compile(
    r"AuthenticationError|InvalidApiKey|Invalid API[- ]key|PermissionDenied|permission denied|"
    r"API-key format invalid|Signature for this request is not valid|Invalid API-key, IP, or permissions|"
    r"exchange.*(?:reject|unauthorized).*key",
    re.IGNORECASE,
)
TRANSIENT_RE = re.compile(
    r"RequestTimeout|NetworkError|ConnectionError|ConnectTimeout|ReadTimeout|TimeoutError|Timeout\b|"
    r"ExchangeNotAvailable|Could not load markets|DDoSProtection|RateLimitExceeded|TooManyRequests|"
    r"TemporaryRedirect|502 Bad Gateway|503 Service|504 Gateway|Remote end closed|Connection reset|"
    r"ECONNRESET|ETIMEDOUT|ENOTFOUND|getaddrinfo|SSLError|ExchangeNotAvailable",
    re.IGNORECASE,
)


def scan_log_errors(path, cutoff):
    lines = read_tail_lines(path, 768 * 1024)
    if not lines:
        return []
    entries = []
    cur_ts = None
    current_entry = None
    for line in lines:
        m = TS_RE.match(line)
        if m:
            try:
                cur_ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                cur_ts = None
        m2 = LEVEL_RE.search(line)
        if m2:
            msg = m2.group(2).strip()
            if msg.startswith("[KEY]") or "[KEY]" in msg[:12]:
                current_entry = None
                continue
            entry = {"ts": cur_ts, "level": m2.group(1), "msg": msg, "extra": ""}
            entries.append(entry)
            current_entry = entry
            continue
        s = line.strip()
        if current_entry is not None:
            if EXC_RE.match(s):
                current_entry["extra"] += " " + EXC_RE.match(s).group(1)
                current_entry = None
            elif (
                s.startswith("Traceback")
                or s.startswith("File ")
                or s.startswith("raise ")
                or s.startswith("During handling")
                or s.startswith("The above exception")
                or s.startswith("^")
                or not s
            ):
                pass
            else:
                current_entry = None
    recent = []
    for e in entries:
        if e["ts"] is None or e["ts"] < cutoff:
            continue
        recent.append(e)
    return recent


def classify_error(entry):
    text = entry["msg"] + " " + entry.get("extra", "")
    if AUTH_RE.search(text):
        return "auth"
    if TRANSIENT_RE.search(text):
        return "transient"
    return "other"


def merge_error_entries(*lists):
    seen = set()
    merged = []
    for entries in lists:
        for e in entries:
            key = (
                e["ts"].strftime("%Y-%m-%d %H:%M:%S") if e.get("ts") else "",
                " ".join(e["msg"].split())[:120],
                classify_error(e),
            )
            if key in seen:
                continue
            seen.add(key)
            merged.append(e)
    merged.sort(key=lambda x: x.get("ts") or datetime.min)
    return merged


def error_samples(entries, max_items=2):
    samples = []
    seen = set()
    for e in reversed(entries):
        text = " ".join(e["msg"].split())
        extra = e.get("extra", "").strip()
        if extra and extra not in text:
            text = f"{text} [{extra}]"
        short = short_err(text, 130)
        if short in seen:
            continue
        seen.add(short)
        ts = e["ts"].strftime("%H:%M:%S") if e.get("ts") else "--:--:--"
        samples.append(f"{ts} {short}")
        if len(samples) >= max_items:
            break
    return "；".join(samples)


def parse_keylog(path):
    result = {"exists": path.exists(), "last": None, "bad": [], "total_24h": 0}
    if not result["exists"]:
        return result
    now = datetime.now()
    cutoff = now - timedelta(hours=24)
    files = [path]
    yesterday = (now.date() - timedelta(days=1)).isoformat()
    rotated = path.with_name(f"{path.stem}.{yesterday}{path.suffix}")
    if rotated.exists():
        files.append(rotated)
    line_re = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s*(?:北京|（北京时间）)\s*\| .*? \| (\[[^\]]+\]) \| (.*)$")
    for file_path in files:
        for line in read_tail_lines(file_path, 256 * 1024):
            m = line_re.match(line.strip())
            if not m:
                continue
            try:
                ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            tag = m.group(2)
            text = m.group(3).strip()
            if result["last"] is None or ts >= result["last"][0]:
                result["last"] = (ts, tag, text)
            if ts >= cutoff:
                result["total_24h"] += 1
                if tag in ("[异常]", "[非正常平仓]"):
                    result["bad"].append((ts, tag, text))
    result["bad"].sort(key=lambda x: x[0])
    return result


def fmt_num(value, digits=4):
    try:
        return f"{float(value):.{digits}f}"
    except Exception:
        return str(value)


def check_instance(spec):
    fails = []
    warns = []
    lines = []

    def add_fail(text):
        if text not in fails:
            fails.append(text)

    def add_warn(text):
        if text not in warns:
            warns.append(text)

    # ---------- 1. 配置 ----------
    cfg_path = spec["cfg"]
    runtime_path = spec["runtime"]
    base_cfg, base_err = load_json(cfg_path)
    base_ok = isinstance(base_cfg, dict)
    if not base_ok:
        add_fail(f"live 配置异常: {relpath(cfg_path)}（{base_err}）")
        base_cfg = {}
    else:
        check_config_perms(cfg_path, warns, "live 配置")

    runtime_cfg = {}
    runtime_ok = False
    if runtime_path.exists():
        loaded, rt_err = load_json(runtime_path)
        if isinstance(loaded, dict):
            runtime_cfg = loaded
            runtime_ok = True
            check_config_perms(runtime_path, warns, "运行时配置")
        else:
            add_warn(f"运行时配置解析失败: {relpath(runtime_path)}（{rt_err}）")
    effective = runtime_cfg if runtime_ok else base_cfg

    dry_run = effective.get("dry_run", base_cfg.get("dry_run"))
    if dry_run is True:
        add_warn("配置 dry_run=true（当前应为实盘配置）")
    actual_strategy = effective.get("strategy") or base_cfg.get("strategy")
    if actual_strategy and actual_strategy != spec["strategy"]:
        add_warn(f"配置 strategy={actual_strategy} 与预期 {spec['strategy']} 不一致")

    api_cfg = effective.get("api_server") if isinstance(effective.get("api_server"), dict) else {}
    port = api_cfg.get("listen_port") or DEFAULT_PORTS.get((spec["exchange"], spec["coin"]))
    api_user = api_cfg.get("username")
    api_pass = api_cfg.get("password")
    db_url = effective.get("db_url") or base_cfg.get("db_url")

    # 关键日志文件若被配置覆盖
    keylog_path = spec["keylog"]
    key_prefix = "btc" if spec["exchange"] == "binance" and spec["coin"] == "btc" else "ds"
    cfg_keylog = effective.get(f"{key_prefix}_keylog_file") or base_cfg.get(f"{key_prefix}_keylog_file")
    if cfg_keylog:
        p = Path(str(cfg_keylog))
        keylog_path = p if p.is_absolute() else ROOT / p

    # ---------- 2. systemd 服务 ----------
    svc_active = False
    svc_enabled = False
    pid = 0
    uptime = None
    nrestarts = None
    svc_props = systemctl_show(
        spec["service"],
        ["LoadState", "ActiveState", "SubState", "UnitFileState", "MainPID", "NRestarts", "ActiveEnterTimestampMonotonic"],
    )
    if not svc_props:
        add_fail(f"无法读取服务状态（systemctl show 失败）: {spec['service']}")
        lines.append("服务: 状态未知")
    elif svc_props.get("LoadState") == "not-found":
        add_fail(f"systemd 服务未安装: {spec['service']}")
        lines.append(f"服务: 未安装（{spec['service']}）")
    else:
        state = svc_props.get("ActiveState", "unknown")
        sub = svc_props.get("SubState", "")
        ufs = svc_props.get("UnitFileState", "")
        svc_active = state == "active"
        svc_enabled = ufs in ("enabled", "enabled-runtime")
        try:
            pid = int(svc_props.get("MainPID") or 0)
        except ValueError:
            pid = 0
        try:
            nrestarts = int(svc_props.get("NRestarts") or 0)
        except ValueError:
            nrestarts = None
        if svc_active:
            mono = svc_props.get("ActiveEnterTimestampMonotonic", "")
            if mono.isdigit():
                try:
                    boot_sec = float(Path("/proc/uptime").read_text().split()[0])
                    uptime = max(0.0, boot_sec - int(mono) / 1_000_000)
                except Exception:
                    uptime = None
            if pid <= 0:
                add_fail("服务状态为 active 但 MainPID 为空")
            else:
                procs = find_procs_by_runtime(runtime_path)
                if len(procs) > 1:
                    add_fail(f"检测到 {len(procs)} 个进程共用同一运行时配置（PID: {', '.join(map(str, procs))}）")
                try:
                    cmdline = (Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")).strip()
                    if cmdline and "freqtrade" not in cmdline:
                        add_warn(f"主进程 PID={pid} 命令行不含 freqtrade（{short_err(cmdline, 80)}）")
                except Exception:
                    pass
            if not svc_enabled:
                add_warn(f"服务未设置开机自启（UnitFileState={ufs or '未知'}）")
            if nrestarts is not None and nrestarts >= 3:
                add_warn(f"服务累计自动重启 {nrestarts} 次（NRestarts）")
            parts = [f"{state}/{sub or '-'}", f"开机自启={'是' if svc_enabled else '否'}", f"PID={pid}"]
            if uptime is not None:
                parts.append(f"运行 {fmt_duration(uptime)}")
            if nrestarts is not None:
                parts.append(f"重启 {nrestarts} 次")
            lines.append("服务: " + " | ".join(parts))
        else:
            detail = f"服务未运行（{state}/{sub or '-'}）"
            extra_props = systemctl_show(spec["service"], ["Result", "ExecMainStatus"])
            if extra_props:
                res = extra_props.get("Result", "")
                code = extra_props.get("ExecMainStatus", "")
                if res and res != "success":
                    detail += f"，Result={res}，退出码={code or '?'}"
            tail_line = tail_nonempty(spec["stderr_log"], 1) or last_error_snippet(spec["stdout_log"])
            if tail_line:
                detail += f"；最近错误: {tail_line}"
            add_fail(detail)
            ufs_txt = f"（UnitFileState={ufs or '未知'}）" if ufs else ""
            lines.append(f"服务: {state}/{sub or '-'}{ufs_txt}")
            if not svc_enabled:
                add_warn(f"服务未设置开机自启（UnitFileState={ufs or '未知'}）")

    if svc_active and not runtime_ok:
        add_warn(f"运行时配置缺失/不可用: {relpath(runtime_path)}（API 端口/账号可能来自旧值）")

    # ---------- 3. API / 心跳 ----------
    ping_ok = False
    if not port:
        add_fail("无法确定 API 端口（配置缺少 api_server.listen_port）")
        lines.append("API : 端口未知")
    else:
        ok, status, data, body = http_get_json(port, "/api/v1/ping")
        if ok and isinstance(data, dict) and data.get("status") == "pong":
            ping_ok = True
            api_line = f"API : 127.0.0.1:{port} ping=ok"
        else:
            if status:
                reason = f"HTTP {status} {short_err(body, 80)}"
            else:
                reason = short_err(body, 100)
            add_fail(f"API 探测失败（127.0.0.1:{port}/api/v1/ping，{reason}）")
            api_line = f"API : 127.0.0.1:{port} 不可用"
        if ping_ok:
            if api_user and api_pass:
                h_ok, h_status, h_data, h_body = http_get_json(port, "/api/v1/health", api_user, api_pass)
                if h_status == 401:
                    add_fail("API /health 鉴权失败（运行时配置用户名/密码与进程不一致）")
                    api_line += " | 心跳: 鉴权失败"
                elif not h_ok or not isinstance(h_data, dict):
                    reason = f"HTTP {h_status} {short_err(h_body, 60)}" if h_status else short_err(h_body, 80)
                    add_warn(f"API /health 读取失败（{reason}）")
                    api_line += " | 心跳: 读取失败"
                else:
                    ts = h_data.get("last_process_ts")
                    if ts is None:
                        if uptime is not None and uptime < 120:
                            add_warn("策略刚启动，尚未完成首轮处理（API 无心跳）")
                            api_line += " | 心跳: 启动中"
                        else:
                            add_fail("API /health 无心跳（策略可能卡住或尚未完成首轮处理）")
                            api_line += " | 心跳: 无"
                    else:
                        age = max(0.0, time.time() - float(ts))
                        if age > HEARTBEAT_FAIL_SEC:
                            add_fail(
                                f"策略心跳停滞 {fmt_duration(age)}（上次处理 {fmt_epoch(ts)}，"
                                f"阈值 {HEARTBEAT_FAIL_SEC} 秒）"
                            )
                        elif age > HEARTBEAT_WARN_SEC:
                            add_warn(
                                f"策略心跳延迟 {int(age)} 秒（上次处理 {fmt_epoch(ts)}，"
                                f"阈值 {HEARTBEAT_WARN_SEC} 秒）"
                            )
                        api_line += f" | 心跳 {fmt_age(age)}前"
            else:
                add_warn("API 配置缺少 username/password，跳过心跳检查")
                api_line += " | 心跳: 未检查"
        lines.append(api_line)

    # ---------- 4. 日志 ----------
    # freqtrade 的 Python logging 默认写 stderr，stdout 可能只有少量/空输出；两者取最新修改时间
    log_age = None
    for log_path in (spec["stdout_log"], spec["stderr_log"]):
        if not log_path.exists():
            continue
        try:
            age = max(0.0, time.time() - log_path.stat().st_mtime)
        except Exception:
            continue
        if log_age is None or age < log_age:
            log_age = age
    if log_age is not None:
        if svc_active and log_age > LOG_STALE_WARN_SEC:
            add_warn(
                f"日志已 {fmt_age(log_age)}未更新（{relpath(spec['stdout_log'])} / {relpath(spec['stderr_log'])}）"
            )
    elif svc_active:
        add_warn(f"日志文件不存在: {relpath(spec['stdout_log'])} / {relpath(spec['stderr_log'])}")

    cutoff = datetime.now() - timedelta(minutes=WINDOW_MIN)
    raw_errs = []
    for log_path in (spec["stdout_log"], spec["stderr_log"]):
        if log_path.exists():
            raw_errs.extend(scan_log_errors(log_path, cutoff))
    errs = merge_error_entries(raw_errs)
    auth_errs = [e for e in errs if classify_error(e) == "auth"]
    trans_errs = [e for e in errs if classify_error(e) == "transient"]
    other_errs = [e for e in errs if classify_error(e) == "other"]
    if auth_errs:
        add_fail(
            f"近 {WINDOW_MIN} 分钟出现接口鉴权/权限错误 {len(auth_errs)} 条（{error_samples(auth_errs)}）"
        )
    if other_errs:
        add_warn(f"近 {WINDOW_MIN} 分钟日志错误 {len(other_errs)} 条（非网络类: {error_samples(other_errs)}）")
    if trans_errs:
        add_warn(
            f"近 {WINDOW_MIN} 分钟网络/接口波动 {len(trans_errs)} 条（{error_samples(trans_errs)}；心跳正常时多为短暂网络问题）"
        )
    log_meta = f"日志 {fmt_age(log_age)}前更新" if log_age is not None else "日志文件不存在"
    if errs:
        log_count = f"近{WINDOW_MIN}分钟 ERROR/CRITICAL {len(errs)} 条（网络{len(trans_errs)}，鉴权{len(auth_errs)}，其他{len(other_errs)}）"
    else:
        log_count = f"近{WINDOW_MIN}分钟 ERROR/CRITICAL 0 条"
    lines.append(f"日志: {log_meta} | {log_count}")

    # ---------- 5. 数据定时器 ----------
    timer_props = systemctl_show(
        spec["timer"], ["LoadState", "ActiveState", "UnitFileState", "LastTriggerUSec", "NextElapseUSecRealtime"]
    )
    data_parts = []
    if not timer_props or timer_props.get("LoadState") == "not-found":
        add_warn(f"数据定时器未安装: {spec['timer']}")
        data_parts.append("数据定时器 未安装")
    else:
        ta = timer_props.get("ActiveState", "unknown")
        te = timer_props.get("UnitFileState", "")
        data_parts.append(f"定时器 {ta}/{'enabled' if te in ('enabled', 'enabled-runtime') else (te or '未知')}")
        if ta != "active":
            add_warn(f"数据定时器未运行（{ta}）: {spec['timer']}")
        if te not in ("enabled", "enabled-runtime"):
            add_warn(f"数据定时器未设置开机自启（{te or '未知'}）: {spec['timer']}")
        last_trigger = fmt_systemd_time(timer_props.get("LastTriggerUSec"))
        if last_trigger:
            data_parts.append(f"上次触发 {last_trigger}")
        else:
            data_parts.append("上次触发 尚未触发")
        ds_props = systemctl_show(spec["data_service"], ["Result", "ExecMainStatus", "ActiveState"])
        if ds_props:
            res = ds_props.get("Result", "")
            code = ds_props.get("ExecMainStatus", "")
            if res and res != "success":
                add_warn(f"上次数据更新失败（Result={res}，退出码={code or '?'}）")
                data_parts.append(f"上次结果 {res}({code or '?'})")
            elif res == "success":
                data_parts.append("上次结果 success")
    lines.append("数据: " + " | ".join(data_parts))

    # ---------- 6. 数据库 ----------
    if db_url:
        db_text = str(db_url)
        if not db_text.startswith("sqlite"):
            lines.append("持仓: 非 SQLite 数据库，跳过持仓统计")
        else:
            raw_path = db_text[len("sqlite:///") :] if db_text.startswith("sqlite:///") else db_text
            db_path = Path(raw_path)
            if not db_path.is_absolute():
                db_path = ROOT / db_path
            if not db_path.exists():
                add_warn(f"数据库文件不存在: {relpath(db_path)}")
                lines.append("持仓: 数据库文件不存在")
            else:
                try:
                    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=2.0)
                    cols = {row[1] for row in con.execute("PRAGMA table_info(trades)")}
                    if not cols:
                        add_warn("数据库缺少 trades 表")
                        lines.append("持仓: 无法读取（无 trades 表）")
                    else:
                        select_cols = [
                            c
                            for c in ("id", "pair", "is_short", "leverage", "stake_amount", "open_rate", "stop_loss", "open_date")
                            if c in cols
                        ]
                        open_rows = []
                        if "is_open" in cols and select_cols:
                            open_rows = con.execute(
                                f"SELECT {', '.join(select_cols)} FROM trades WHERE is_open=1"
                            ).fetchall()
                        closed_count = 0
                        last_close = ""
                        if "is_open" in cols:
                            closed_count = con.execute("SELECT COUNT(*) FROM trades WHERE is_open=0").fetchone()[0]
                            if "close_date" in cols:
                                r = con.execute("SELECT MAX(close_date) FROM trades WHERE is_open=0").fetchone()
                                if r and r[0]:
                                    last_close = str(r[0])[:19]
                        con.close()
                        if open_rows:
                            parts = []
                            for row in open_rows[:3]:
                                d = dict(zip(select_cols, row))
                                side = "空" if d.get("is_short") else "多"
                                lev = d.get("leverage")
                                lev_s = f"{float(lev):g}x" if lev is not None else "-"
                                stake = fmt_num(d.get("stake_amount"), 2)
                                rate = fmt_num(d.get("open_rate"), 4)
                                stop = fmt_num(d.get("stop_loss"), 4) if d.get("stop_loss") is not None else "-"
                                od = str(d.get("open_date") or "")[:19]
                                parts.append(
                                    f"#{d.get('id', '?')} {d.get('pair', '?')} {side} {lev_s} "
                                    f"保证金{stake} 开仓价{rate} 止损{stop} 开仓{od}"
                                )
                            if len(open_rows) > 3:
                                parts.append(f"等 {len(open_rows)} 笔")
                            hold_text = f"持仓 {len(open_rows)} 笔（{'；'.join(parts)}）| 已平仓 {closed_count} 笔"
                        else:
                            hold_text = f"空仓 | 已平仓 {closed_count} 笔"
                        if last_close:
                            hold_text += f"（最近平仓 {last_close}）"
                        lines.append("持仓: " + hold_text)
                except Exception as exc:
                    add_warn(f"数据库读取失败: {short_err(exc, 100)}")
                    lines.append("持仓: 数据库读取失败")
    else:
        lines.append("持仓: 配置无 db_url，跳过")

    # ---------- 7. 关键事件日志 ----------
    kl = parse_keylog(keylog_path)
    if not kl["exists"]:
        key_text = "尚未生成（首次事件时创建）"
    else:
        last = kl["last"]
        if last:
            last_ts, last_tag, last_text = last
            key_text = f"最近 {last_ts.strftime('%m-%d %H:%M:%S')} {last_tag} {short_err(last_text, 60)}"
        else:
            key_text = "文件存在但无有效记录"
        key_text += f" | 近24小时事件 {kl['total_24h']} 条"
        if kl["bad"]:
            bad_parts = []
            for ts, tag, text in kl["bad"][-2:]:
                bad_parts.append(f"{ts.strftime('%m-%d %H:%M:%S')} {tag} {short_err(text, 70)}")
            add_warn(f"近 24 小时关键日志有异常事件 {len(kl['bad'])} 条（{'；'.join(bad_parts)}）")
    lines.append("关键: " + key_text)

    # ---------- 8. 模型有效期 ----------
    model_path = spec["model_registry"]
    if not model_path.exists():
        add_warn(f"模型 registry 不存在: {relpath(model_path)}")
        lines.append("模型: registry 不存在")
    else:
        mdata, merr = load_json(model_path)
        if not isinstance(mdata, dict):
            add_warn(f"模型 registry 解析失败: {relpath(model_path)}（{merr}）")
            lines.append("模型: registry 解析失败")
        else:
            live = mdata.get("live") if isinstance(mdata.get("live"), dict) else {}
            scheme = live.get("scheme", "-")
            fold = live.get("fold", "-")
            test_end = str(live.get("test_end", "")).strip()
            exp_date = None
            if test_end:
                try:
                    exp_date = datetime.strptime(test_end.split()[0], "%Y-%m-%d").date()
                except ValueError:
                    exp_date = None
            if exp_date is not None:
                days = (exp_date - date.today()).days
                if days < 0:
                    add_warn(
                        f"模型已过期 {-days} 天（{scheme}/{fold} 有效期至 {exp_date.isoformat()}；"
                        "策略仅告警不拦截，请更新新一期模型/registry）"
                    )
                    suffix = f"（已过期 {-days} 天）"
                elif days <= MODEL_WARN_DAYS:
                    add_warn(
                        f"模型将在 {days} 天后到期（{scheme}/{fold} 有效期至 {exp_date.isoformat()}；"
                        "请提前导出新一期模型并更新 registry）"
                    )
                    suffix = f"（剩 {days} 天）"
                else:
                    suffix = f"（剩 {days} 天）"
                lines.append(f"模型: {scheme}/{fold} 有效至 {exp_date.isoformat()}{suffix}")
            else:
                lines.append(f"模型: {scheme}/{fold}（registry 无有效 test_end）")

    # ---------- 判定 ----------
    if fails:
        status = "FAIL"
    elif warns:
        status = "WARN"
    else:
        status = "OK"
    return {"status": status, "fails": fails, "warns": warns, "lines": lines}


def main():
    specs, unmatched = discover_specs()
    if not specs:
        print("[错误] 没有匹配到任何策略；请检查过滤条件（可用: binance/htx/bitget/btc/eth/bnb/sol/binance:btc ...）", file=sys.stderr)
        return 2

    git_ver = "未知"
    rc, out, _ = run_cmd(["git", "-C", str(ROOT), "log", "-1", "--format=%h %s"], timeout=4)
    if rc == 0 and out:
        git_ver = out

    disk_text = "未知"
    global_issues = []
    try:
        du = shutil.disk_usage(str(ROOT))
        free_gb = du.free / (1024 ** 3)
        total_gb = du.total / (1024 ** 3)
        used_pct = (du.used / du.total * 100.0) if du.total else 0.0
        disk_text = f"可用 {free_gb:.1f}GB / {total_gb:.1f}GB（已用 {used_pct:.1f}%）"
        if used_pct >= 98 or free_gb < 0.5:
            global_issues.append(("FAIL", f"磁盘空间严重不足：{disk_text}"))
        elif used_pct >= 92 or free_gb < 2.0:
            global_issues.append(("WARN", f"磁盘空间偏低：{disk_text}"))
    except Exception:
        pass

    now_txt = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    print("=" * 86)
    print(c_bold(" Freqtrade 实盘策略健康检查（只读）"))
    print(f" 时间: {now_txt} | 主机: {socket.gethostname()} | 仓库: {ROOT}")
    print(f" 版本: {short_err(git_ver, 72)}")
    filter_txt = f" | 过滤: {' '.join(FILTERS)}" if FILTERS else ""
    print(f" 检查: {len(specs)} 个策略 | 日志错误窗口: 近 {WINDOW_MIN} 分钟{filter_txt}")
    print(f" 磁盘: {disk_text}")
    if unmatched:
        print(c_yellow(f" 提示: 未匹配到策略的过滤条件: {' '.join(unmatched)}"))
    print("=" * 86)

    results = []
    for idx, spec in enumerate(specs, 1):
        res = check_instance(spec)
        results.append((spec, res))
        if res["status"] == "OK":
            badge = c_green("[ 正常 ]")
        elif res["status"] == "WARN":
            badge = c_yellow("[ 警告 ]")
        else:
            badge = c_red("[ 异常 ]")
        title = f"[{idx:>2}/{len(specs)}] {spec['label']} · {spec['strategy']}"
        print()
        print(f"{c_bold(title)}  ==> {badge}")
        for line in res["lines"]:
            print(f"   {line}")
        if res["fails"] or res["warns"]:
            print(c_bold("   异常/警告:"))
            for text in res["fails"]:
                print(f"     - {c_red('[异常]')} {text}")
            for text in res["warns"]:
                print(f"     - {c_yellow('[警告]')} {text}")

    ok_cnt = sum(1 for _, r in results if r["status"] == "OK")
    warn_cnt = sum(1 for _, r in results if r["status"] == "WARN")
    fail_cnt = sum(1 for _, r in results if r["status"] == "FAIL")
    global_fail = any(lvl == "FAIL" for lvl, _ in global_issues)
    global_warn = any(lvl == "WARN" for lvl, _ in global_issues)

    print()
    print("=" * 86)
    print(
        c_bold(
            f" 汇总: 共检查 {len(results)} 个策略 | 正常 {ok_cnt} | 警告 {warn_cnt} | 异常 {fail_cnt}"
        )
    )
    if global_issues:
        print(" 全局检查问题:")
        for lvl, text in global_issues:
            tag = c_red("[异常]") if lvl == "FAIL" else c_yellow("[警告]")
            print(f"   - {tag} {text}")

    problems = [(spec, res) for spec, res in results if res["status"] != "OK"]
    if problems:
        print(" 异常/警告明细:")
        for spec, res in problems:
            tag = c_red("[异常]") if res["status"] == "FAIL" else c_yellow("[警告]")
            print(f"   - {tag} {spec['label']}")
            for text in res["fails"]:
                print(f"        · [异常] {text}")
            for text in res["warns"]:
                print(f"        · [警告] {text}")
    else:
        print(c_green(f" 结论: 全部 {len(results)} 个策略运行正常，未发现异常或警告。"))
    if global_fail or fail_cnt:
        rc = 2
    elif global_warn or warn_cnt:
        rc = 1
    else:
        rc = 0
    rc_txt = {0: "全部正常", 1: "存在警告", 2: "存在异常"}[rc]
    color_fn = {0: c_green, 1: c_yellow, 2: c_red}[rc]
    print(f" 退出码: {rc}（{color_fn(rc_txt)}）")
    print("=" * 86)
    return rc


if __name__ == "__main__":
    sys.exit(main())
PYEOF
exit $?
