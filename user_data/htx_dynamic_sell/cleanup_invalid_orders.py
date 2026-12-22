#!/usr/bin/env python3
"""清理 HTX 实盘 SQLite 中“下单响应缺少有效 order_id”产生的幽灵记录。

背景
----
HTX 下单接口返回了 ccxt 未映射的业务错误码时，ccxt 4.5.98 的 handle_errors 不会抛异常，
create_order 会把空 data 解析成 id=None 的订单；旧版 freqtrade 会把 `str(None)` 写成
orders.order_id='None'，并生成 amount=0 的 open trade。之后 manage_open_orders 每 30 秒
用 order_id='None' 查询订单，HTX 返回 1067，日志被 traceback 刷屏，同时占住持仓槽位。

本脚本做什么
------------
1. 只读检查每个币种 SQLite：找出 is_open=1、amount=0，且该 trade 下所有订单 order_id
   都是空/None/null 的幽灵记录（其它持仓/订单一律不动）。
2. 通过 HTX 私有接口检查该交易对当前持仓、挂单（以及幽灵记录时间附近的历史订单）：
   - 若存在持仓或挂单，或接口查询失败：拒绝自动清理；
   - 确认无持仓、无挂单后：默认仅打印（dry-run），加 --apply 才停服务、备份数据库、
     删除幽灵记录，并调用 reset.sh 重启/校验服务。
3. 删除前自动备份为 <db>.bak-YYYYMMDD_HHMMSS，保留原库文件其余数据。

用法
----
  sudo bash user_data/htx_dynamic_sell/cleanup_invalid_orders.sh            # 检查全部币种（不改动）
  sudo bash user_data/htx_dynamic_sell/cleanup_invalid_orders.sh --apply    # 清理全部可清理币种并重启
  sudo bash user_data/htx_dynamic_sell/cleanup_invalid_orders.sh btc --apply
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
CFG_DIR = ROOT / "user_data" / "htx_dynamic_sell"
RESET_SH = CFG_DIR / "reset.sh"
BJ_TZ = timezone(timedelta(hours=8))
INVALID_ORDER_IDS = {"", "none", "null"}


def discover_coins() -> list[str]:
    coins = []
    for f in sorted(CFG_DIR.glob("config_htx_dynamic_1d_*_live.json")):
        name = f.name[len("config_htx_dynamic_1d_") : -len("_live.json")]
        if name:
            coins.append(name)
    return sorted(set(coins))


def load_config(coin: str) -> dict[str, Any]:
    path = CFG_DIR / f"config_htx_dynamic_1d_{coin}_live.json"
    if not path.is_file():
        raise FileNotFoundError(f"未找到 live 配置: {path}")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def resolve_db_path(cfg: dict[str, Any]) -> Path:
    url = str(cfg.get("db_url") or "")
    if not url.startswith("sqlite:///"):
        raise ValueError(f"不支持的 db_url（仅支持 sqlite:///文件）: {url!r}")
    db = Path(url[len("sqlite:///") :])
    return db if db.is_absolute() else (ROOT / db)


def is_invalid_order_id(value: Any) -> bool:
    return value is None or str(value).strip().lower() in INVALID_ORDER_IDS


def parse_open_date(value: Any) -> datetime | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                dt = None  # type: ignore[assignment]
        if dt is None:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def fmt_bj(dt: datetime | None) -> str:
    if dt is None:
        return "未知"
    return dt.astimezone(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S 北京")


def inspect_db(db_path: Path) -> dict[str, Any]:
    """只读读取数据库，返回幽灵候选和其它 open trade 摘要。"""
    if not db_path.is_file():
        return {"ok": False, "error": f"数据库不存在: {db_path}"}
    try:
        con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=5)
        con.row_factory = sqlite3.Row
        try:
            trades = con.execute(
                "SELECT id, pair, is_open, amount, amount_requested, open_rate, open_date, "
                "is_short, leverage FROM trades ORDER BY id"
            ).fetchall()
            orders = con.execute(
                "SELECT id, ft_trade_id, order_id, ft_order_side, status, ft_amount, filled, "
                "ft_is_open, order_date FROM orders ORDER BY id"
            ).fetchall()
            order_count = con.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
            trade_count = con.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error as e:
        return {"ok": False, "error": f"读取数据库失败: {e}"}

    by_trade: dict[int, list[sqlite3.Row]] = {}
    for o in orders:
        by_trade.setdefault(int(o["ft_trade_id"]), []).append(o)

    ghosts: list[dict[str, Any]] = []
    others: list[dict[str, Any]] = []
    for t in trades:
        t_orders = by_trade.get(int(t["id"]), [])
        is_open = bool(t["is_open"])
        amount = float(t["amount"] or 0.0)
        all_invalid = bool(t_orders) and all(is_invalid_order_id(o["order_id"]) for o in t_orders)
        item = {
            "trade": t,
            "orders": t_orders,
            "open_dt": parse_open_date(t["open_date"]),
        }
        if is_open and abs(amount) < 1e-12 and all_invalid:
            ghosts.append(item)
        elif is_open:
            others.append(item)
    return {
        "ok": True,
        "trade_count": int(trade_count),
        "order_count": int(order_count),
        "ghosts": ghosts,
        "other_open": others,
    }


def _connect_htx(cfg: dict[str, Any]):
    """建立 HTX 私有接口连接：优先配置的代理（如有），失败时回退直连。"""
    ex_cfg = cfg.get("exchange") or {}
    key = str(ex_cfg.get("key") or "").strip()
    secret = str(ex_cfg.get("secret") or "").strip()
    if not key or not secret:
        raise ValueError("exchange.key / exchange.secret 为空")
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from user_data.htx_dynamic_sell.live_data import _htx_exchange, resolve_proxy

    candidates: list[str | None] = []
    proxy = resolve_proxy(cfg)
    if proxy:
        candidates.append(proxy)
    candidates.append(None)
    errors: list[str] = []
    tried: set[str | None] = set()
    for candidate in candidates:
        if candidate in tried:
            continue
        tried.add(candidate)
        tag = f"proxy={candidate}" if candidate else "direct"
        try:
            ex = _htx_exchange(candidate)
            ex.apiKey = key
            ex.secret = secret
            ex.load_markets()
            ex.fetch_balance()
            return ex
        except Exception as e:  # noqa: BLE001
            errors.append(f"{tag}: {type(e).__name__}: {e}")
    raise RuntimeError("HTX 连接失败 -> " + " | ".join(errors))


def check_exchange(
    coin: str, cfg: dict[str, Any], ghost_items: list[dict[str, Any]]
) -> dict[str, Any]:
    """查询 HTX 持仓/挂单/近期历史订单，判断是否允许清理。"""
    result: dict[str, Any] = {
        "ok": False,
        "blocked": True,
        "error": None,
        "pairs": {},
        "recent_error": None,
    }
    pairs = sorted({str(it["trade"]["pair"]) for it in ghost_items})
    try:
        ex = _connect_htx(cfg)
    except Exception as e:  # noqa: BLE001
        result["error"] = f"初始化 HTX 接口失败: {type(e).__name__}: {e}"
        return result

    blocked_reasons: list[str] = []
    for pair in pairs:
        info: dict[str, Any] = {
            "positions": [],
            "open_orders": [],
            "recent_orders": [],
        }
        try:
            positions = ex.fetch_positions([pair])
            nonzero = []
            for p in positions or []:
                if p.get("symbol") != pair:
                    continue
                contracts = abs(float(p.get("contracts") or 0.0))
                raw_vol = 0.0
                raw_info = p.get("info")
                if isinstance(raw_info, dict):
                    try:
                        raw_vol = abs(float(raw_info.get("volume") or 0.0))
                    except (TypeError, ValueError):
                        raw_vol = 0.0
                if contracts > 0 or raw_vol > 0:
                    nonzero.append(
                        {
                            "side": p.get("side"),
                            "contracts": p.get("contracts"),
                            "entryPrice": p.get("entryPrice"),
                            "unrealizedPnl": p.get("unrealizedPnl"),
                            "leverage": p.get("leverage"),
                        }
                    )
            info["positions"] = nonzero
            if nonzero:
                blocked_reasons.append(f"{pair} 存在持仓 {len(nonzero)} 条")

            open_orders = ex.fetch_open_orders(pair)
            oo = []
            for o in open_orders or []:
                if o.get("symbol") != pair:
                    continue
                oo.append(
                    {
                        "id": o.get("id"),
                        "side": o.get("side"),
                        "type": o.get("type"),
                        "amount": o.get("amount"),
                        "price": o.get("price"),
                        "status": o.get("status"),
                        "datetime": o.get("datetime"),
                    }
                )
            info["open_orders"] = oo
            if oo:
                blocked_reasons.append(f"{pair} 存在未成交挂单 {len(oo)} 条")
        except Exception as e:  # noqa: BLE001
            result["error"] = f"{pair} 查询 HTX 持仓/挂单失败: {type(e).__name__}: {e}"
            return result
        result["pairs"][pair] = info

    # 历史订单仅作提示：不因查询失败而阻断清理
    try:
        for pair in pairs:
            times = [it["open_dt"] for it in ghost_items if it["trade"]["pair"] == pair and it["open_dt"]]
            if not times:
                continue
            start_ms = int((min(times) - timedelta(minutes=15)).timestamp() * 1000)
            end_dt = max(times) + timedelta(minutes=15)
            hist = ex.fetch_orders(pair, since=start_ms, limit=50)
            recent = []
            for o in hist or []:
                if o.get("symbol") != pair:
                    continue
                ts = o.get("timestamp")
                if ts is None:
                    continue
                if start_ms <= int(ts) <= int(end_dt.timestamp() * 1000):
                    recent.append(
                        {
                            "id": o.get("id"),
                            "side": o.get("side"),
                            "type": o.get("type"),
                            "amount": o.get("amount"),
                            "filled": o.get("filled"),
                            "average": o.get("average"),
                            "status": o.get("status"),
                            "datetime": o.get("datetime"),
                        }
                    )
            result["pairs"][pair]["recent_orders"] = recent
    except Exception as e:  # noqa: BLE001
        result["recent_error"] = f"查询历史订单失败（不影响持仓/挂单判定）: {type(e).__name__}: {e}"

    result["ok"] = True
    result["blocked"] = bool(blocked_reasons)
    result["blocked_reasons"] = blocked_reasons
    return result


def stop_service(coin: str) -> bool:
    """停止服务，返回原本是否处于 active 状态。"""
    unit = f"freqtrade-htx-dynamic@{coin}.service"
    was_active = subprocess.run(
        ["systemctl", "is-active", "--quiet", unit], check=False
    ).returncode == 0
    if not was_active:
        return False
    subprocess.run(["systemctl", "stop", unit], check=True)
    deadline = time.time() + 20
    while time.time() < deadline:
        if subprocess.run(["systemctl", "is-active", "--quiet", unit], check=False).returncode != 0:
            return True
        time.sleep(0.5)
    raise RuntimeError(f"停止 {unit} 超时（20s）")


def backup_db(db_path: Path) -> Path:
    ts = datetime.now(BJ_TZ).strftime("%Y%m%d_%H%M%S")
    bak = db_path.with_name(f"{db_path.name}.bak-{ts}")
    src = sqlite3.connect(db_path, timeout=30)
    dst = sqlite3.connect(bak)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    os.chmod(bak, 0o600)
    return bak


def delete_ghost_trades(db_path: Path, trade_ids: list[int]) -> None:
    con = sqlite3.connect(db_path, timeout=30)
    try:
        con.execute("BEGIN IMMEDIATE")
        marks = ",".join("?" for _ in trade_ids)
        con.execute(
            f"DELETE FROM trade_custom_data WHERE ft_trade_id IN ({marks})", trade_ids
        )
        con.execute(f"DELETE FROM orders WHERE ft_trade_id IN ({marks})", trade_ids)
        con.execute(f"DELETE FROM trades WHERE id IN ({marks})", trade_ids)
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def print_db_report(coin: str, cfg: dict[str, Any], db_path: Path, db: dict[str, Any]) -> None:
    print(f"\n===== {coin.upper()} =====")
    print(f"  数据库: {db_path}")
    if not db.get("ok"):
        print(f"  [错误] {db.get('error')}")
        return
    print(f"  记录数: trades={db['trade_count']} orders={db['order_count']}")
    if db["other_open"]:
        print(f"  其它未平仓记录: {len(db['other_open'])} 条（非幽灵记录，不动）")
        for it in db["other_open"]:
            t = it["trade"]
            print(
                f"    Trade(id={t['id']}, pair={t['pair']}, amount={float(t['amount'] or 0):.8f}, "
                f"open_rate={t['open_rate']}, open_date={t['open_date']})"
            )
    if not db["ghosts"]:
        print("  幽灵记录: 无（无需清理）")
        return
    print(f"  幽灵记录: {len(db['ghosts'])} 条")
    for it in db["ghosts"]:
        t = it["trade"]
        pair = t["pair"]
        side = "空头" if bool(t["is_short"]) else "多头"
        print(
            f"    Trade(id={t['id']}, pair={pair}, {side}, amount={float(t['amount'] or 0):.8f}, "
            f"requested={float(t['amount_requested'] or 0):.8f}, leverage={t['leverage']}, "
            f"open_rate={t['open_rate']}, open_date={t['open_date']} / {fmt_bj(it['open_dt'])})"
        )
        for o in it["orders"]:
            print(
                f"      Order(id={o['id']}, order_id={o['order_id']!r}, "
                f"ft_order_side={o['ft_order_side']}, status={o['status']!r}, "
                f"ft_amount={o['ft_amount']}, filled={o['filled']}, ft_is_open={o['ft_is_open']})"
            )


def print_exchange_report(ex: dict[str, Any]) -> None:
    if ex.get("error"):
        print(f"  HTX 检查: [失败] {ex['error']}")
        return
    for pair, info in ex.get("pairs", {}).items():
        pos_txt = "无" if not info["positions"] else json.dumps(info["positions"], ensure_ascii=False)
        oo_txt = "无" if not info["open_orders"] else json.dumps(info["open_orders"], ensure_ascii=False)
        print(f"  HTX 检查({pair}): 持仓={pos_txt}；挂单={oo_txt}")
        recent = info.get("recent_orders") or []
        if recent:
            print(f"    幽灵记录时间附近历史订单: {len(recent)} 条 -> {json.dumps(recent, ensure_ascii=False)}")
        else:
            print("    幽灵记录时间附近历史订单: 无")
    if ex.get("recent_error"):
        print(f"    [提示] {ex['recent_error']}")
    if ex.get("blocked"):
        print(f"  HTX 判定: [阻塞] {'；'.join(ex.get('blocked_reasons') or [])}")
    else:
        print("  HTX 判定: 无持仓、无挂单，可安全清理数据库幽灵记录")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="检查/清理 HTX 实盘 SQLite 中 order_id 无效且 amount=0 的幽灵记录",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  sudo bash user_data/htx_dynamic_sell/cleanup_invalid_orders.sh\n"
            "  sudo bash user_data/htx_dynamic_sell/cleanup_invalid_orders.sh --apply\n"
            "  sudo bash user_data/htx_dynamic_sell/cleanup_invalid_orders.sh btc eth --apply\n"
        ),
    )
    parser.add_argument("coins", nargs="*", help="要检查的币种（默认全部已发现币种）")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="真正执行清理（停服务 -> 备份 -> 删除幽灵记录 -> reset.sh 重启校验）；不加仅检查",
    )
    args = parser.parse_args()

    all_coins = discover_coins()
    if not all_coins:
        print(f"[错误] 未发现 live 配置: {CFG_DIR}/config_htx_dynamic_1d_*_live.json", file=sys.stderr)
        return 2
    if args.coins:
        coins: list[str] = []
        for c in args.coins:
            if c == "all":
                coins.extend(all_coins)
            else:
                coins.append(c.lower())
        coins = sorted(dict.fromkeys(coins))
    else:
        coins = all_coins
    unknown = [c for c in coins if c not in all_coins]
    if unknown:
        print(f"[错误] 未知币种: {', '.join(unknown)}（可用: {', '.join(all_coins)}）", file=sys.stderr)
        return 2

    if args.apply:
        if os.name != "posix":
            print("[错误] --apply 仅支持 Linux systemd 环境", file=sys.stderr)
            return 2
        if os.geteuid() != 0:
            print("[错误] --apply 需要 root 权限，请使用: sudo bash ... --apply", file=sys.stderr)
            return 2

    plans: list[dict[str, Any]] = []
    failed = False
    for coin in coins:
        try:
            cfg = load_config(coin)
            db_path = resolve_db_path(cfg)
            db = inspect_db(db_path)
        except Exception as e:  # noqa: BLE001
            print(f"\n===== {coin.upper()} =====")
            print(f"  [错误] {type(e).__name__}: {e}")
            failed = True
            continue

        print_db_report(coin, cfg, db_path, db)
        if not db.get("ok"):
            failed = True
            continue
        if not db.get("ghosts"):
            continue

        ex = check_exchange(coin, cfg, db["ghosts"])
        print_exchange_report(ex)
        plans.append(
            {
                "coin": coin,
                "cfg": cfg,
                "db_path": db_path,
                "ghosts": db["ghosts"],
                "ex": ex,
            }
        )

    if not args.apply:
        print("\n[检查模式] 未修改任何文件。确认无误后加 --apply 执行清理并重启服务。")
        if failed:
            return 1
        return 0

    actionable = [p for p in plans if p["ex"].get("ok") and not p["ex"].get("blocked")]
    actionable_coins = {p["coin"] for p in actionable}
    skipped = [p for p in plans if p["coin"] not in actionable_coins]
    if skipped:
        print("\n[跳过] 以下币种因 HTX 检查阻塞/失败或无法确认安全，未做清理：")
        for p in skipped:
            reason = p["ex"].get("error") or "；".join(p["ex"].get("blocked_reasons") or []) or "未知原因"
            print(f"  - {p['coin']}: {reason}")
    if not actionable:
        print("\n没有可自动清理的币种。若 HTX 存在持仓/挂单，请先人工处理（市价平仓/撤单）后再重试。")
        return 1

    stopped: list[str] = []
    cleaned: list[str] = []
    clean_failed: list[str] = []
    try:
        for p in actionable:
            coin = p["coin"]
            db_path = p["db_path"]
            ids = [int(it["trade"]["id"]) for it in p["ghosts"]]
            print(f"\n===== 清理 {coin.upper()} =====")
            try:
                was_active = stop_service(coin)
                if was_active:
                    stopped.append(coin)
                    print("  已停止服务")
                else:
                    print("  服务原本未运行")
                bak = backup_db(db_path)
                print(f"  已备份数据库: {bak}")
                delete_ghost_trades(db_path, ids)
                verify = inspect_db(db_path)
                if not verify.get("ok"):
                    raise RuntimeError(f"清理后校验失败: {verify.get('error')}")
                remain = len(verify.get("ghosts") or [])
                if remain != 0:
                    raise RuntimeError(f"清理后仍剩 {remain} 条幽灵记录")
                print(
                    f"  已删除幽灵记录 trade_ids={ids}；剩余 trades={verify['trade_count']} "
                    f"orders={verify['order_count']}，幽灵记录=0"
                )
                cleaned.append(coin)
            except Exception as e:  # noqa: BLE001
                clean_failed.append(coin)
                print(f"  [失败] {type(e).__name__}: {e}")
    finally:
        to_restart = sorted(dict.fromkeys(stopped))
        if to_restart:
            print(f"\n===== 调用 reset.sh 重启: {' '.join(to_restart)} =====")
            if not RESET_SH.is_file():
                print(f"[错误] 未找到 {RESET_SH}，请手动重启: systemctl restart freqtrade-htx-dynamic@<coin>.service")
                failed = True
            else:
                r = subprocess.run(
                    ["bash", str(RESET_SH), *to_restart],
                    cwd=str(ROOT),
                    check=False,
                )
                if r.returncode != 0:
                    print(f"[警告] reset.sh 返回非 0（{r.returncode}），请查看上方输出")
                    failed = True

    print("\n===== 汇总 =====")
    for p in actionable:
        coin = p["coin"]
        if coin in cleaned:
            print(f"  {coin}: 已清理并尝试重启（数据库已备份）")
        elif coin in clean_failed:
            print(f"  {coin}: 清理失败（详见上方错误）")
    for p in skipped:
        print(f"  {p['coin']}: 跳过（HTX 检查阻塞/失败）")
    print("验证命令: sudo journalctl -u freqtrade-htx-dynamic@<coin>.service -n 60 --no-pager")
    if clean_failed or failed or skipped:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
