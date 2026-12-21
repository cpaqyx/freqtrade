"""BitgetDynamicSell 通用告警与通知模块（按配置 coin/bot_name 区分实例）。

- 通知通道：飞书机器人 Webhook + 阿里云邮箱 SMTP(SSL 465)
- 后台发送队列：按 key 去重（默认 4 小时重复提醒一次）；恢复后发送恢复通知；
  发送失败的通道按退避间隔重试（最多 20 次）
- 连通性监控 AlertWatcher（daemon 线程）：
  * 每 probe_interval_sec（默认 300s）公有接口 ping（https://api.bitget.com/api/v2/public/time，走代理）
  * 每 private_probe_interval_sec（默认 900s）私有接口 fetch_balance（ccxt.bitget，USDT 本位永续）
  * 连续 network_stall_hours（默认 4h）没有任何成功通信 → 告警；恢复 → 恢复通知
  * 鉴权 / IP 白名单 / 签名错误 → 立即告警；其他余额/交易错误 → 5 分钟内持续或连续 3 次告警
  * 通过 logging.Handler 捕获 freqtrade 的下单/平仓/余额错误日志
- 邮件密码解析顺序：环境变量 DS_ALERT_EMAIL_PASSWORD > 配置 password
  （支持 "ENV:VAR_NAME"）> 本地文件 user_data/bitget_dynamic_sell/.email_password

配置见 user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_<coin>_live.json 的 ds_alert 段。
"""
from __future__ import annotations

import logging
import os
import queue
import re
import smtplib
import ssl
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Callable

import requests

from user_data.bitget_dynamic_sell.live_data import bj_now_str, resolve_proxy

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]

_AUTH_RE = re.compile(
    r"(-2015|-2014|-2019|-1022|-1021)\b"
    r"|Invalid API-key|Invalid signature|Signature for this request is not valid"
    r"|Timestamp for this request"
    r"|API-key.*(invalid|expired|not )"
    r"|IP.*(whitelist|not allowed|not in|restricted)"
    r"|not allowed to access|permissions? for action"
    r"|invalid signature|signature (is )?invalid|api.?key.*(invalid|expired|not exist|no permission)"
    r"|code[\"']?\s*[:=]\s*(401|403)\b",
    re.IGNORECASE,
)
_ORDER_ERROR_RE = re.compile(
    r"Unable to create trade|Unable to exit trade|Unable to place order"
    r"|Unable to place a stoploss order|Could not update trade amount"
    r"|Insufficient Funds|InsufficientFunds|insufficient balance"
    r"|Order would immediately trigger|Not enough .* in wallet"
    r"|Available balance .* is lower than stake amount"
    r"|Unable to fetch order|Error updating Order|Error finding onexchange order"
    r"|Could not fetch cancelled order|Order .* not cancelled",
    re.IGNORECASE,
)


