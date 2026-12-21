"""BitgetDynamicSell 本机启动器（Windows .bat 调用）：启动前选择币种，只启动所选币种。

由 user_data/bitget_dynamic_sell/ 下的 .bat 调用：
  python scripts/bitget_dynamic_sell/launcher.py menu              # 选操作 -> 选币种
  python scripts/bitget_dynamic_sell/launcher.py live   [币种...]   # 实盘
  python scripts/bitget_dynamic_sell/launcher.py dryrun [币种...]   # 模拟盘（独立 DB）
  python scripts/bitget_dynamic_sell/launcher.py update [币种...]   # 更新行情/辅助数据（可加 --full）

币种自动发现：user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_<coin>_live.json（按 btc/eth/sol 优先排序）。
选择方式：币种名（btc / eth / sol）、编号（1、2）、all（全部，菜单中为“全部”一项）；
多个用空格或逗号分隔。不带参数进入交互菜单；直接回车或选 0 退出，不启动任何进程。
未选择的币种不会启动；端口已被占用的币种会跳过，避免同一币种重复启动。
"""
from __future__ import annotations

import argparse
import errno
import json
import os
import re
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
USER_DATA = ROOT / "user_data"
WORKER_BAT = USER_DATA / "bitget_dynamic_sell" / "_run_coin.bat"
PREFERRED_COINS = ("btc", "eth", "sol")
MODE_LABELS = {
    "live": "实盘",
    "dryrun": "模拟盘 dry-run",
    "update": "更新数据",
}
CFG_PREFIX = "config_bitget_dynamic_1d_"
CFG_SUFFIX = "_live.json"


@dataclass(frozen=True)
class Coin:
    coin: str
    config: Path
    port: int | None
    listen_ip: str
    api_enabled: bool
    model_ok: bool
    scheme: str = ""
    fold: str = ""

    @property
    def label(self) -> str:
        return self.coin.upper()

    @property
    def has_api(self) -> bool:
        return bool(self.api_enabled and self.port)


def discover_coins(user_data: Path | None = None) -> list[Coin]:
    """扫描 bitget_dynamic_sell/ 下的 *live.json 配置，返回本地可选择的币种（不修改任何文件）。"""
    ud = Path(user_data) if user_data is not None else USER_DATA
    base_root = ud.parent
    found: dict[str, Coin] = {}
    cfg_dir = ud / "bitget_dynamic_sell"
    for path in sorted(cfg_dir.glob(f"{CFG_PREFIX}*{CFG_SUFFIX}")):
        try:
            cfg = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(cfg, dict):
            continue
        name = path.name[len(CFG_PREFIX):-len(CFG_SUFFIX)]
        coin = str(cfg.get("ds_coin") or name).strip().lower()
        if not coin:
            continue
        api = cfg.get("api_server") if isinstance(cfg.get("api_server"), dict) else {}
        try:
            port = int(api.get("listen_port")) if api.get("listen_port") else None
        except (TypeError, ValueError):
            port = None
        default_model = (
            "user_data/models/btc_dynamic_sell_btc"
            if coin == "btc"
            else f"user_data/models/other_dynamic_sell_{coin}"
        )
        model_root = Path(str(cfg.get("ds_model_root") or default_model))
        if not model_root.is_absolute():
            model_root = base_root / model_root
        model_ok = False
        scheme = fold = ""
        reg_path = model_root / "registry.json"
        if reg_path.exists():
            try:
                reg = json.loads(reg_path.read_text(encoding="utf-8"))
                live = reg.get("live") if isinstance(reg, dict) else None
                if isinstance(live, dict) and live.get("scheme") and live.get("fold"):
                    scheme = str(live["scheme"])
                    fold = str(live["fold"])
                    model_ok = True
            except (OSError, ValueError):
                model_ok = False
        found[coin] = Coin(
            coin=coin,
            config=path,
            port=port,
            listen_ip=str(api.get("listen_ip_address") or "0.0.0.0"),
            api_enabled=bool(api.get("enabled", False)),
            model_ok=model_ok,
            scheme=scheme,
            fold=fold,
        )
    order = {c: i for i, c in enumerate(PREFERRED_COINS)}
    return sorted(found.values(), key=lambda c: (order.get(c.coin, len(order)), c.coin))


_CANCEL_TOKENS = {"", "0", "q", "quit", "exit", "取消", "退出"}


