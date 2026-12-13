"""通知渠道：Telegram / 邮件 / Webhook / Bark。

文案由 shift 模块统一构造（HTML + 纯文本双版本），这里只负责把消息送出去。
所有渠道失败只记日志，绝不阻塞换班主流程。
"""

from __future__ import annotations

import json
import logging
import re
import smtplib
import ssl
from dataclasses import dataclass, field
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import requests

from . import settings

log = logging.getLogger("cdt-management.notify")

BARK_DEFAULT_URL = "https://api.day.app"


@dataclass
class Message:
    kind: str
    title: str
    html: str
    text: str
    fields: dict[str, Any] = field(default_factory=dict)


def _cfg(config: dict[str, str]) -> dict[str, str]:
    return config


def enabled_channels(config: dict[str, str]) -> list[str]:
    channels: list[str] = []
    if config.get("notify_tg_enabled") == "1" and config.get("notify_tg_token") and config.get(
        "notify_tg_chat_id"
    ):
        channels.append("telegram")
    if (
        config.get("notify_mail_enabled") == "1"
        and config.get("notify_mail_host")
        and config.get("notify_mail_to")
    ):
        channels.append("email")
    if config.get("notify_wh_enabled") == "1" and config.get("notify_wh_url"):
        channels.append("webhook")
    if config.get("notify_bark_enabled") == "1" and config.get("notify_bark_device_key"):
        channels.append("bark")
    return channels


# 对外展示 / 写日志前先把凭据抹掉：requests 的连接类异常会带完整 URL，
# Telegram token 就在 /bot<token>/sendMessage 这段 path 里，直接 str(exc)
# 等于把 token 弹到浏览器或写进日志。
_SECRET_KEYS = (
    "notify_tg_token",
    "notify_tg_proxy",
    "notify_mail_password",
    "notify_mail_username",
    "notify_wh_url",
    "notify_wh_headers",
    "notify_bark_device_key",
    "notify_bark_basic_username",
    "notify_bark_basic_password",
    "ddns_cf_token",
    "ddns_cf_key",
)
_BOT_PATH_RE = re.compile(r"(/bot)[^/\s]+", re.IGNORECASE)


def safe_error(exc: Exception | str, config: dict[str, str] | None = None) -> str:
    """抹掉异常原文里的敏感值，但保留可读的失败原因。

    不复用 aliyun.brief_error：那是给阿里云 SDK 异常分类用的，会把
    「HTTP 401 / 代理连不上」这类排查测试连接需要的信息压掉。
    """
    text = str(exc)
    cfg = config or {}
    for key in _SECRET_KEYS:
        value = str(cfg.get(key) or "").strip()
        if len(value) >= 4:
            text = text.replace(value, "***")
    # 配置里没带 token（草稿为空、或异常来自别的渠道）时，兜底打码 /bot<token>/ 路径
    text = _BOT_PATH_RE.sub(r"\1***", text)
    return text[:300]


def send_all(config: dict[str, str], message: Message) -> dict[str, str]:
    """逐个渠道发送，返回 {渠道: 结果}。换班通知里要回显这个结果。"""
    results: dict[str, str] = {}
    for channel in enabled_channels(config):
        try:
            send(config, channel, message)
            results[channel] = "ok"
        except Exception as exc:  # noqa: BLE001 - 通知失败不能影响主流程
            safe = safe_error(exc, config)
            results[channel] = f"failed: {safe}"
            log.warning("通知发送失败 channel=%s error=%s", channel, safe)
    return results


def result_text(results: dict[str, str], what: str = "通知") -> str:
    """把 send_all 的返回值翻成一句写进事件进度的话。

    事件详情里「通知」永远是最后一步，但只写「已发送」是不诚实的：
    渠道失败、压根没配渠道都得说清楚，否则用户以为推送成功去等消息。
    没启用任何渠道时返回空串 —— 什么都没发，不必在事件里占一行。

    what 默认「通知」：设置页里这一栏就叫「通知」，事件里再叫「报告」是同一件事
    两个名字（通知消息的标题仍然叫「…报告」，那是发给人的消息本身）。
    """
    failed = [channel for channel, state in results.items() if state != "ok"]
    if failed:
        return f"{what}发送失败：{'、'.join(failed)}"
    if not results:
        return ""
    return f"{what}已发送"


def note_notify(event_id: int, results: dict[str, str], what: str = "通知") -> None:
    """把发送结果写成事件的最后一条进度。没渠道 / 没有事件时不做任何事。"""
    from . import repo  # 延迟导入，避免模块级循环依赖

    text = result_text(results, what)
    if not text or not event_id:
        return
    repo.add_event_progress(int(event_id), text)


def send(config: dict[str, str], channel: str, message: Message) -> None:
    if channel == "telegram":
        _send_telegram(config, message)
    elif channel == "email":
        _send_email(config, message)
    elif channel == "webhook":
        _send_webhook(config, message)
    elif channel == "bark":
        _send_bark(config, message)
    else:
        raise ValueError(f"未知通知渠道 {channel}")