def _normalize_proxy(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if s.lower() in ("", "none", "off", "direct", "false", "0"):
        return None
    return s


def _truncate(text: str, limit: int = 600) -> str:
    text = str(text).replace("\r", " ").strip()
    return text if len(text) <= limit else text[:limit] + " ...(截断)"


def _resolve_email_password(ecfg: dict, root: Path) -> str | None:
    env_val = os.environ.get("DS_ALERT_EMAIL_PASSWORD")
    if env_val and env_val.strip():
        return env_val.strip()
    val = str(ecfg.get("password") or "").strip()
    if val.upper().startswith("ENV:"):
        val = os.environ.get(val[4:].strip(), "").strip()
    if val:
        return val
    p = root / "user_data" / "bitget_dynamic_sell" / ".email_password"
    try:
        if p.exists():
            t = p.read_text(encoding="utf-8").strip()
            if t:
                return t
    except OSError:
        pass
    return None


class AlertManager:
    """飞书 + 邮件告警发送与去重。线程安全。"""

    def __init__(self, config: dict, root: Path | None = None):
        self.root = Path(root) if root else ROOT
        cfg = dict(config.get("ds_alert") or {})
        self.enabled = bool(cfg.get("enabled", True))
        self.bot_name = str(config.get("bot_name") or "bitget_dynamic_sell")
        acfg = dict(config.get("ds_alert") or {})
        self.repeat_sec = float(cfg.get("repeat_interval_hours", 4)) * 3600.0

        self.feishu_webhook = str(cfg.get("feishu_webhook") or "").strip()
        self.feishu_proxy = _normalize_proxy(
            cfg.get("feishu_proxy", cfg.get("http_proxy"))
        )
        self.default_proxy = _normalize_proxy(resolve_proxy(config))

        ecfg = dict(cfg.get("email") or {})
        self.email_enabled = bool(ecfg.get("enabled", True)) and bool(
            ecfg.get("smtp_host") and ecfg.get("username") and ecfg.get("sender")
        )
        self.smtp_host = str(ecfg.get("smtp_host") or "")
        self.smtp_port = int(ecfg.get("smtp_port", 465) or 465)
        self.smtp_use_ssl = bool(ecfg.get("use_ssl", True))
        self.smtp_user = str(ecfg.get("username") or "")
        self.smtp_password = _resolve_email_password(ecfg, self.root)
        self.smtp_sender = str(ecfg.get("sender") or "")
        self.email_recipients = [
            str(x).strip() for x in (ecfg.get("recipients") or []) if str(x).strip()
        ]
        if self.email_enabled and (not self.smtp_password or not self.email_recipients):
            logger.warning(
                "[ALERT] 邮件告警配置不完整（password 或 recipients 缺失），邮件通道暂不可用"
            )
            self.email_enabled = False
        self.feishu_configured = bool(self.feishu_webhook)
        if not self.feishu_configured:
            logger.warning("[ALERT] 未配置 feishu_webhook，飞书通道不可用")

        self._queue: "queue.Queue[dict]" = queue.Queue()
        self._pending: list[dict] = []
        self._lock = threading.Lock()
        self._last_sent: dict[str, float] = {}
        self._active: set[str] = set()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        if self.enabled:
            self._thread = threading.Thread(
                target=self._worker, name="bitget-alert-sender", daemon=True
            )
            self._thread.start()
        logger.info(
            "[ALERT] 通道初始化: 启用=%s 飞书=%s 邮件=%s(收件人=%s) 重复提醒=%.1fh",
            self.enabled,
            self.feishu_configured,
            self.email_enabled,
            ",".join(self.email_recipients) or "-",
            self.repeat_sec / 3600.0,
        )

    # ------------------------------------------------------------ 对外接口
    def notify(
        self,
        key: str,
        title: str,
        body: str,
        repeat_sec: float | None = None,
        force: bool = False,
    ) -> bool:
        """触发告警；同一 key 在 repeat_sec 内不重复发送。返回是否已入队。"""
        if not self.enabled:
            return False
        now = time.time()
        rep = self.repeat_sec if repeat_sec is None else float(repeat_sec)
        with self._lock:
            last = self._last_sent.get(key, 0.0)
            if not force and now - last < rep:
                return False
            self._last_sent[key] = now
            self._active.add(key)
        self._enqueue(title, body)
        logger.warning("[ALERT] 触发告警 [%s] %s", key, title)
        return True

    def resolve(self, key: str, title: str, body: str) -> None:
        """恢复通知：仅当该 key 之前触发过告警(且未恢复)时发送。"""
        if not self.enabled:
            return
        with self._lock:
            was_active = key in self._active
            self._active.discard(key)
            self._last_sent.pop(key, None)
        if was_active:
            self._enqueue(title, body)
            logger.info("[ALERT] 告警恢复 [%s] %s", key, title)

    def stop(self) -> None:
        self._stop.set()

    # ------------------------------------------------------------ 内部发送
    def _enqueue(self, title: str, body: str) -> None:
        item = {
            "title": title,
            "body": body,
            "attempts": 0,
            "next_ts": 0.0,
            "feishu_done": not self.feishu_configured,
            "email_done": not self.email_enabled,
        }
        self._queue.put(item)

    def _compose(self, title: str, body: str) -> str:
        now_utc = datetime.now(timezone.utc)
        header = (
            f"{title}\n"
            f"时间: {bj_now_str(now_utc)} ({now_utc.strftime('%Y-%m-%d %H:%M:%S')} UTC)\n"
            f"bot: {self.bot_name}\n"
            f"详情:\n{body}"
        )
        return header

    def _worker(self) -> None:
        while not self._stop.is_set():
            now = time.time()
            with self._lock:
                due = [it for it in self._pending if it["next_ts"] <= now]
                self._pending = [it for it in self._pending if it["next_ts"] > now]
            for it in due:
                self._deliver(it)
            try:
                it = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            self._deliver(it)

    def _deliver(self, it: dict) -> None:
        title = it["title"]
        text = self._compose(title, it["body"])
        if not it["feishu_done"]:
            ok = self._try_feishu(text)
            it["feishu_done"] = ok
        if not it["email_done"]:
            ok = self._try_email(title, text)
            it["email_done"] = ok
        if it["feishu_done"] and it["email_done"]:
            logger.info(
                "[ALERT] 通知已发送: %s (飞书=%s, 邮件=%s)",
                title,
                self.feishu_configured,
                self.email_enabled,
            )
            return
        it["attempts"] += 1
        if it["attempts"] <= 20:
            delay = min(300.0, 30.0 * it["attempts"])
            it["next_ts"] = time.time() + delay
            with self._lock:
                self._pending.append(it)
            logger.warning(
                "[ALERT] 通知发送失败，%ds 后重试(第 %d 次): %s (飞书=%s, 邮件=%s)",
                int(delay),
                it["attempts"],
                title,
                it["feishu_done"],
                it["email_done"],
            )
        else:
            logger.error("[ALERT] 通知重试 20 次仍失败，放弃: %s", title)

    def _feishu_proxy_order(self) -> list[str | None]:
        cands: list[str | None] = []
        if self.feishu_proxy:
            cands.append(self.feishu_proxy)
        cands.append(None)
        if self.default_proxy and self.default_proxy not in cands:
            cands.append(self.default_proxy)
        # 去重保持顺序
        out: list[str | None] = []
        for c in cands:
            if c not in out:
                out.append(c)
        return out

    def _try_feishu(self, text: str) -> bool:
        if not self.feishu_configured:
            return True
        payload = {"msg_type": "text", "content": {"text": text}}
        last_err = ""
        for proxy in self._feishu_proxy_order():
            proxies = {"http": proxy, "https": proxy} if proxy else None
            try:
                r = requests.post(
                    self.feishu_webhook, json=payload, timeout=15, proxies=proxies
                )
                data: Any = None
                try:
                    data = r.json()
                except Exception:
                    data = None
                code_ok = True
                if isinstance(data, dict):
                    if "code" in data and int(data.get("code", 0)) != 0:
                        code_ok = False
                    if "StatusCode" in data and int(data.get("StatusCode", 0)) != 0:
                        code_ok = False
                if r.status_code == 200 and code_ok:
                    return True
                last_err = f"HTTP {r.status_code} body={_truncate(r.text, 200)}"
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {_truncate(str(exc), 200)}"
        logger.warning("[ALERT] 飞书发送失败: %s", last_err)
        return False

    def _try_email(self, title: str, text: str) -> bool:
        if not self.email_enabled:
            return True
        try:
            msg = EmailMessage()
            msg["Subject"] = f"[{self.bot_name}] {title}"
            msg["From"] = self.smtp_sender
            msg["To"] = ", ".join(self.email_recipients)
            msg.set_content(text)
            ctx = ssl.create_default_context()
            if self.smtp_use_ssl:
                with smtplib.SMTP_SSL(
                    self.smtp_host, self.smtp_port, timeout=20, context=ctx
                ) as server:
                    server.login(self.smtp_user, self.smtp_password or "")
                    server.send_message(
                        msg, from_addr=self.smtp_sender, to_addrs=self.email_recipients
                    )
            else:
                with smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=20) as server:
                    server.ehlo()
                    server.starttls(context=ctx)
                    server.login(self.smtp_user, self.smtp_password or "")
                    server.send_message(
                        msg, from_addr=self.smtp_sender, to_addrs=self.email_recipients
                    )
            return True
        except Exception as exc:
            logger.warning("[ALERT] 邮件发送失败: %s: %s", type(exc).__name__, _truncate(str(exc), 300))
            return False