def parse_selection(text: str, coins: list[Coin]) -> list[Coin]:
    """解析用户选择；返回按展示顺序排序的币种列表。空/0 返回 []，非法输入抛 ValueError。"""
    raw = (text or "").strip()
    if raw.lower() in _CANCEL_TOKENS or raw in _CANCEL_TOKENS:
        return []
    tokens = [t for t in re.split(r"[\s,，、;；]+", raw) if t]
    if not tokens:
        return []
    by_name = {c.coin: c for c in coins}
    picked: set[str] = set()
    for tok in tokens:
        t = tok.strip().lower()
        if t in ("all", "a", "*", "全部"):
            picked.update(by_name)
        elif t.isdigit():
            idx = int(t)
            if idx == 0:
                raise ValueError("0 只能单独用于退出，不能与其他选项混用")
            if idx < 1 or idx > len(coins):
                raise ValueError(f"编号 {tok} 超出范围（1-{len(coins)}）")
            picked.add(coins[idx - 1].coin)
        elif t in by_name:
            picked.add(t)
        else:
            raise ValueError(f"未知的币种或编号: {tok}")
    return [c for c in coins if c.coin in picked]


def format_coin_lines(coins: list[Coin]) -> list[str]:
    lines: list[str] = []
    for i, c in enumerate(coins, 1):
        port_txt = f"端口 {c.port}" if c.has_api else "API 未启用"
        model_txt = f"模型 {c.scheme}/{c.fold}" if c.model_ok else "模型缺失（无法实盘/模拟盘）"
        lines.append(f"  {i}) {c.label:<4} {port_txt:<10} {model_txt}")
    if len(coins) > 1:
        lines.append(f"  {len(coins) + 1}) 全部（{', '.join(c.label for c in coins)}）")
    lines.append("  0) 退出（不启动任何币种）")
    return lines