# --------------------------------------------------------------------------
# Telegram
# --------------------------------------------------------------------------

# Telegram 单条消息上限 4096 字符，留点余量给结尾提示
TG_LIMIT = 4000

_TAG_RE = re.compile(r"<[^>]+>")


def _strip_tags(text: str) -> str:
    return _TAG_RE.sub("", text)


def _clip(text: str, limit: int) -> str:
    """按行截断：直接切字符串会把 <b> / <code> 切成两半，Telegram 就会 400。"""
    if len(text) <= limit:
        return text
    kept: list[str] = []
    size = 0
    for line in text.split("\n"):
        if size + len(line) + 1 > limit - 20:
            break
        kept.append(line)
        size += len(line) + 1
    return "\n".join(kept) + "\n…（内容过长已截断）"


def _proxies(proxy: str) -> dict[str, str] | None:
    proxy = (proxy or "").strip()
    if not proxy:
        return None
    return {"http": proxy, "https": proxy}


def _send_telegram(config: dict[str, str], message: Message) -> None:
    token = config.get("notify_tg_token", "")
    chat_id = config.get("notify_tg_chat_id", "")
    if not token or not chat_id:
        raise ValueError("Telegram token 或 chat_id 未配置")

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": _clip(message.html, TG_LIMIT),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            response = requests.post(
                url,
                json=payload,
                timeout=settings.HTTP_TIMEOUT,
                proxies=_proxies(config.get("notify_tg_proxy", "")),
            )
            if response.status_code == 200:
                return
            last_error = RuntimeError(f"HTTP {response.status_code}: {response.text[:200]}")
            # 400 一般是 HTML 解析或格式问题：去掉 parse_mode 用纯文本来一次，还失败就不再重试
            if response.status_code == 400 and payload.get("parse_mode"):
                payload = {
                    **payload,
                    "text": _strip_tags(payload["text"]),
                    "parse_mode": "",
                }
                payload.pop("parse_mode", None)
                continue
            if 400 <= response.status_code < 500:
                break
        except Exception as exc:  # noqa: BLE001
            last_error = exc
        if attempt < 2:
            import time as _time

            _time.sleep(2)
    raise RuntimeError(f"Telegram 推送失败：{last_error}")


# --------------------------------------------------------------------------
# 邮件
# --------------------------------------------------------------------------

def _email_html(message: Message) -> str:
    """把 Telegram 那份文案原样转成邮件正文，只补换行。

    文案里用 `\\n` 分行（Telegram 认），但作为 `text/html` 发出去时 HTML 会把
    换行折叠成空格，整封邮件挤成一行。这里逐行补 `<br>`，内容一字不改 ——
    邮件看到的排版要和 Telegram 收到的完全一致，所以不加卡片、不加页脚。
    容器只给字体、字号、行高：`┃` 和 `━━━` 这类制表符在默认行高下会挤在一起。
    """
    body = message.html.replace("\r\n", "\n").replace("\n", "<br>\n")
    style = (
        "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,"
        "'PingFang SC','Microsoft YaHei',sans-serif;"
        "font-size:14px;line-height:1.8;color:#1f2328"
    )
    return f'<div style="{style}">{body}</div>'


def _send_email(config: dict[str, str], message: Message) -> None:
    host = config.get("notify_mail_host", "")
    port = int(config.get("notify_mail_port") or 465)
    username = config.get("notify_mail_username", "")
    password = config.get("notify_mail_password", "")
    recipient = config.get("notify_mail_to", "")
    security = (config.get("notify_mail_security") or "ssl").lower()

    mime = MIMEText(_email_html(message), "html", "utf-8")
    # 标题里已经带品牌时不再前置，否则主题会变成「CDT-Management · CDT-Management 每日报告」
    subject = message.title
    if not subject.startswith(settings.BRAND):
        subject = f"{settings.BRAND} · {subject}"
    mime["Subject"] = Header(subject, "utf-8")
    # 没填用户名时用收件人兜底，否则 From 为空很多 SMTP 会直接拒信
    mime["From"] = formataddr((str(Header(settings.BRAND, "utf-8")), username or recipient))
    mime["To"] = recipient
    mime["Date"] = formatdate(localtime=True)

    context = ssl.create_default_context()
    if security == "ssl" or port == 465:
        server = smtplib.SMTP_SSL(host, port, timeout=settings.HTTP_TIMEOUT, context=context)
    else:
        server = smtplib.SMTP(host, port, timeout=settings.HTTP_TIMEOUT)
        if security in ("tls", "starttls"):
            server.starttls(context=context)
    try:
        if password:
            server.login(username, password)
        # 发信信封的 MAIL FROM 也走同一个兜底：有些 SMTP（只填主机 + 收件人、
        # 用服务器匿名转发的场景）留空 SMTP 账号是合法的，而空 from 会被直接拒信。
        # 上面 header 里的 From 早就用 `username or recipient` 兜过一次了，两处要一致。
        server.sendmail(username or recipient, [recipient], mime.as_string())
    finally:
        try:
            server.quit()
        except Exception:
            pass