class _FreqtradeLogHandler(logging.Handler):
    """捕获 freqtrade 日志中的交易/余额/鉴权错误，转交 AlertWatcher。"""

    def __init__(self, watcher: "AlertWatcher"):
        super().__init__(level=logging.WARNING)
        self._watcher = watcher

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            if msg:
                self._watcher.on_log_record(msg)
        except Exception:
            pass


def _load_exchange_credentials(config: dict, root: Path) -> tuple[str, str, str]:
    """从运行配置获取交易所 key/secret/password(passphrase)。

    freqtrade 启动时会把 ``config["exchange"]`` 中的凭据移除（即使实盘），
    策略/告警模块拿不到 key，因此回退到读取原始配置文件（config_files）。
    """
    ex = config.get("exchange") or {}
    key = str(ex.get("key") or "").strip()
    secret = str(ex.get("secret") or "").strip()
    password = str(ex.get("password") or "").strip()
    if key and secret:
        return key, secret, password

    import json

    files = config.get("config_files") or []
    if isinstance(files, str):
        files = [files]
    for f in files:
        p = Path(str(f))
        if not p.is_absolute():
            p = root / p
        try:
            if not p.exists():
                continue
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        fex = data.get("exchange") or {}
        k = str(fex.get("key") or "").strip()
        s = str(fex.get("secret") or "").strip()
        if k and s:
            return k, s, str(fex.get("password") or "").strip()
    return key, secret, password