def choose_mode() -> str:
    """主菜单：选择操作类型；返回 live/dryrun/update，空串表示退出。"""
    print("=" * 48)
    print("BitgetDynamicSell 启动菜单（按需选择币种，只启动所选币种）")
    print("=" * 48)
    print("  1) 实盘 live（dry_run=false，真实下单）")
    print("  2) 模拟盘 dry-run（独立 _dryrun.sqlite，不会下真实订单）")
    print("  3) 更新行情/辅助数据（Bitget 永续 1d+1h、资金费、恐慌贪婪）")
    print("  0) 退出")
    mapping = {"1": "live", "2": "dryrun", "3": "update"}
    while True:
        try:
            text = input("请选择操作: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return ""
        if text.lower() in ("", "0", "q", "quit", "exit"):
            return ""
        if text in mapping:
            return mapping[text]
        print(f"[错误] 输入无效: {text}（请输入 1/2/3/0）")


def choose_coins(mode: str, coins: list[Coin], tokens: list[str]) -> tuple[list[Coin], int]:
    """展示币种列表并返回 (所选币种, 退出码)；退出码非 0 表示参数/输入错误。"""
    action = MODE_LABELS.get(mode, mode)
    print("=" * 48)
    print(f"BitgetDynamicSell - {action}（只运行所选币种，其他币种不启动）")
    print("=" * 48)
    print("本地已发现配置（user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_<coin>_live.json）:")
    for line in format_coin_lines(coins):
        print(line)
    print()
    if tokens:
        try:
            selected = parse_selection(" ".join(tokens), coins)
        except ValueError as exc:
            print(f"[错误] {exc}")
            return [], 2
        if selected:
            print(f"已选择币种: {', '.join(c.label for c in selected)}")
        return selected, 0
    while True:
        try:
            text = input("输入编号或币种（可多选，如 1 3 或 eth,sol；回车退出）: ")
        except (EOFError, KeyboardInterrupt):
            print()
            return [], 0
        try:
            selected = parse_selection(text, coins)
        except ValueError as exc:
            print(f"[错误] {exc}，请重新输入")
            continue
        if selected:
            print(f"已选择币种: {', '.join(c.label for c in selected)}")
        return selected, 0


def is_port_in_use(listen_ip: str, port: int, timeout: float = 0.4) -> bool:
    """探测 API 端口是否已被占用：先 TCP 连接，再 bind 兜底（避免监听队列半开导致漏判）。"""
    if not port:
        return False
    hosts = ["127.0.0.1"]
    if listen_ip and listen_ip not in ("0.0.0.0", "::", "127.0.0.1", "localhost"):
        hosts.insert(0, listen_ip)
    for host in dict.fromkeys(hosts):
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            continue
    probe_hosts = ["0.0.0.0", "127.0.0.1"]
    if listen_ip and listen_ip not in ("0.0.0.0", "::", "127.0.0.1", "localhost"):
        probe_hosts.insert(0, listen_ip)
    for host in probe_hosts:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((host, port))
        except OSError as exc:
            if exc.errno in (errno.EADDRINUSE, errno.EACCES) or getattr(exc, "winerror", None) in (10048, 10013):
                return True
        finally:
            sock.close()
    return False


def _call_worker(mode: str, coin: Coin) -> int:
    return subprocess.call(
        ["cmd.exe", "/c", "call", str(WORKER_BAT), mode, coin.coin],
        cwd=str(ROOT),
    )


def _spawn_worker_window(mode: str, coin: Coin) -> None:
    creationflags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    if not creationflags or os.name != "nt":
        raise RuntimeError("多币种独立窗口启动仅支持 Windows；Linux 请使用 services.sh / start_live.sh")
    if not WORKER_BAT.exists():
        raise FileNotFoundError(f"未找到运行脚本: {WORKER_BAT}")
    subprocess.Popen(
        ["cmd.exe", "/c", "call", str(WORKER_BAT), mode, coin.coin],
        cwd=str(ROOT),
        creationflags=creationflags,
    )


def _run_update(selected: list[Coin], full: bool = False) -> int:
    script = ROOT / "scripts" / "bitget_dynamic_sell" / "update_live_data.py"
    failed: list[str] = []
    for i, c in enumerate(selected):
        if i:
            print()
        print(f"=== [{c.label}] 更新资金费/恐慌贪婪/Bitget 永续行情（1d + 1h）===")
        cmd = [sys.executable, str(script), "--config", str(c.config)]
        if full:
            cmd.append("--full")
        rc = subprocess.call(cmd, cwd=str(ROOT))
        if rc != 0:
            print(f"[警告] {c.label} 数据更新失败（退出码 {rc}），请检查代理/网络")
            failed.append(c.label)
    if failed:
        print(f"更新结束，失败币种: {', '.join(failed)}")
        return 1
    print(f"更新完成: {', '.join(c.label for c in selected)}")
    return 0


def execute(mode: str, selected: list[Coin], full: bool = False) -> int:
    if mode == "update":
        return _run_update(selected, full=full)

    missing = [c for c in selected if not c.model_ok]
    if missing:
        print("[错误] 以下币种缺少模型 registry.json，无法启动: "
              + ", ".join(c.label for c in missing))
        print("       请确认 ds_model_root 下存在 registry.json（模型沿用 qlib 导出目录）")
        return 2

    runnable: list[Coin] = []
    for c in selected:
        if c.has_api and is_port_in_use(c.listen_ip, c.port):
            print(f"[跳过] {c.label}：API 端口 {c.port} 已被占用（可能该币种已有实例在运行）")
            continue
        runnable.append(c)
    if not runnable:
        print("所选币种均无法启动（端口已被占用）。如只想启动其他币种，请重新运行并选择。")
        return 1

    if len(runnable) == 1:
        c = runnable[0]
        print(f"[启动] {c.label} {MODE_LABELS[mode]}（当前窗口；停止：Ctrl+C）")
        try:
            return _call_worker(mode, c)
        except KeyboardInterrupt:
            print("\n已停止。")
            return 130

    try:
        for c in runnable:
            port_txt = f"API 端口 {c.port}" if c.has_api else "API 未启用"
            print(f"[启动] {c.label} {MODE_LABELS[mode]} -> 独立窗口（{port_txt}）")
            _spawn_worker_window(mode, c)
    except (OSError, RuntimeError) as exc:
        print(f"[错误] 启动失败: {exc}")
        return 2
    print("已在独立窗口启动所选币种；未选择的币种不会启动。关闭对应窗口或在该窗口按 Ctrl+C 可停止。")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="BitgetDynamicSell 本机启动器（按需选择币种）")
    ap.add_argument("mode", choices=["menu", "live", "dryrun", "update"])
    ap.add_argument("tokens", nargs="*", help="币种名/编号/all；省略则交互选择")
    ap.add_argument("--full", action="store_true", help="仅 update：资金费与行情全量重拉")
    args = ap.parse_args(argv)
    if args.full and args.mode != "update":
        print("[错误] --full 只能与 update 模式一起使用")
        return 2

    coins = discover_coins()
    if not coins:
        print("[错误] 未找到配置文件: user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_*_live.json")
        print("       配置文件含密钥不入库；请先从备份复制对应币种的 live 配置后再启动。")
        return 2

    try:
        mode = args.mode
        if mode == "menu":
            mode = choose_mode()
            if not mode:
                print("未选择操作，已退出。")
                return 0
        selected, rc = choose_coins(mode, coins, args.tokens)
        if rc:
            return rc
        if not selected:
            print("未选择任何币种，已退出。")
            return 0
        return execute(mode, selected, full=args.full)
    except KeyboardInterrupt:
        print("\n已取消。")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