# --------------------------------------------------------------------------
# Webhook
# --------------------------------------------------------------------------

def _json_inner(value: str) -> str:
    """把值转义成「能安全放进 JSON 字符串字面量」的形式（去掉首尾引号）。

    以前是直接 str.replace 塞进用户模板：换班组名 / 服务器备注都是自由输入，
    含一个双引号（如 `香港"主力"`）就会产出 `{"content":"香港"主力"..."}`
    这种非法 JSON，对方回 400，通知静默失败。json.dumps 顺带把换行转成 \\n，
    正好也是嵌进 JSON 字符串该有的样子。
    """
    return json.dumps(str(value), ensure_ascii=False)[1:-1]


def _send_webhook(config: dict[str, str], message: Message) -> None:
    url = config.get("notify_wh_url", "")
    method = (config.get("notify_wh_method") or "POST").upper()
    headers = {"Content-Type": "application/json"}
    raw_headers = config.get("notify_wh_headers", "")
    if raw_headers:
        try:
            headers.update(json.loads(raw_headers))
        except Exception:
            log.warning("Webhook 自定义 headers 不是合法 JSON，已忽略")

    body = config.get("notify_wh_body", "")
    if not body:
        body = json.dumps(
            {"title": message.title, "text": message.text, "kind": message.kind},
            ensure_ascii=False,
        )
    else:
        body = (
            body.replace("{title}", _json_inner(message.title))
            .replace("{text}", _json_inner(message.text))
            .replace("{kind}", _json_inner(message.kind))
        )

    if method == "GET":
        response = requests.get(url, headers=headers, timeout=settings.HTTP_TIMEOUT)
    else:
        response = requests.request(
            method, url, headers=headers, data=body.encode(), timeout=settings.HTTP_TIMEOUT
        )
    if response.status_code >= 300:
        raise RuntimeError(f"Webhook 返回 HTTP {response.status_code}")


def _send_bark(config: dict[str, str], message: Message) -> None:
    """Bark：iOS 推送。设备密钥 + 服务器地址，可选 Basic 认证、分组与铃声。"""
    device_key = (config.get("notify_bark_device_key") or "").strip()
    if not device_key:
        raise ValueError("请填写 Bark 设备密钥")
    address = (config.get("notify_bark_url") or BARK_DEFAULT_URL).strip()
    try:
        parsed = urlsplit(address)
        valid_url = (
            parsed.scheme in ("http", "https") and parsed.hostname
            and parsed.username is None and not parsed.query and not parsed.fragment
            and not any(char.isspace() for char in address)
        )
    except ValueError:
        valid_url = False
    if not valid_url:
        raise ValueError("请填写 Bark 服务器的 HTTP(S) 地址，Basic 认证请使用单独的字段")
    path = parsed.path.rstrip("/")
    if not path.endswith("/push"):
        path += "/push"
    endpoint = urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))

    username = config.get("notify_bark_basic_username") or ""
    password = config.get("notify_bark_basic_password") or ""
    if username and not password:
        raise ValueError("启用 Bark Basic 认证时请填写密码")

    payload = {"device_key": device_key, "title": message.title, "body": message.text}
    for field in ("group", "sound"):
        if value := (config.get(f"notify_bark_{field}") or "").strip():
            payload[field] = value
    try:
        response = requests.post(
            endpoint, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
            auth=(username, password) if username else None,
            timeout=settings.HTTP_TIMEOUT, allow_redirects=False,
        )
    except (requests.RequestException, UnicodeError) as exc:
        raise RuntimeError(f"Bark 请求失败（{type(exc).__name__}）") from None
    if not 200 <= response.status_code < 300:
        detail = f"Bark 返回 HTTP {response.status_code}"
        if response.status_code == 401:
            detail += "，请核对 Basic 认证账号和密码"
        elif response.status_code == 403:
            if response.headers.get("CF-Mitigated", "").lower() == "challenge":
                detail += "，Cloudflare 对此请求发起了安全验证"
            else:
                detail += "，请检查 Bark 或反向代理的访问规则"
            ray = response.headers.get("CF-Ray", "")
            if re.fullmatch(r"[0-9a-f]{16,32}(?:-[A-Z]{3})?", ray):
                detail += f"（Cloudflare Ray ID {ray}）"
        raise RuntimeError(detail)
    try:
        result = response.json()
    except ValueError:
        raise RuntimeError("Bark 返回了无法解析的响应") from None
    if not isinstance(result, dict) or result.get("code") != 200:
        raise RuntimeError("Bark 拒绝了推送请求")