class AlertWatcher:
    """网络连通性/接口错误监控 + 告警触发。"""

    def __init__(self, manager: AlertManager, config: dict):
        self.manager = manager
        self.config = config
        self.proxy = _normalize_proxy(resolve_proxy(config))
        self.api_key, self.api_secret, self.api_password = _load_exchange_credentials(
            config, manager.root
        )
        acfg = dict(config.get("ds_alert") or {})
        self.probe_interval = float(acfg.get("probe_interval_sec", 300))
        self.private_interval = float(acfg.get("private_probe_interval_sec", 900))
        self.stall_sec = float(acfg.get("network_stall_hours", 4)) * 3600.0
        self.err_count = int(acfg.get("order_error_threshold_count", 3))
        self.err_window = float(acfg.get("order_error_threshold_sec", 300))
        self.repeat_sec = manager.repeat_sec

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._ccxt = None
        self._log_handler: _FreqtradeLogHandler | None = None
        self.keylog = None  # 由策略注入：关键事件日志（异常一天一次）
        self._last_ok_ts = time.time()
        self._last_ok_src = "启动"
        self._last_error = ""
        self._last_fail_log_ts = 0.0
        self._next_public = 0.0
        self._next_private = 0.0
        self._err_lock = threading.Lock()
        self._err_events: deque[tuple[float, str]] = deque(maxlen=200)
        self._ok_logged = False
        self._private_ok_logged = False

    # ------------------------------------------------------------ 生命周期
    def install_log_capture(self) -> None:
        if self._log_handler is not None:
            return
        handler = _FreqtradeLogHandler(self)
        logging.getLogger("freqtrade").addHandler(handler)
        self._log_handler = handler

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._last_ok_ts = time.time()
        self._thread = threading.Thread(target=self._loop, name="bitget-alert-watcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._log_handler is not None:
            try:
                logging.getLogger("freqtrade").removeHandler(self._log_handler)
            except Exception:
                pass
            self._log_handler = None

    # ------------------------------------------------------------ 主循环
    def _loop(self) -> None:
        while not self._stop.is_set():
            now = time.time()
            if now >= self._next_public:
                self._next_public = now + self.probe_interval
                self._probe_public()
            if now >= self._next_private:
                self._next_private = now + self.private_interval
                self._probe_private()
            self._check_stall()
            self._check_order_errors()
            self._stop.wait(1.0)

    # ------------------------------------------------------------ 探测
    def _mark_ok(self, src: str) -> None:
        prev_silent = time.time() - self._last_ok_ts
        self._last_ok_ts = time.time()
        self._last_ok_src = src
        self._last_error = ""
        if not self._ok_logged:
            self._ok_logged = True
            logger.info(
                "[ALERT] 连通性监控正常: %s 成功（代理=%s，探测间隔 公有%.0fs/私有%.0fs，"
                "连续中断告警阈值 %.1fh）",
                src, self.proxy or "直连", self.probe_interval, self.private_interval,
                self.stall_sec / 3600.0,
            )
        self.manager.resolve(
            "network_stall",
            "Bitget 接口网络已恢复",
            f"已重新连通 Bitget 接口（{src}），之前中断约 {prev_silent / 60.0:.1f} 分钟。",
        )

    def _probe_public(self) -> None:
        url = "https://api.bitget.com/api/v2/public/time"
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        last_err = None
        try:
            r = requests.get(url, timeout=10, proxies=proxies)
            if r.status_code == 200:
                try:
                    code = str((r.json() or {}).get("code"))
                except Exception:
                    code = ""
                if code in ("", "00000"):
                    self._mark_ok("公有ping")
                    return
                last_err = f"公有ping 返回异常 code={code} ({url})"
            else:
                last_err = f"公有ping HTTP {r.status_code} ({url})"
        except Exception as exc:
            last_err = f"公有ping失败: {type(exc).__name__}: {_truncate(str(exc), 200)}"
        self._last_error = last_err or "公有ping失败"
        self._log_fail(f"网络探测失败: {self._last_error}")

    def _get_ccxt(self):
        if self._ccxt is not None:
            return self._ccxt
        import ccxt

        params: dict[str, Any] = {
            "apiKey": self.api_key,
            "secret": self.api_secret,
            "enableRateLimit": True,
            "timeout": 15000,
            "options": {"defaultType": "swap"},
        }
        if self.api_password:
            params["password"] = self.api_password
        if self.proxy:
            params["httpsProxy"] = self.proxy
            params["wsProxy"] = self.proxy
        self._ccxt = ccxt.bitget(params)
        return self._ccxt

    def _probe_private(self) -> None:
        if not (self.api_key and self.api_secret):
            logger.warning("[ALERT] 未获取到交易所 API key/secret，跳过私有接口探测")
            return
        try:
            _cc = self._get_ccxt()
            bal = _cc.fetch_balance()
            self._mark_ok("私有balance")
            if not self._private_ok_logged:
                self._private_ok_logged = True
                free = {}
                try:
                    for cur in ("USDT",):
                        if cur in bal:
                            free[cur] = float((bal.get(cur) or {}).get("free") or 0.0)
                except Exception:
                    free = {}
                logger.info(
                    "[ALERT] 私有接口探测正常: fetch_balance 成功，账户可用余额=%s",
                    free or "已返回",
                )
            self.manager.resolve(
                "auth_error",
                "Bitget API 鉴权已恢复",
                "私有接口 fetch_balance 已成功，API key / IP 白名单正常。",
            )
            self.manager.resolve(
                "balance_error",
                "账户余额接口已恢复",
                "私有接口 fetch_balance 已成功。",
            )
            return
        except Exception as exc:
            msg = f"{type(exc).__name__}: {_truncate(str(exc), 300)}"
            self._last_error = f"私有balance失败: {msg}"
        if self._is_auth_error(msg):
            self._log_fail(f"鉴权/IP 白名单异常: {msg}", error=True)
            self.manager.notify(
                "auth_error",
                "Bitget API 鉴权 / IP 白名单异常",
                "私有接口 fetch_balance 返回鉴权或 IP 权限错误（可能代理公网 IP 变动、"
                f"API key 被禁用/无权限）。\n错误: {msg}",
                repeat_sec=self.repeat_sec,
            )
        elif self._is_network_error(msg):
            self._log_fail(f"私有接口网络失败: {msg}")
        else:
            self._log_fail(f"私有接口余额错误: {msg}", error=True)
            self.manager.notify(
                "balance_error",
                "账户余额接口返回错误",
                f"私有接口 fetch_balance 返回非网络类错误。\n错误: {msg}",
                repeat_sec=self.repeat_sec,
            )

    @staticmethod
    def _is_auth_error(msg: str) -> bool:
        low = msg.lower()
        if any(
            k in low
            for k in (
                "authenticationerror",
                "permissiondenied",
                "invalid api-key",
                "invalid api key",
                "-2015",
                "-2014",
                "-2019",
                "-1022",
                "-1021",
                "signature",
            )
        ):
            return True
        return bool(_AUTH_RE.search(msg))

    @staticmethod
    def _is_network_error(msg: str) -> bool:
        low = msg.lower()
        return any(
            k in low
            for k in (
                "networkerror",
                "requesttimeout",
                "exchangenotavailable",
                "ddosprotection",
                "timeout",
                "timed out",
                "connection",
                "proxy",
                "ssl",
                "econn",
                "temporarily unavailable",
                "502",
                "503",
                "504",
                "remotedisconnected",
                "readerror",
            )
        )

    def _log_fail(self, text: str, error: bool = False) -> None:
        # 探测失败每 60s 最多打一条，避免刷屏
        now = time.time()
        if now - self._last_fail_log_ts >= 60 or error:
            self._last_fail_log_ts = now
            if error:
                logger.error("[ALERT] %s", text)
            else:
                logger.warning("[ALERT] %s", text)
            if self.keylog is not None:
                try:
                    cat = "network" if (self._is_network_error(text) or "网络" in text) else "exchange_api"
                    self.keylog.exception(cat, f"[ALERT] {text}")
                except Exception:
                    pass

    # ------------------------------------------------------------ 中断判定
    def _check_stall(self) -> None:
        silent = time.time() - self._last_ok_ts
        if silent >= self.stall_sec:
            body = (
                f"已连续 {silent / 3600.0:.2f} 小时没有任何成功的 Bitget 接口通信"
                f"（阈值 {self.stall_sec / 3600.0:g} 小时）。\n"
                f"最后一次成功: {bj_now_str(datetime.fromtimestamp(self._last_ok_ts, timezone.utc))}"
                f"（{self._last_ok_src}）\n"
                f"最后错误: {self._last_error or '无'}\n"
                "请检查本机网络、代理是否可用。"
            )
            self.manager.notify(
                "network_stall",
                "网络已连续中断无法连通 Bitget 接口",
                body,
                repeat_sec=self.repeat_sec,
            )
            if self.keylog is not None:
                try:
                    self.keylog.exception(
                        "network",
                        f"网络连续中断 {silent / 3600.0:.2f} 小时无法连通 Bitget 接口"
                        f"（最后成功: {self._last_ok_src}；最后错误: {self._last_error or '无'}）",
                    )
                except Exception:
                    pass

    # ------------------------------------------------------------ 交易错误
    def on_log_record(self, msg: str) -> None:
        now = time.time()
        if _AUTH_RE.search(msg):
            self._last_error = _truncate(msg, 300)
            if self.keylog is not None:
                try:
                    self.keylog.exception("exchange_api", f"鉴权/IP 白名单异常：{msg}")
                except Exception:
                    pass
            self.manager.notify(
                "auth_error",
                "Bitget API 鉴权 / IP 白名单异常",
                "freqtrade 日志中出现鉴权或 IP 权限错误（可能代理公网 IP 变动、API key 失效）。\n"
                f"日志: {_truncate(msg, 500)}",
                repeat_sec=self.repeat_sec,
            )
            return
        if _ORDER_ERROR_RE.search(msg):
            with self._err_lock:
                self._err_events.append((now, _truncate(msg, 400)))
            self._check_order_errors()

    def _check_order_errors(self) -> None:
        now = time.time()
        with self._err_lock:
            # 只保留最近 1 小时的记录
            self._err_events = deque(
                [(t, m) for t, m in self._err_events if now - t <= 3600],
                maxlen=200,
            )
            recent = [(t, m) for t, m in self._err_events if now - t <= self.err_window]
            if not recent:
                return
            cnt = len(recent)
            elapsed = now - recent[0][0]
            triggered = cnt >= self.err_count or elapsed >= self.err_window
            last_msg = recent[-1][1]
            first_elapsed = elapsed
            if triggered:
                self._err_events.clear()
        if triggered:
            self.manager.notify(
                "order_error",
                "交易/账户接口返回错误",
                f"最近 {first_elapsed:.0f}s 内捕获到 {cnt} 次交易/余额相关错误（阈值: "
                f"{self.err_count} 次或持续 {self.err_window:.0f}s）。\n最近一条日志: {last_msg}",
                repeat_sec=self.repeat_sec,
            )
            if self.keylog is not None:
                try:
                    self.keylog.exception(
                        "exchange_api",
                        f"交易/账户接口错误 {cnt} 次（{first_elapsed:.0f}s 内）：{last_msg}",
                    )
                except Exception:
                    pass

    def on_order_success(self) -> None:
        """成交成功后清除相关告警状态（恢复通知）。"""
        self.manager.resolve(
            "order_error",
            "交易接口已恢复正常",
            "已有订单成功成交，之前的交易/余额错误告警解除。",
        )
        self.manager.resolve(
            "auth_error",
            "Bitget API 鉴权已恢复",
            "已有订单成功成交，API key / IP 白名单正常。",
        )
