"""HTTP API。"""

from __future__ import annotations

import calendar
import datetime as dt
import ipaddress
import json
import logging
import math
import threading
import time
from functools import wraps
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from . import (
    aliyun,
    backup,
    balance,
    billing,
    ddns,
    dns,
    eip,
    messages,
    notify,
    owners,
    probe,
    repo,
    security,
    settings,
)
from .shift import (
    PHASE_BREAKER,
    PHASE_ERROR,
    PHASE_FAILOVER,
    PHASE_LIMIT_STOP,
    PHASE_MANUAL,
    PHASE_SETTLED,
    PHASE_SWITCHING,
    TRANSIENT_STATUS,
    _hhmm_to_minutes,
    _timezone,
    active_members,
    actual_duty,
    current_member_index,
    engine,
    gap_summary,
    is_gap_group,
    keepalive_window,
    member_span_label,
    next_switch_at,
)

log = logging.getLogger("cdt-management.api")

PHASE_LABELS = {
    PHASE_SWITCHING: "换班中",
    PHASE_SETTLED: "已就绪",
    PHASE_FAILOVER: "故障转移",
    PHASE_MANUAL: "手动换班",
    PHASE_BREAKER: "熔断停机",
    PHASE_LIMIT_STOP: "流量超限停机",
    PHASE_ERROR: "异常",
    "pending": "待执行",
}

# 换班组徽章：说「此刻真实状态」，而不是上一轮写进库的阶段。
#
# 只留用户扫一眼需要知道的 8 种。下面这些中间态刻意合并掉了：
#   - 手动换班 / 抢占恢复 / 状态没读到 → 都归「换班中」（系统正在把状态摆正，
#     过程细节在事件里，徽章上说三遍只是噪音）
#   - 熔断停机 / 超限停机 → 都归「已停机」（都是流量保护主动停的，原因看事件）
GROUP_STATES = {
    "scheduled": "正常排班中",
    "switching": "换班中",
    "failover": "故障转移中",
    "stopped": "已停机",
    "error": "换班异常",
    "disabled": "已停用",
    "gap": "空档中",
    "idle": "待排班",
}


def group_state(
    group: dict[str, Any],
    run: dict[str, Any],
    picked: tuple[dict[str, Any], int] | None,
    members: list[dict[str, Any]],
    servers: dict[int, dict[str, Any]],
) -> str:
    """按「实际状态 vs 排班表」判当前状态，供界面徽章使用。

    优先级：停用 / 待排班 / 异常 / 已停机 → 换班中 → 故障转移（整段班次都算）
    → 正常排班中。下次正常换班会开新班次（新的 run），故障转移标记随之清零。
    """
    if not group.get("enabled"):
        return "disabled"
    if not picked:
        # 空档期：排班表没安排当班，全组停机是预期状态，别报成「待排班」
        return "gap" if len(members) >= 2 and is_gap_group(group) else "idle"
    if len(members) < 2:
        return "idle"

    phase = str(run.get("phase") or "")
    if phase == PHASE_ERROR:
        return "error"
    # 熔断（全组都接不了）和超限（当班自己超了）都是流量保护主动停机，
    # 徽章上只报「已停机」，具体是哪一种看事件标题
    if phase in (PHASE_BREAKER, PHASE_LIMIT_STOP):
        return "stopped"

    duty_id = int(picked[0]["server_id"])
    duty = servers.get(duty_id) or {}
    duty_status = str(duty.get("instance_status") or "")
    if not duty_status:
        # 状态还没读到：引擎下一轮就会同步，界面按「换班中」处理，
        # 既不误报「正常排班中」，也不用单独造一个吓人的「状态未知」
        return "switching"

    # 覆盖来源：故障转移会在整段班次里换掉当班，颜色据此走。
    # 手动换班不单独成状态 —— 人点的切换和自动切换在徽章上是同一件事。
    override = "failover" if run.get("failover") else ""

    if duty_status in TRANSIENT_STATUS:
        return override or "switching"
    if duty_status != "Running":
        # 该跑却没跑：被抢占或被手动关机，引擎正拉起
        return override or "switching"
    unknown_member = False
    for member in members:
        other_id = int(member["server_id"])
        if other_id == duty_id:
            continue
        other = servers.get(other_id) or {}
        other_status = str(other.get("instance_status") or "")
        if other_status == "Running" or other_status in TRANSIENT_STATUS:
            # 非当班还有在跑或正在停：换班还没到位
            return override or "switching"
        if not other_status:
            unknown_member = True
    if unknown_member:
        # 有成员状态还没读到：不知道它停没停，不能报「正常排班中」
        return override or "switching"
    return override or "scheduled"


# 配置变更事件里给人看的字段名，避免把 ddns_cf_token 这种内部键直接甩到界面上
SETTING_LABELS = {
    "timezone": "时区",
    "traffic_threshold_pct": "流量阈值",
    "reconcile_interval": "同步间隔",
    "reconcile_offset": "巡检起始秒",
    "public_url": "对外访问地址",
    "daily_report_enabled": "每日汇总",
    "daily_report_time": "汇总时间",
    "notify_on_shift": "联合换班通知",
    "notify_on_balance": "流量均衡通知",
    "notify_on_balance_error": "流量均衡异常通知",
    "notify_on_failover": "故障转移通知",
    "notify_on_recovery": "抢占恢复通知",
    "notify_on_breaker": "全局熔断通知（全部成员）",
    "notify_on_limit_stop": "超限停机通知（单台）",
    "notify_on_error": "异常通知",
    "notify_on_keepalive": "保活通知",
    "notify_on_login": "异常登录通知",
    "ddns_enabled": "DDNS 开关",
    "ddns_provider": "DDNS 服务商",
    "ddns_cf_auth_mode": "DDNS 认证方式",
    "ddns_cf_email": "DDNS 账号",
    "ddns_cf_token": "DDNS Token",
    "ddns_cf_key": "DDNS Global Key",
    "ddns_zone_id": "Zone ID",
    "ddns_record": "默认域名",
    "ddns_records": "DDNS 记录名",
    "ddns_ttl": "TTL",
    "ddns_proxied": "CDN 代理",
    "billing_enabled": "费用查询",
    "billing_interval": "费用查询间隔",
    "notify_tg_enabled": "Telegram 开关",
    "notify_tg_token": "Telegram Token",
    "notify_tg_chat_id": "Telegram Chat",
    "notify_tg_proxy": "Telegram 代理",
    "notify_mail_enabled": "邮件开关",
    "notify_mail_host": "SMTP 主机",
    "notify_mail_port": "SMTP 端口",
    "notify_mail_security": "SMTP 加密",
    "notify_mail_username": "SMTP 账号",
    "notify_mail_password": "SMTP 密码",
    "notify_mail_to": "收件人",
    "notify_wh_enabled": "Webhook 开关",
    "notify_wh_url": "Webhook 地址",
    "notify_wh_method": "Webhook 方法",
    "notify_wh_body": "Webhook 请求体",
    "notify_wh_headers": "Webhook 请求头",
    "notify_bark_enabled": "Bark 开关",
    "notify_bark_url": "Bark 地址",
    "notify_bark_device_key": "Bark 设备密钥",
    "notify_bark_group": "Bark 分组",
    "notify_bark_sound": "Bark 铃声",
    "notify_bark_basic_username": "Bark 认证账号",
    "notify_bark_basic_password": "Bark 认证密码",
    "admin_username": "用户名",
    "admin_password": "登录密码",
}

# 内部状态键不算「本次改动」，别让它们出现在事件摘要里
SETTING_LABELS_SKIP = {
    "session_epoch",
    "initialized",
    "privacy_mask",
    "totp_enabled",
    "totp_secret",
    "totp_recovery_codes",
    "last_login_ip",
}


def _setting_labels(keys: list[str]) -> str:
    keys = [key for key in keys if key not in SETTING_LABELS_SKIP]
    names = [SETTING_LABELS.get(key, key) for key in sorted(keys)]
    if len(names) > 8:
        return "、".join(names[:8]) + f" 等 {len(names)} 项"
    return "、".join(names)


def _config_from_draft(payload: dict[str, Any]) -> dict[str, str]:
    """把前端设置表单草稿转成 config dict，供「测试连接」使用。

    测试要用当前表单里填的值，而不是已保存的旧配置；但敏感字段（token / key /
    密码）在表单里留空表示「不修改」，这时回退到已保存的真实值，否则测试会误报未配置。
    """
    saved = repo.get_settings()
    cfg: dict[str, str] = dict(saved)

    def put(key: str, value: Any) -> None:
        if value is not None:
            cfg[key] = str(value)

    def put_bool(key: str, value: Any) -> None:
        if value is not None:
            cfg[key] = "1" if value else "0"

    put("timezone", payload.get("timezone"))
    put("traffic_threshold_pct", payload.get("traffic_threshold_pct"))
    put("reconcile_interval", payload.get("reconcile_interval"))
    # 对外访问地址：探针一键命令按它拼。留空表示「按请求头自动推断」。
    put("public_url", payload.get("public_url"))
    put_bool("billing_enabled", payload.get("billing_enabled"))
    put_bool("daily_report_enabled", payload.get("daily_report_enabled"))
    put("daily_report_time", payload.get("daily_report_time"))
    for key in (
        "notify_on_shift",
        "notify_on_failover",
        "notify_on_balance",
        "notify_on_recovery",
        "notify_on_breaker",
        "notify_on_limit_stop",
        "notify_on_error",
        "notify_on_keepalive",
    ):
        put_bool(key, payload.get(key))

    ddns = payload.get("ddns") or {}
    if ddns:
        put_bool("ddns_enabled", ddns.get("enabled"))
        put("ddns_cf_auth_mode", ddns.get("cf_auth_mode"))
        put("ddns_cf_email", ddns.get("cf_email"))
        put("ddns_zone_id", ddns.get("zone_id"))
        put("ddns_ttl", ddns.get("ttl"))
        put_bool("ddns_proxied", ddns.get("proxied"))
        # 敏感字段：草稿有值就用草稿，留空回退已保存值
        if ddns.get("cf_token"):
            cfg["ddns_cf_token"] = str(ddns["cf_token"])
        if ddns.get("cf_key"):
            cfg["ddns_cf_key"] = str(ddns["cf_key"])

    tg = payload.get("telegram") or {}
    if tg:
        put_bool("notify_tg_enabled", tg.get("enabled"))
        put("notify_tg_chat_id", tg.get("chat_id"))
        put("notify_tg_proxy", tg.get("proxy"))
        if tg.get("token"):
            cfg["notify_tg_token"] = str(tg["token"])

    mail = payload.get("email") or {}
    if mail:
        put_bool("notify_mail_enabled", mail.get("enabled"))
        put("notify_mail_host", mail.get("host"))
        put("notify_mail_port", mail.get("port"))
        put("notify_mail_security", mail.get("security"))
        put("notify_mail_username", mail.get("username"))
        put("notify_mail_to", mail.get("to"))
        if mail.get("password"):
            cfg["notify_mail_password"] = str(mail["password"])

    wh = payload.get("webhook") or {}
    if wh:
        put_bool("notify_wh_enabled", wh.get("enabled"))
        put("notify_wh_url", wh.get("url"))
        put("notify_wh_method", wh.get("method"))
        put("notify_wh_body", wh.get("body"))
        if wh.get("headers"):
            cfg["notify_wh_headers"] = str(wh["headers"])

    bark = payload.get("bark") or {}
    if bark:
        put_bool("notify_bark_enabled", bark.get("enabled"))
        put("notify_bark_url", bark.get("url"))
        put("notify_bark_group", bark.get("group"))
        put("notify_bark_sound", bark.get("sound"))
        put("notify_bark_basic_username", bark.get("basic_username"))
        if bark.get("device_key"):
            cfg["notify_bark_device_key"] = str(bark["device_key"])
        if bark.get("basic_password"):
            cfg["notify_bark_basic_password"] = str(bark["basic_password"])

    return cfg

_login_failures: dict[str, list[float]] = {}
_login_lock = threading.Lock()
LOGIN_WINDOW = 300
LOGIN_MAX_FAILURES = 8
# 副桶（X-Forwarded-For 那一把）的阈值倍数：伪造来源 IP 的人只能打满自己编的桶，
# 共用的网关桶要累积到 8×8 次才锁，足够挡住爆破又不至于误伤同一出口的正常用户。
_LOGIN_BACKUP_FACTOR = 8

# 概览页的事件窗口：一次最多给这么多条。前端先露 8 条，
# 剩下的点「显示更多事件」再展开，不用每次翻页都重新请求。
OVERVIEW_EVENT_LIMIT = 20


# --------------------------------------------------------------------------
# 鉴权
# --------------------------------------------------------------------------

def _is_initialized() -> bool:
    return repo.get_setting("initialized") == "1"


def _session_epoch() -> int:
    try:
        return int(repo.get_setting("session_epoch") or 0)
    except Exception:
        return 0


def _current_user(request: Request) -> str | None:
    token = request.cookies.get(settings.SESSION_COOKIE, "")
    user = security.read_session(token, _session_epoch())
    if not user:
        return None
    # 退出登录过的那张票据即使被翻出来也不认：会话本身无状态，光删 cookie
    # 吊销不了，票据在 14 天有效期内仍然能用。
    try:
        if repo.is_session_revoked(security.session_id(token)):
            return None
    except Exception:  # noqa: BLE001
        # 黑名单查不到就保守拒绝（fail-closed）。签名本身虽然验过了，但「查不到
        # 吊销名单」意味着无法排除这是一张已注销/被盗的票据 —— 放行等于让退出登录
        # 在这段时间里形同虚设。库真锁住了，其它接口本来也用不了，让人重登一次
        # 比静默放行安全。
        log.warning("会话黑名单查询失败，本次请求按未登录处理", exc_info=True)
        return None
    return user


def require_admin(request: Request) -> str:
    user = _current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    return user


def require_csrf(request: Request) -> None:
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    cookie = request.cookies.get(settings.CSRF_COOKIE, "")
    header = request.headers.get("x-cdt-csrf", "")
    if not cookie or cookie != header:
        raise HTTPException(status_code=403, detail="CSRF 校验失败")


# --------------------------------------------------------------------------
# 流量探针（vnstat）：令牌鉴权与地址拼装
# --------------------------------------------------------------------------

# 脚本每 60 秒上报一次。写进 /probe/config 的回执里，脚本按这个值装 timer，
# 以后想调节奏只改服务端，不用让所有人重装。
# 为什么是 60 秒：面板巡检本身最快 30 秒一轮（CDT_RECONCILE_INTERVAL），
# 上报再密也只是把读数堆在库里，判定不会更快。60 秒与默认巡检周期对齐，
# 2 Gbps 满速下每轮最多多跑 15 GB，配合阈值能留出反应时间。
PROBE_REPORT_INTERVAL = 60
# 同一台机器两次上报的最小间隔。脚本被手动多跑几次、或者用户装了两遍，
# 都不至于把库刷成高频写入。只对「读数完全没变」的重复上报生效 ——
# 读数变了就该落库，否则手动排障时打一次接口看不到任何反应。
PROBE_MIN_GAP = 5.0
PROBE_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "probe-install.sh"

_probe_lock = threading.Lock()
# server_id -> (上次落库时刻, 上次的原始读数签名)
_probe_last_report: dict[int, tuple[float, tuple[int, int, float]]] = {}


def _probe_token(request: Request) -> str:
    """从 Authorization 头取令牌明文。只认 Bearer，不接受查询串。"""
    header = request.headers.get("authorization", "")
    scheme, _, raw = header.partition(" ")
    if scheme.lower() != "bearer" or not raw.strip():
        raise HTTPException(status_code=401, detail="缺少探针令牌")
    return raw.strip()


def _probe_auth(request: Request) -> dict[str, Any]:
    """用探针令牌换实例。找不到就是 401 —— 不区分「令牌错」和「实例已删」，
    避免拿一个无效令牌来试探哪些实例存在。"""
    server = repo.server_by_probe_token(probe.hash_token(_probe_token(request)))
    if server is None:
        raise HTTPException(status_code=401, detail="探针令牌无效")
    return server


def _probe_base(request: Request) -> str:
    """面板对外的根地址，用来拼一键命令和脚本里的上报地址。

    优先用「设置 → 对外访问地址」：反代挂在子路径（`/cdt/`）时，
    `proxy_pass` 会把前缀剥掉，只靠 Host 头拼出来的地址会少一段，
    脚本上报全部 404。没有配置时按反代传来的协议和 Host 兜底。
    """
    configured = str(repo.get_setting("public_url", "") or "").strip()
    if configured:
        return configured.rstrip("/")
    proto = (request.headers.get("x-forwarded-proto") or "http").split(",")[0].strip()
    host = (request.headers.get("host") or "").strip()
    if not host:
        return ""
    return f"{proto or 'http'}://{host}"


def _probe_command(request: Request, token: str, uninstall: bool = False) -> str:
    """给用户复制的一行命令。令牌放请求头：反代 access log 默认记 URL 不记 header。"""
    base = _probe_base(request)
    if not base:
        return ""
    tail = " | sudo sh -s -- --uninstall" if uninstall else " | sudo sh"
    return f'curl -fsSL -H "Authorization: Bearer {token}" {base}/api/v1/probe/install.sh{tail}'


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


# --------------------------------------------------------------------------
# 序列化
# --------------------------------------------------------------------------

def _as_int(value: Any, label: str) -> int:
    """把前端传来的值转整数，转不动就报一句人话。

    直接 int() 时用户看到的是 `invalid literal for int() with base 10: 'abc'`，
    这种 Python 原文不该出现在界面提示里。
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label}应为整数") from None


def _fmt_minute(minute: int) -> str:
    return "24:00" if minute >= 1440 else f"{minute // 60:02d}:{minute % 60:02d}"


def _member_labels(members: list[dict[str, Any]]) -> dict[int, str]:
    labels: dict[int, str] = {}
    for member in members:
        server_id = int(member.get("server_id") or 0)
        if not server_id or server_id in labels:
            continue
        server = repo.get_server(server_id)
        labels[server_id] = str((server or {}).get("label") or f"#{server_id}")
    return labels


def _validate_timetable_coverage(members: list[dict[str, Any]]) -> None:
    """时刻表允许留空档，但任何一分钟最多归一台。

    空档（没排到的时段）是合法配置：全组按各自的「下班后」动作处理，面板会标出
    「X:XX–Y:YY 空档」。所以这里只拦两种真正的错误：区间重叠、起止相同。
    重叠必须拦 —— 引擎是「按成员登记顺序取第一个命中」，后写的那段会被静默吃掉，
    界面上画的表和引擎实际跑的表不是一回事。
    """
    spans: list[tuple[int, int]] = []
    for member in members:
        start = _hhmm_to_minutes(member.get("start_time"))
        end = _hhmm_to_minutes(member.get("end_time"))
        if start < 0 or end < 0:
            return  # 格式非法，交给 repo.upsert_group 统一报「格式应为 HH:MM」
        spans.append((start, end))

    labels = _member_labels(members)
    texts = [
        (labels.get(int(m.get("server_id") or 0), ""), str(m.get("start_time") or ""), str(m.get("end_time") or ""))
        for m in members
    ]

    # 「最后一位」= 起得最晚的那段（start 最大），只有它允许跨午夜溢出到次日凌晨
    last_index = max(range(len(spans)), key=lambda i: spans[i][0])

    owner = [-1] * 1440
    for index, (start, end) in enumerate(spans):
        if start == end:
            raise ValueError(f"「{texts[index][0]}」的起止时刻不能相同")
        # 排班表就是一天 0–24 点之内切分，只有「最后一位」可以跨午夜溢出几小时到
        # 次日凌晨（22:00–02:00）。中间的成员跨天会把当天 0–24 点切成两段隔天的区间，
        # 面板、通知、引擎三处含义对不上，所以仍拒绝。结束 00:00 是「到午夜」，不算跨天。
        if end < start and end != 0 and index != last_index:
            raise ValueError(
                f"「{texts[index][0]}」{texts[index][1]}–{texts[index][2]} 的结束时刻早于"
                "开始时刻；只有当天最后一班可以跨午夜，到午夜请把结束填成 24:00"
            )
        ranges = [(start, 1440), (0, end)] if end < start else [(start, end)]
        for lo, hi in ranges:
            for minute in range(lo, hi):
                if owner[minute] >= 0:
                    other = owner[minute]
                    raise ValueError(
                        f"「{texts[index][0]}」{texts[index][1]}–{texts[index][2]} 与"
                        f"「{texts[other][0]}」{texts[other][1]}–{texts[other][2]}"
                        f" 在 {_fmt_minute(minute)} 重叠，同一时刻只能有一台当班"
                    )
                owner[minute] = index


def _validate_group_timetable(payload: dict[str, Any]) -> None:
    """一天一轮就是一张当天 0–24 点的排班表：每台启用成员都得有起止时刻。

    只填一部分就拒绝保存 —— 宁可报错，也不让引擎排出一张和界面对不上的表。
    全都没填的按老写法处理（repo 会从 0 点起按小时数依次排开），这里放行。
    """
    all_members = [m for m in (payload.get("members") or []) if isinstance(m, dict)]
    # 24:00 是「到午夜」的自然写法，等价于 00:00（跨天区间的终点）。
    # 在建校验之前就归一化掉，引擎和仓储那边只认 00:00 一种写法。
    for member in all_members:
        if str(member.get("end_time") or "").strip() == "24:00":
            member["end_time"] = "00:00"
    members = [m for m in all_members if m.get("enabled", True)]
    filled = [
        m
        for m in members
        if str(m.get("start_time") or "").strip() and str(m.get("end_time") or "").strip()
    ]
    if filled and len(filled) != len(members):
        raise ValueError("要么每台成员都填起止时刻，要么全部留空（从 0 点起按小时数依次排）")
    if filled:
        _validate_timetable_coverage(members)


def _keepalive_window(payload: dict[str, Any]) -> tuple[str, str, int, int]:
    """解析并校验单机保活的运行窗口，返回 (start_time, end_time, start_day, end_day)。

    两个维度都只允许「全空（不限）」或「成对」：

    - 时段在 24 小时循环上理解：结束晚于开始 = 当天内；结束早于开始 = 跨天到次日
      （「20:00–06:00」即今天 20 点跑到次日 6 点）；结束填 00:00 且开始非零按老
      习惯表示「到当天 24:00」；起止相同 = 正好 24 小时整，等于不限（前端会提示）。
    - 日期必须在同一个月内（1 ≤ start ≤ end ≤ 31，不跨月）：每个月天数不同，
      跨月边界没法用两个固定数字表达。

    只填一半（比如只填开始时刻）当错误处理，不做静默兜底 —— 静默兜底的结果是
    界面显示着时段、引擎却当没配，这种「表里不一」最难排查。
    """
    start_raw = str(payload.get("start_time") or "").strip()
    end_raw = str(payload.get("end_time") or "").strip()
    if bool(start_raw) != bool(end_raw):
        raise ValueError("运行时段的起止时刻要成对填写，或都留空（全天）")
    if start_raw:
        if not repo.is_hhmm(start_raw) or not repo.is_hhmm(end_raw):
            raise ValueError("运行时段要用 HH:MM 格式，例如 08:00")

    try:
        start_day = int(payload.get("start_day") or 0)
        end_day = int(payload.get("end_day") or 0)
    except (TypeError, ValueError):
        raise ValueError("运行日期必须是 1–31 的数字") from None
    if bool(start_day) != bool(end_day):
        raise ValueError("运行日期的起止日要成对填写，或都留空（全月）")
    if start_day:
        if not (1 <= start_day <= 31 and 1 <= end_day <= 31):
            raise ValueError("运行日期必须在 1–31 之间")
        if end_day < start_day:
            raise ValueError("运行日期的结束日不能早于开始日（不支持跨月）")

    return start_raw, end_raw, start_day, end_day


def _eip_guard(handler):
    """换 IP 执行期间不接受并发的写操作：省得两边同时动同一台实例。"""

    @wraps(handler)
    def guarded(*args, **kwargs):
        with eip.shared() as allowed:
            if not allowed:
                raise HTTPException(status_code=409, detail="正在更换 IP，请稍后重试")
            return handler(*args, **kwargs)

    return guarded


def _check_eip_server(server_id: int, *, include_cleanup: bool = False) -> None:
    if server_id in eip.pending_ids(critical=not include_cleanup):
        raise HTTPException(status_code=409, detail="此实例正在更换 IP 或清理 IP")


def _check_eip_group(group: dict[str, Any] | None, members: list[int] | None = None) -> None:
    blocked = eip.pending_ids(critical=True)
    if eip.group_pending(group, blocked) or blocked.intersection(members or []):
        raise HTTPException(status_code=409, detail="组内有实例正在更换 IP")


def _check_eip_dns(row: dict[str, Any] | None, kind: str = "", target_id: int = 0) -> None:
    blocked = eip.pending_ids(critical=True)
    saved = row or {}
    if eip.target_pending(kind, target_id, blocked) or eip.target_pending(
        str(saved.get("target_kind") or ""), int(saved.get("target_id") or 0), blocked,
    ):
        raise HTTPException(status_code=409, detail="域名关联的实例正在更换 IP")


def _managed_map() -> dict[int, dict[str, Any]]:
    """哪台服务器被哪个自动化流程接管。

    单机保活 / 联合换班 / 流量均衡三者互斥，判定统一放在 owners 里，
    界面和入组校验读的是同一份结果。
    """
    return owners.managed_map()


def _server_labels() -> dict[int, str]:
    return {int(s["id"]): str(s.get("label") or f"#{s['id']}") for s in repo.list_servers()}


def _check_ddns(kind: str, target_id: int, record: Any) -> str:
    """只校验不改库：写组配置之前先把记录占用冲突挡掉。"""
    name = str(record or "").strip()
    if not name:
        return ""
    row = repo.get_dns_record(name)
    if row is None:
        raise ValueError(f"{name} 还没在 DNS 页登记，先去 DNS 页添加")
    owner_kind = str(row.get("target_kind") or "")
    owner_id = int(row.get("target_id") or 0)
    if owner_kind and not (owner_kind == kind and owner_id == int(target_id)):
        raise ValueError(f"{name} 已被其他目标绑定，先解绑再选它")
    return name


def _bind_ddns(kind: str, target_id: int, record: Any) -> None:
    """把组绑到一条记录上（组设置里的下拉）。

    只接受「还没被别的目标占用的记录」：一条域名同时归两个组，两边每轮都会
    把解析改成自己的当班机，来回抢，界面上看不出谁是对的。当前组自己已经
    占着的那条要放行，否则编辑已有组会一直报错。
    """
    name = _check_ddns(kind, target_id, record)
    for current in repo.dns_records_of(kind, target_id):
        if current != name:
            repo.unbind_dns_record(current)
    if name:
        repo.bind_dns_record(name, kind, target_id)


def _finite_gb(value: Any, fallback: float = 0.0) -> float:
    """老库里可能已经有 inf / nan（1.3.6 之前写入没拦），展示时兜成有限值。

    JSON 不接受 Infinity / NaN，一条脏数据就能让整个服务器页和仪表盘返回 400；
    兜底后页面还能打开，用户也能进编辑框把数值改回来。
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    return number if math.isfinite(number) else fallback


def _opt_gb(value: Any) -> float | None:
    """可选流量读数：没读过 / 脏值一律 None，绝不折成 0。

    折成 0 会被界面读成「这台本月一点流量都没用」，而真相是「这一轮没读上」。
    卡片那一行要么显示数字，要么整行不渲染。
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def server_summary(
    server: dict[str, Any],
    managed: dict[int, dict[str, Any]] | None = None,
    dns_map: dict[int, list[str]] | None = None,
    eip_states: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    used = server.get("traffic_used")
    quota_raw = server.get("quota_gb")
    quota = _finite_gb(quota_raw) or 1
    owner = (managed or {}).get(int(server.get("id") or 0))
    return {
        "id": server.get("id"),
        "label": server.get("label") or "",
        "access_key_masked": server.get("access_key_masked") or "",
        "access_key_id_masked": server.get("access_key_id_masked") or "",
        "region_id": server.get("region_id") or "",
        "site": repo.normalize_site(server.get("site")),
        "instance_id": server.get("instance_id") or "",
        "quota_gb": _finite_gb(quota_raw),
        "threshold_gb": _finite_gb(server.get("threshold_gb")),
        "remark": server.get("remark") or "",
        "traffic_used": used,
        "traffic_percent": round((used or 0) / quota * 100, 2) if used is not None else None,
        # 两个原始读数分开给：卡片要同时显示「API 读到多少」和「vnstat 读到多少」，
        # 只给取大后的 used 没法解释「为什么面板比控制台高」。
        # 探针没启用时这两个都是 None，前端据此不渲染那一行。
        "traffic_api_gb": _opt_gb(server.get("traffic_api_gb")),
        "traffic_probe_gb": _opt_gb(server.get("traffic_probe_gb")),
        "probe": probe.describe(server),
        "instance_status": server.get("instance_status") or "Unknown",
        "stop_mode": repo.normalize_stop_mode(server.get("stop_mode")),
        "stopped_mode": server.get("stopped_mode") or "",
        "public_ip": server.get("public_ip") or "",
        "traffic_checked_at": server.get("traffic_checked_at") or 0,
        "status_checked_at": server.get("status_checked_at") or 0,
        "secret_configured": server.get("secret_configured", False),
        # None 表示闲散机器：没编进任何自动化流程，可以随时手动开关机
        "managed": owner,
        # 本月账单 + 账户余额快照（慢数据，后台定时刷新，读库不出网）
        "billing": billing.summary_of(server),
        # 绑定的 DNS 域名（可能有多条，用顿号连起来）；空串表示这台机器没占任何记录
        "dns_record": "、".join((dns_map or {}).get(int(server.get("id") or 0), [])),
        # 更换 IP 的最近一条任务：pending 时卡片禁用启停，old_kept 时给出「退回/释放」入口
        "eip": (eip_states or {}).get(
            (str(server.get("instance_id") or ""), str(server.get("region_id") or ""))
        ),
    }


def _group_payload(
    group: dict[str, Any],
    config: dict[str, str],
    now_ts: float,
    managed: dict[int, dict[str, Any]] | None = None,
    books: dict[str, dict[int, list[str]]] | None = None,
) -> dict[str, Any]:
    members = active_members(group)
    # 「此刻谁是当班」只有一处判定：故障转移和人工换班都会覆盖时钟算出来的那台。
    # 这里以前只认 failover，手动换完班界面还高亮着上一台（而且是已停机的那台）。
    picked = actual_duty(group, now_ts)
    duty_id = int(picked[0]["server_id"]) if picked else 0
    shift_start = picked[1] if picked else 0
    slot_key = str(shift_start)
    run = repo.get_run(int(group["id"]), slot_key) or {} if picked else {}
    nxt = next_switch_at(group, now_ts)
    servers = {int(s["id"]): s for s in repo.list_servers()}
    eip_states = eip.summaries()

    member_payload = []
    for member in group.get("members") or []:
        server = servers.get(int(member["server_id"]))
        member_payload.append(
            {
                "id": member["id"],
                "server_id": member["server_id"],
                "position": member["position"],
                "hours": member["hours"],
                "days": member.get("days") or 0,
                # 一月一轮的起止日（1–31）：界面直接读它渲染，不再自己按天数推算，
                # 否则月中空档一出现，界面算出来的段和引擎排出来的表就对不上。
                "start_day": member.get("start_day") or 0,
                "end_day": member.get("end_day") or 0,
                # 这一班在人眼里的写法：月模式「1–15 日」、一天一轮「08:00–20:00」，
                # 空串只在数据缺时刻时出现，界面自己退回「N 小时」
                "span_label": member_span_label(group, member, now_ts),
                "slot_name": member.get("slot_name") or "",
                "start_time": member.get("start_time") or "",
                "end_time": member.get("end_time") or "",
                "enabled": bool(member["enabled"]),
                "is_duty": int(member["server_id"]) == duty_id,
                "server": server_summary(server, managed, (books or {}).get("servers"), eip_states)
                if server
                else None,
            }
        )

    state = group_state(group, run, picked, members, servers)
    # 空档长度交给引擎算：它最清楚时刻表怎么分、月表怎么截断
    gap_hours, gap_days = gap_summary(group, now_ts)

    return {
        "id": group["id"],
        "name": group.get("name") or "",
        "enabled": bool(group.get("enabled")),
        "failover_enabled": bool(group.get("failover_enabled")),
        "cycle": str(group.get("cycle") or "day"),
        # 一月一轮的换班时刻（兼容老数据）；运行窗口上线后前端改读 window_start/end
        "switch_time": str(group.get("switch_time") or "00:00"),
        # 组级运行窗口（一月一轮）：每天开机时段，00:00/00:00 = 全天，终点早于起点 = 跨午夜
        "window_start": str(group.get("window_start") or "00:00"),
        "window_end": str(group.get("window_end") or "00:00"),
        # 绑定关系在 DNS 页维护，这里只是读出来显示（可能有多条，顿号连接）
        "ddns_record": "、".join((books or {}).get("groups", {}).get(int(group["id"]), [])),
        "anchor_at": group.get("anchor_at") or 0,
        "cycle_hours": round(sum(float(m["hours"]) for m in members), 2),
        "members": member_payload,
        "duty_server_id": duty_id,
        "shift_started_at": shift_start,
        "next_switch_at": int(nxt) if nxt else 0,
        "phase": run.get("phase") or "pending",
        "phase_label": PHASE_LABELS.get(run.get("phase") or "pending", "待执行"),
        # 空档期：当班为空，next_switch_at 就是空档结束、下一班开始的时刻
        "gap": bool(not picked and is_gap_group(group)),
        # 排不满的那一截有多长：时间轴画灰色段、元信息行写「空档 N 小时 / N 天」
        "gap_hours": gap_hours,
        "gap_days": gap_days,
        "state": state,
        "state_label": GROUP_STATES.get(state, "状态未知"),
        "note": run.get("note") or "",
        "updated_at": run.get("updated_at") or 0,
        "current_index": current_member_index(group, now_ts),
    }


# --------------------------------------------------------------------------
# 路由注册
# --------------------------------------------------------------------------

def register(app: FastAPI) -> None:
    @app.exception_handler(ValueError)
    def _value_error(_request: Request, exc: ValueError):  # noqa: ANN202
        return _error(400, "invalid_request", str(exc))

    @app.exception_handler(HTTPException)
    def _http_error(_request: Request, exc: HTTPException):  # noqa: ANN202
        code = "unauthorized" if exc.status_code == 401 else "request_failed"
        return _error(exc.status_code, code, str(exc.detail))

    @app.exception_handler(Exception)
    def _unhandled(_request: Request, exc: Exception):  # noqa: ANN202
        # 兜住所有没被上面 handler 接住的异常（阿里云调用、SQLite 锁、出网失败等），
        # 别把 Python 栈和内部路径直接甩给前端，也别让请求变成一句无信息的 500。
        log.exception("未处理异常")
        return _error(500, "internal_error", "服务器内部错误，请查看日志")

    # -- 系统 -----------------------------------------------------------
    @app.get("/api/health")
    def health():  # noqa: ANN202
        return {"status": "ok", "version": settings.VERSION}

    @app.get("/api/v1/system/init-status")
    def init_status():  # noqa: ANN202
        return {
            "initialized": _is_initialized(),
            "brand": settings.BRAND,
            "version": settings.VERSION,
            "channel": settings.CHANNEL,
            "repo": settings.REPO,
        }

    @app.post("/api/v1/setup")
    def setup(payload: dict[str, Any]):  # noqa: ANN202
        if _is_initialized():
            raise HTTPException(status_code=409, detail="系统已初始化")
        username = str(payload.get("username") or "").strip()
        password = str(payload.get("password") or "")
        if len(username) < 3:
            raise ValueError("用户名至少 3 个字符")
        if len(password) < 8:
            raise ValueError("密码至少 8 个字符")
        repo.set_settings(
            {
                "admin_username": username,
                "admin_password": security.hash_password(password),
                "initialized": "1",
            }
        )
        repo.add_event("system", messages.ev("系统初始化完成"), f"已初始化 / 管理员 {username}")
        response = JSONResponse({"ok": True})
        _attach_session(response, username)
        return response

    # -- 登录 -----------------------------------------------------------
    def _parse_recovery_hashes(raw: str) -> list[str]:
        try:
            data = json.loads(raw or "[]")
            return [str(x) for x in data if str(x)] if isinstance(data, list) else []
        except Exception:
            return []

    def _fire_login_alert(config: dict[str, str], title: str, detail: str, level: str = "warning") -> None:
        event_id = repo.add_event("system", title, detail, level=level)
        if config.get("notify_on_login", "1") != "1":
            return
        if not notify.enabled_channels(config):
            return
        icon = "🔐" if level == "info" else "⚠️"
        notify_title = f"CDT {title}"
        text = f"{icon} {notify_title}\n{detail}"
        html = f"<b>{icon} {notify_title}</b>\n{detail}"
        msg = notify.Message(kind="security", title=notify_title, html=html, text=text)

        def _send() -> None:
            try:
                results = notify.send_all(config, msg)
                notify.note_notify(event_id, results)
            except Exception:  # noqa: BLE001
                log.exception("发送登录安全通知失败")

        threading.Thread(target=_send, daemon=True, name="login-alert").start()

    @app.post("/api/v1/auth/login")
    def login(request: Request, payload: dict[str, Any]):  # noqa: ANN202
        keys = _client_keys(request)
        client_ip = keys[-1]
        if _rate_limited(keys):
            raise HTTPException(status_code=429, detail="尝试过于频繁，请 5 分钟后再试")

        username = str(payload.get("username") or "").strip()
        password = str(payload.get("password") or "")
        totp_input = str(payload.get("totp_code") or "").strip()
        config = repo.get_settings()
        stored_user = config.get("admin_username") or ""
        stored_hash = config.get("admin_password") or ""

        if username != stored_user or not security.verify_password(password, stored_hash):
            _record_failure(keys)
            with _login_lock:
                fail_count = len(_login_failures.get(client_ip, []))
            if fail_count in (3, LOGIN_MAX_FAILURES):
                try:
                    _fire_login_alert(
                        config,
                        messages.ev("登录异常警告"),
                        f"来源 IP {client_ip} 连续登录失败 {fail_count} 次（尝试账号：{username or '空'}）",
                        level="warning",
                    )
                except Exception:  # noqa: BLE001
                    log.exception("记录登录异常告警失败")
            raise HTTPException(status_code=401, detail="用户名或密码不正确")

        used_recovery = False
        if config.get("totp_enabled") == "1":
            if not totp_input:
                return JSONResponse({"ok": False, "require_2fa": True})
            secret = config.get("totp_secret") or ""
            if not security.verify_totp(secret, totp_input):
                hashes = _parse_recovery_hashes(config.get("totp_recovery_codes") or "[]")
                matched, remaining = security.consume_recovery_code(totp_input, hashes)
                if not matched:
                    _record_failure(keys)
                    raise HTTPException(status_code=401, detail="二步验证码或恢复码不正确")
                used_recovery = True
                repo.set_settings({"totp_recovery_codes": json.dumps(remaining)})

        _reset_failures(keys)
        prev_ip = str(config.get("last_login_ip") or "").strip()
        if client_ip and client_ip != "unknown" and client_ip != prev_ip:
            repo.set_settings({"last_login_ip": client_ip})
            if prev_ip:
                _fire_login_alert(
                    config,
                    messages.ev("新 IP 登录提醒"),
                    f"管理员 {username} 从新 IP {client_ip} 登录（上次 IP：{prev_ip}）",
                    level="info",
                )
        if used_recovery:
            _fire_login_alert(
                config,
                messages.ev("二步验证恢复码已使用"),
                f"管理员 {username} 从 {client_ip} 使用一次性恢复码完成登录",
                level="warning",
            )

        response = JSONResponse({"ok": True, "username": username})
        _attach_session(response, username)
        return response

    @app.post("/api/v1/auth/2fa/setup")
    def setup_2fa(request: Request, user: str = Depends(require_admin)):  # noqa: ANN202
        require_csrf(request)
        secret = security.generate_totp_secret()
        uri = security.totp_uri(secret, user, settings.BRAND)
        return {"secret": secret, "uri": uri}

    @app.post("/api/v1/auth/2fa/enable")
    def enable_2fa(request: Request, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202
        require_csrf(request)
        password = str(payload.get("password") or "")
        secret = "".join(str(payload.get("secret") or "").strip().upper().split())
        code = str(payload.get("code") or "").strip()
        stored_hash = repo.get_setting("admin_password")
        if not security.verify_password(password, stored_hash):
            raise HTTPException(status_code=401, detail="当前登录密码不正确")
        if len(secret) < 16:
            raise ValueError("密钥无效，请重新生成")
        if not security.verify_totp(secret, code):
            raise ValueError("6 位动态验证码不正确，请确认验证器时间同步后重试")
        recovery_codes = security.generate_recovery_codes(8)
        hashed = [security.hash_recovery_code(c) for c in recovery_codes]
        repo.set_settings(
            {
                "totp_enabled": "1",
                "totp_secret": secret,
                "totp_recovery_codes": json.dumps(hashed),
            }
        )
        _fire_login_alert(
            repo.get_settings(),
            messages.ev("已开启二步验证"),
            f"管理员 {user} 已启用 TOTP 登录保护",
            level="info",
        )
        return {"ok": True, "recovery_codes": recovery_codes}

    @app.post("/api/v1/auth/2fa/disable")
    def disable_2fa(request: Request, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202
        require_csrf(request)
        password = str(payload.get("password") or "")
        code = str(payload.get("code") or "").strip()
        config = repo.get_settings()
        if not security.verify_password(password, config.get("admin_password") or ""):
            raise HTTPException(status_code=401, detail="当前登录密码不正确")
        if config.get("totp_enabled") == "1":
            secret = config.get("totp_secret") or ""
            ok = security.verify_totp(secret, code)
            if not ok:
                hashes = _parse_recovery_hashes(config.get("totp_recovery_codes") or "[]")
                ok, _ = security.consume_recovery_code(code, hashes)
            if not ok:
                raise ValueError("请提供正确的 6 位验证码或恢复码以关闭二步验证")
        repo.set_settings(
            {
                "totp_enabled": "0",
                "totp_secret": "",
                "totp_recovery_codes": "[]",
            }
        )
        _fire_login_alert(
            config,
            messages.ev("已关闭二步验证"),
            f"管理员 {user} 已停用 TOTP 登录保护",
            level="warning",
        )
        return {"ok": True}

    # -- 加密备份与恢复 -------------------------------------------------
    @app.post("/api/v1/backup/export")
    def export_backup(request: Request, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202
        require_csrf(request)
        passphrase = str(payload.get("passphrase") or "")
        envelope, summary = backup.export_encrypted(passphrase)
        ts_str = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        filename = f"cdt-backup-{ts_str}.cdtbackup.json"
        c = summary["counts"]
        repo.add_event(
            "system",
            messages.ev("配置已导出加密备份"),
            f"管理员 {user} 导出：{c['servers']} 台实例、{c['shift_groups']} 换班组、{c['balance_groups']} 均衡组、{c['dns_records']} 条 DNS",
        )
        return {"ok": True, "filename": filename, "summary": summary, "backup": envelope}

    @app.post("/api/v1/backup/preview")
    def preview_backup(request: Request, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        passphrase = str(payload.get("passphrase") or "")
        content = payload.get("content")
        summary = backup.preview_encrypted(content, passphrase)
        return {"ok": True, "summary": summary}

    @app.post("/api/v1/backup/restore")
    def restore_backup(request: Request, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202
        require_csrf(request)
        passphrase = str(payload.get("passphrase") or "")
        content = payload.get("content")
        summary = backup.restore_encrypted(content, passphrase)
        c = summary["counts"]
        repo.add_event(
            "system",
            messages.ev("已从加密备份恢复配置"),
            f"管理员 {user} 恢复：{c['servers']} 台实例、{c['shift_groups']} 换班组、{c['balance_groups']} 均衡组、{c['dns_records']} 条 DNS",
        )
        return {"ok": True, "summary": summary}

    @app.post("/api/v1/auth/logout")
    def logout(request: Request, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        # 把这张票据拉黑到它自己过期为止：只删 cookie 的话，票据在有效期内
        # 依然能用（复制出来的副本照样放行）。只吊销当前这张，别把手机/平板
        # 上的登录一起踢掉 —— 那是改密码才该发生的事。
        token = request.cookies.get(settings.SESSION_COOKIE, "")
        repo.revoke_session(
            security.session_id(token), int(time.time()) + settings.SESSION_TTL_SECONDS
        )
        response = JSONResponse({"ok": True})
        response.delete_cookie(settings.SESSION_COOKIE, path="/")
        response.delete_cookie(settings.CSRF_COOKIE, path="/")
        return response

    @app.get("/api/v1/auth/me")
    def me(user: str = Depends(require_admin)):  # noqa: ANN202
        return {"username": user}

    # -- 总览 -----------------------------------------------------------
    @app.get("/api/v1/overview")
    def overview(user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        config = repo.get_settings()
        tz = _timezone(config.get("timezone") or "Asia/Shanghai")
        now = dt.datetime.now(tz)
        channels = notify.enabled_channels(config)
        keepalives = repo.list_keepalives()
        managed = _managed_map()
        books = dns.record_books()
        # 卡片上的域名框：本机自己绑的 + 它所在换班组「当班时」的域名
        cards = dns.books_for_cards(now.timestamp(), books)
        eip_states = eip.summaries()

        return {
            "now": now.isoformat(),
            "now_ts": int(now.timestamp()),
            # 界面上的日期 / 时刻一律以这里为准，前端不再用 new Date() 自己算：
            # 用户可能在国外用浏览器打开，浏览器时区和排班时区差几个小时甚至一天，
            # 自己算就会出现「排班表说今天换班、页面说还没到」这种自相矛盾。
            "now_label": now.strftime("%Y-%m-%d %H:%M"),
            "today": now.date().isoformat(),
            "month_days": calendar.monthrange(now.year, now.month)[1],
            "timezone": config.get("timezone"),
            "version": settings.VERSION,
            "channel": settings.CHANNEL,
            "brand": settings.BRAND,
            "repo": settings.REPO,
            "servers": [
                server_summary(s, managed, cards, eip_states) for s in repo.list_servers()
            ],
            "keepalives": [
                {
                    **item,
                    # 与 /api/v1/keepalives 同一套判定。卡片要据此把窗口外的机器
                    # 显示成「休止时段」，少了这个字段，窗口外已停机的卡片还会
                    # 写着「保活运行中」，看着像机器挂了。
                    "in_window": keepalive_window(item, now)[0],
                    "dns_record": "、".join(books.get("servers", {}).get(int(item["server_id"]), [])),
                }
                for item in keepalives
            ],
            "groups": [
                _group_payload(g, config, now.timestamp(), managed, books)
                for g in repo.list_groups()
            ],
            # 流量均衡组：界面节奏与换班组一致（10 秒轮询一次概览），
            # 单独开接口会让两张页面的「当班」在不同时刻刷新
            "balances": balance.snapshot(),
            # DNS 页的全部数据：记录名 + 绑定目标 + 上次同步结果
            "dns": dns.snapshot(config, now.timestamp()),
            "notifications": {
                "channels": channels,
                "telegram": "telegram" in channels,
                "email": "email" in channels,
                "webhook": "webhook" in channels,
            },
            # 概览页的事件窗口，最近 20 条；要翻更早的走 /api/v1/events（可传 limit）
            "events": repo.list_events(limit=OVERVIEW_EVENT_LIMIT),
        }

    @app.post("/api/v1/reconcile")
    def reconcile(request: Request, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        results = engine.reconcile_all()
        if results is None:
            # 上一轮还没跑完（后台正忙）：这轮根本没执行，别让前端提示「已触发」。
            return {"results": [], "busy": True, "dns": []}
        # 流量均衡是另一套引擎，手动这轮也要过一遍：否则用户点了「立即对账」，
        # 均衡组还得等下一次定时巡检才动（间隔可到几十分钟），看起来像按钮没生效。
        # 单独 try 住：均衡出错不能把换班结果和下面的 DNS 对账一起挡掉。
        try:
            balance.reconcile_all(repo.get_settings())
        except Exception:  # noqa: BLE001
            log.exception("手动对账时流量均衡失败")
        # 手动对账时顺手把 DNS 也过一遍，免得「点了立即对账但域名没跟上」
        return {"results": results, "busy": False, "dns": dns.reconcile(repo.get_settings())}

    # -- 服务器 ---------------------------------------------------------
    @app.get("/api/v1/servers")
    def servers(user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        managed = _managed_map()
        # 与 overview 一致：换班组绑定的域名只挂在「此刻当班」那台的卡片上
        cards = dns.books_for_cards()
        eip_states = eip.summaries()
        return {"items": [server_summary(s, managed, cards, eip_states) for s in repo.list_servers()]}

    @app.post("/api/v1/servers")
    @_eip_guard
    def save_server(request: Request, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        server_id = int(payload.get("id") or 0)
        if server_id in eip.pending_ids():
            # 换 IP 期间改这三项会让任务认不出实例，直接拒绝，其余字段照常可改
            current = repo.get_server(server_id) or {}
            access_key_id = str(payload.get("access_key_id") or "").strip() or current.get("access_key_id")
            if access_key_id != current.get("access_key_id") or any(
                str(payload.get(key) or "").strip() != current.get(key) for key in ("instance_id", "region_id")
            ):
                raise HTTPException(
                    status_code=409, detail="公网 IP 操作收尾前不能修改 AccessKey ID、实例 ID 或地域",
                )
        return {"id": repo.upsert_server(payload)}

    @app.post("/api/v1/servers/reorder")
    def reorder_servers(request: Request, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        """手动排序：前端拖拽后把完整的有序 id 列表传回来持久化。"""
        require_csrf(request)
        ids = payload.get("ids")
        if not isinstance(ids, list) or not ids:
            raise HTTPException(status_code=400, detail="ids 必须是非空的有序数组")
        try:
            ordered = [int(i) for i in ids]
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="ids 里的元素必须是数字") from None
        repo.reorder_servers(ordered)
        return {"ok": True}

    @app.delete("/api/v1/servers/{server_id}")
    def remove_server(request: Request, server_id: int, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        repo.delete_server(server_id)
        # 限速缓存是内存字典，实例删了不 pop 就永远留着（每台几十字节，无界增长）
        _probe_last_report.pop(server_id, None)
        return {"ok": True}

    @app.post("/api/v1/servers/{server_id}/refresh")
    @_eip_guard
    def refresh_server(request: Request, server_id: int, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        _check_eip_server(server_id, include_cleanup=True)
        return engine.refresh(server_id)

    @app.post("/api/v1/servers/{server_id}/billing")
    def refresh_billing(request: Request, server_id: int, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        snapshot = billing.refresh_server(server_id, force=True)
        if snapshot is None:
            raise HTTPException(status_code=400, detail="费用查询已关闭，或服务器不存在")
        if snapshot.get("error") and snapshot.get("monthly_cost") is None:
            # 两个接口都失败才算这次刷新失败，让前端把原因吐出来
            raise HTTPException(status_code=502, detail=snapshot["error"])
        return snapshot

    @app.post("/api/v1/servers/{server_id}/actions/{action}")
    @_eip_guard
    def server_action(request: Request, server_id: int, action: str, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        _check_eip_server(server_id)
        return engine.manual_action(server_id, action)

    @app.get("/api/v1/servers/{server_id}/samples")
    def server_samples(server_id: int, hours: int = 72, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        return {"items": repo.list_samples(server_id, max(1, min(hours, 720)))}

    # -- 更换 IP -------------------------------------------------------
    # 预览只打一次阿里云接口、自己吞超时，所以永远 200：前端据 problem 字段提示重试，
    # 不再靠 HTTP 502 报错（经 Cloudflare 隧道时 502 会让弹窗整个失败）。
    @app.get("/api/v1/servers/{server_id}/replace-eip")
    def eip_status(server_id: int, event_id: int = 0, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        return {"operation": eip.status(server_id, event_id)}

    @app.get("/api/v1/servers/{server_id}/replace-eip/preview")
    @_eip_guard
    def eip_preview(server_id: int, force: int = 0, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        # force=1 用于「重新查询」：绕过 60 秒缓存，直接打一次阿里云
        return eip.preview(server_id, force=bool(force))

    @app.post("/api/v1/servers/{server_id}/replace-eip", status_code=202)
    def replace_eip(request: Request, server_id: int, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        return {"operation": eip.enqueue(
            server_id, str(payload.get("request_id") or ""), str(payload.get("expected_ip") or ""),
            str(payload.get("confirmation") or ""), keep_old=bool(payload.get("keep_old")),
        )}

    @app.post("/api/v1/servers/{server_id}/replace-eip/rollback", status_code=202)
    def rollback_eip(request: Request, server_id: int, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        """把旧 IP 绑回去、新 IP 释放掉（只对「保留旧 IP」的换法有效）。"""
        require_csrf(request)
        return {"operation": eip.request_rollback(server_id)}

    @app.post("/api/v1/servers/{server_id}/replace-eip/release-old", status_code=202)
    def release_old_eip(request: Request, server_id: int, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        """释放「保留下来」的旧 IP，结束这次更换。"""
        require_csrf(request)
        return {"operation": eip.request_release_old(server_id)}

    # -- 流量探针（vnstat，可选） ----------------------------------------
    # 这一组是**可选高级项**：不生成令牌的实例 probe_last_at 恒为 0，
    # 巡检里 probe.current() 直接返回 None，判定值就是纯 API 值。
    @app.post("/api/v1/servers/{server_id}/probe-token")
    def create_probe_token(request: Request, server_id: int, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        server = repo.get_server(server_id)
        if server is None:
            raise HTTPException(status_code=404, detail="实例不存在")
        raw, hashed = probe.make_token()
        repo.set_probe_token(server_id, hashed, raw)
        # 明文入库：安装命令要能随时重新复制（重装系统、换机器都不用重置令牌）。
        return {
            "token": raw,
            "command": _probe_command(request, raw),
            "uninstall_command": _probe_command(request, raw, uninstall=True),
            "net_mode": probe.normalize_net_mode(server.get("net_mode")),
        }

    @app.get("/api/v1/servers/{server_id}/probe-command")
    def probe_command(request: Request, server_id: int, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        """重新取安装 / 卸载命令。命令里的面板地址跟当前反代设置走，所以要现算。"""
        server = repo.get_server(server_id)
        if server is None:
            raise HTTPException(status_code=404, detail="实例不存在")
        token = str(server.get("probe_token") or "")
        if not token:
            # 老库升上来只有哈希、没有明文：只能重置令牌，界面上直说。
            return {"enabled": False, "install": "", "uninstall": "", "token_missing": True}
        return {
            "enabled": True,
            "install": _probe_command(request, token),
            "uninstall": _probe_command(request, token, uninstall=True),
            "interval": PROBE_REPORT_INTERVAL,
            "token_missing": False,
        }

    @app.delete("/api/v1/servers/{server_id}/probe-token")
    def remove_probe_token(request: Request, server_id: int, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        """停用探针：令牌、读数、时间戳一起清，判定立刻回退纯 API。"""
        require_csrf(request)
        if repo.get_server(server_id) is None:
            raise HTTPException(status_code=404, detail="实例不存在")
        repo.clear_probe(server_id)
        # 限速缓存也要清：同一台机器重新启用探针时读数往往和停用前一样，
        # 不清就会因为「签名没变」被跳过一轮
        _probe_last_report.pop(server_id, None)
        return {"ok": True}

    @app.post("/api/v1/servers/{server_id}/net-mode")
    def set_net_mode(request: Request, server_id: int, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        if repo.get_server(server_id) is None:
            raise HTTPException(status_code=404, detail="实例不存在")
        mode = probe.normalize_net_mode(payload.get("net_mode"))
        repo.set_net_mode(server_id, mode)
        return {"ok": True, "net_mode": mode}

    @app.get("/api/v1/probe/config")
    def probe_config(request: Request):  # noqa: ANN202
        """探针启动时拉一次：确认实例、池、配额、口径。

        走独立令牌鉴权，不走登录态 —— 脚本在别人的 VPS 上，没有 cookie。
        """
        server = _probe_auth(request)
        region = str(server.get("region_id") or "")
        # 官方接口最近一次读到的值，给安装脚本的「流量修正」交互当参考。
        # 原样给出、不四舍五入：接口给几位小数就显示几位。同时给一份字符串
        # （repr 是最短可回读表示），脚本直接打印它，免得 jq 重新格式化数字
        # 冒出 8.1553981230000001 这种尾巴。注意这是**本池合计**（同池各地域
        # 相加），单机单地域时才等于本机用量，脚本里要写清楚口径。
        api_gb = server.get("traffic_api_gb")
        api_gb = None if api_gb is None else float(api_gb)
        return {
            "ok": True,
            "server_id": int(server["id"]),
            "label": str(server.get("label") or ""),
            "region_id": region,
            "pool": aliyun.pool_of(region),
            "quota_gb": float(server.get("quota_gb") or 0),
            "threshold_gb": float(server.get("threshold_gb") or 0),
            "net_mode": probe.normalize_net_mode(server.get("net_mode")),
            "net_mode_label": probe.MODE_LABELS[
                probe.normalize_net_mode(server.get("net_mode"))
            ],
            "month": probe.cdt_month(),
            "interval": PROBE_REPORT_INTERVAL,
            "api_gb": api_gb,
            "api_gb_text": "" if api_gb is None else repr(api_gb),
            "api_at": int(server.get("traffic_checked_at") or 0),
        }

    @app.post("/api/v1/probe/report")
    def probe_report(request: Request, payload: dict[str, Any]):  # noqa: ANN202
        server = _probe_auth(request)
        server_id = int(server["id"])
        now = time.time()
        # 限速而不是报错：脚本遇到 4xx 会以为配置错了，可能触发它自己的重试，
        # 结果越限越凶。这里直接 200 跳过，脚本照常等下个周期。
        try:
            report = probe.parse_report(payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        signature = (
            int(report["rx"]),
            int(report["tx"]),
            round(float(report.get("offset_gb") or 0), 3),
        )
        with _probe_lock:
            last = _probe_last_report.get(server_id)
            throttled = (
                last is not None and last[1] == signature and now - last[0] < PROBE_MIN_GAP
            )
            if not throttled:
                _probe_last_report[server_id] = (now, signature)
        result = probe.apply(server, report, now, persist=not throttled)
        if throttled:
            # 只是省掉一次重复写库，回执照给真实读数。
            result["throttled"] = True
        return result

    @app.post("/api/v1/probe/uninstall")
    def probe_uninstall(request: Request):  # noqa: ANN202
        """卸载脚本回调：清掉这台实例的令牌、读数与时间戳。

        脚本在自己那台机器上删账本时顺手调一次，面板这边就不用再让人回来点
        「停用探针」。令牌一起清，卸载之后旧令牌立刻失效。
        """
        server = _probe_auth(request)
        sid = int(server["id"])
        repo.clear_probe(sid)
        _probe_last_report.pop(sid, None)
        log.info("探针已卸载，面板记录已清除：server=%s", server.get("id"))
        return {"ok": True}

    @app.get("/api/v1/probe/install.sh")
    def probe_install_script(request: Request):  # noqa: ANN202
        """下发一键脚本，令牌与面板地址在服务端就地注入。

        令牌放在请求头里而不是 URL 查询串：反代的 access log 默认记 URL，
        记 header 的很少。命令本身还是会留在用户的 shell history 里，
        界面上要提醒一句。
        """
        _probe_auth(request)
        path = PROBE_SCRIPT
        if not path.is_file():
            raise HTTPException(status_code=500, detail="安装脚本缺失，请重新构建镜像")
        body = path.read_text(encoding="utf-8")
        body = body.replace("__CDT_BASE__", _probe_base(request))
        body = body.replace("__CDT_TOKEN__", _probe_token(request))
        body = body.replace("__CDT_VERSION__", settings.VERSION)
        return PlainTextResponse(
            body,
            media_type="text/x-shellscript; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )


    # -- 单机保活 -------------------------------------------------------
    @app.get("/api/v1/keepalives")
    def keepalives(user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        # in_window 给界面用：窗口外机器是停着的，卡片还写「保活运行中」会让人
        # 以为它该在跑。按后端时区算，和巡检用的是同一条判定。
        config = repo.get_settings()
        now = dt.datetime.now(_timezone(config.get("timezone") or "Asia/Shanghai"))
        items = repo.list_keepalives()
        for item in items:
            in_window, _ = keepalive_window(item, now)
            item["in_window"] = in_window
        return {"items": items}

    @app.post("/api/v1/keepalives")
    def add_keepalive(request: Request, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        server_id = int(payload.get("server_id") or 0)
        if not server_id:
            raise ValueError("请选择服务器")
        # 三选一：已在换班组 / 均衡组里的机器不能再加单机保活。
        # 反方向（换班组、均衡组入组时）各自也有 ensure_free，这里补齐才闭环。
        owners.ensure_free([server_id], owners.KEEPALIVE, labels=_server_labels())
        start_time, end_time, start_day, end_day = _keepalive_window(payload)
        return {
            "id": repo.add_keepalive(
                server_id,
                bool(payload.get("enabled", True)),
                start_time=start_time,
                end_time=end_time,
                start_day=start_day,
                end_day=end_day,
            )
        }

    @app.post("/api/v1/keepalives/{keepalive_id}")
    def update_keepalive(request: Request, keepalive_id: int, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        if repo.get_keepalive(keepalive_id) is None:
            raise ValueError("保活任务不存在")
        start_time, end_time, start_day, end_day = _keepalive_window(payload)
        repo.update_keepalive(
            keepalive_id,
            enabled=bool(payload.get("enabled", True)),
            start_time=start_time,
            end_time=end_time,
            start_day=start_day,
            end_day=end_day,
        )
        # 改了窗口**不清** keepalive_rest：留着它，下一轮巡检看到「已在窗口内」会走
        # _keepalive_resume_note（安静的窗口恢复）。清掉的话会落到「Stopped 就拉起」，
        # 被当成抢占恢复，推一条「实例疑被抢占」——那只是用户刚调了时间。
        # 再打一个 resume_pending 兜住「rest 本来就不存在」的情况（窗口外没停过机）：
        # 首次拉起同样按窗口恢复处理；实例已是 Running 时巡检会立刻把它清掉。
        item = repo.get_keepalive(keepalive_id) or {}
        server_id = int(item.get("server_id") or 0)
        if server_id:
            repo.set_flag(f"keepalive_resume_pending:{server_id}")
        return {"ok": True}

    @app.post("/api/v1/keepalives/{keepalive_id}/toggle")
    @_eip_guard
    def toggle_keepalive(request: Request, keepalive_id: int, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        item = repo.get_keepalive(keepalive_id)
        if item is None:
            raise HTTPException(status_code=404, detail="保活配置不存在")
        _check_eip_server(int(item["server_id"]))
        repo.set_keepalive_enabled(keepalive_id, bool(payload.get("enabled", True)))
        return {"ok": True}

    @app.delete("/api/v1/keepalives/{keepalive_id}")
    @_eip_guard
    def remove_keepalive(request: Request, keepalive_id: int, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        _check_eip_server(int((repo.get_keepalive(keepalive_id) or {}).get("server_id") or 0))
        repo.delete_keepalive(keepalive_id)
        return {"ok": True}

    # -- 换班组 ---------------------------------------------------------
    @app.get("/api/v1/groups")
    def groups(user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        config = repo.get_settings()
        now_ts = dt.datetime.now(_timezone(config.get("timezone") or "Asia/Shanghai")).timestamp()
        books = dns.record_books()
        return {
            "items": [_group_payload(g, config, now_ts, None, books) for g in repo.list_groups()]
        }

    @app.post("/api/v1/groups")
    def save_group(request: Request, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        # 一月一轮按天排，没有小时边界，时刻表校验（盖满一天）不适用
        if str(payload.get("cycle") or "day") != "month":
            _validate_group_timetable(payload)
        group_id = int(payload.get("id") or 0)
        member_ids = [
            int(item.get("server_id") or 0)
            for item in payload.get("members") or []
            if int(item.get("server_id") or 0)
        ]
        # 一台实例只能归一个流程：已在保活或均衡组里的机器不许再进换班组
        owners.ensure_free(member_ids, owners.SHIFT, group_id, _server_labels())
        _check_ddns(dns.TARGET_GROUP, group_id, payload.get("ddns_record"))
        is_new = not group_id
        group_id = repo.upsert_group(payload)
        _bind_ddns(dns.TARGET_GROUP, group_id, payload.get("ddns_record"))
        if not is_new:
            return {"id": group_id}
        # 新建后立刻按排班表对一次组员状态：该当班的开机、该休班的节省停机，
        # 全部到位再同步 DDNS。失败不影响组本身已经存好，只把原因带回去。
        try:
            result = engine.bootstrap_group(group_id)
        except Exception as exc:  # noqa: BLE001
            log.exception("新建换班组后校正组员状态失败")
            result = {"error": str(exc)}
        return {"id": group_id, "bootstrap": result}

    @app.delete("/api/v1/groups/{group_id}")
    def remove_group(request: Request, group_id: int, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        # 解散只删配置：组员保持当前状态回到闲散手动，不给实例下发任何启停指令
        if repo.get_group(group_id) is None:
            raise HTTPException(status_code=404, detail="换班组不存在")
        return engine.dissolve_group(group_id)

    @app.post("/api/v1/groups/{group_id}/switch")
    @_eip_guard
    def switch_group(request: Request, group_id: int, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        _check_eip_group(repo.get_group(group_id))
        return {"result": engine.manual_switch(group_id)}

    # -- 流量均衡组 -----------------------------------------------------
    @app.get("/api/v1/balances")
    def balances(user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        return {"items": balance.snapshot()}

    @app.post("/api/v1/balances")
    def save_balance(request: Request, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        group_id = int(payload.get("id") or 0)
        member_ids = [
            int(item.get("server_id") or 0)
            for item in payload.get("members") or []
            if int(item.get("server_id") or 0)
        ]
        owners.ensure_free(member_ids, owners.BALANCE, group_id, _server_labels())
        _check_ddns(dns.TARGET_BALANCE, group_id, payload.get("ddns_record"))
        is_new = not group_id
        group_id = repo.upsert_balance_group(payload)
        _bind_ddns(dns.TARGET_BALANCE, group_id, payload.get("ddns_record"))
        result: dict[str, Any] = {}
        if is_new:
            # 新建后立刻指一次：选流量最少的，在跑就直接切换，没跑就等它开机
            try:
                result = balance.bootstrap_group(group_id)
            except Exception as exc:  # noqa: BLE001 - 组已经存好，不因首次指派失败丢配置
                log.exception("新建均衡组后首次指派失败")
                result = {"error": str(exc)}
        return {"id": group_id, "bootstrap": result}

    @app.delete("/api/v1/balances/{group_id}")
    def remove_balance(request: Request, group_id: int, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        if repo.get_balance_group(group_id) is None:
            raise HTTPException(status_code=404, detail="均衡组不存在")
        return balance.dissolve_group(group_id)

    @app.post("/api/v1/balances/{group_id}/switch")
    @_eip_guard
    def switch_balance(request: Request, group_id: int, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        _check_eip_group(repo.get_balance_group(group_id))
        return {"result": balance.manual_switch(group_id)}

    @app.get("/api/v1/dns/options")
    def dns_options(
        kind: str = "",
        target_id: int = 0,
        user: str = Depends(require_admin),  # noqa: ANN001, ARG001
    ):
        """组设置下拉：还没被占用的记录 + 本组自己已绑的那条。"""
        items: list[str] = []
        for row in repo.list_dns_records():
            owner = str(row.get("target_kind") or "")
            if not owner or (owner == kind and int(row.get("target_id") or 0) == int(target_id)):
                items.append(str(row["record"]))
        return {"items": items}

    # -- DNS -----------------------------------------------------------
    @app.get("/api/v1/dns")
    def get_dns(user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        return dns.snapshot(repo.get_settings())

    @app.post("/api/v1/dns/reorder")
    def reorder_dns(request: Request, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        """手动排序：前端拖拽后把完整的有序记录名列表传回来持久化。"""
        require_csrf(request)
        records = payload.get("records")
        if not isinstance(records, list) or not records:
            raise HTTPException(status_code=400, detail="records 必须是非空的有序数组")
        if not all(isinstance(item, str) for item in records):
            raise HTTPException(status_code=400, detail="records 里的元素必须是记录名")
        repo.reorder_dns_records(records)
        return {"ok": True}

    @app.post("/api/v1/dns/records")
    def add_dns_record(request: Request, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        name = dns.add_record(str(payload.get("record") or ""), repo.get_settings())
        repo.add_event(
            "dns", messages.ev("DNS 记录已添加", messages.obj_server(name)), f"已添加 / {name}"
        )
        return {"record": name}

    @app.delete("/api/v1/dns/records/{record}")
    def remove_dns_record(request: Request, record: str, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        row = repo.get_dns_record(record)
        if row is None:
            raise HTTPException(status_code=404, detail="记录不存在")
        dns.remove_record(record, repo.get_settings())
        repo.add_event(
            "dns", messages.ev("DNS 记录已删除", messages.obj_server(record)),
            f"已删除 / {record}（绑定已一并解除）" if row.get("target_kind") else f"已删除 / {record}",
        )
        return {"ok": True}

    @app.post("/api/v1/dns/records/{record}/bind")
    def bind_dns(request: Request, record: str, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        kind = str(payload.get("kind") or "")
        target_id = int(payload.get("id") or 0)
        if kind and not target_id:
            raise ValueError("请选择绑定目标")
        _check_eip_dns(None, kind, target_id)
        config = repo.get_settings()
        dns.sync_registry(config)
        # 绑定完立刻同步一次：用户刚把域名指过去，不该等下一轮巡检才生效
        return dns.bind(record, kind, target_id, config)

    @app.post("/api/v1/dns/records/{record}/sync")
    def sync_dns(request: Request, record: str, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        _check_eip_dns(repo.get_dns_record(record))
        config = repo.get_settings()
        if config.get("ddns_enabled") != "1":
            raise HTTPException(status_code=400, detail="DDNS 未启用，请先在设置里打开")
        result = dns.sync_record(record, config, force=True)
        return {"record": record, "status": result.status, "detail": result.detail, "ip": result.ip}

    @app.post("/api/v1/dns/sync")
    def sync_all_dns(request: Request, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        config = repo.get_settings()
        if config.get("ddns_enabled") != "1":
            raise HTTPException(status_code=400, detail="DDNS 未启用，请先在设置里打开")
        return {"items": dns.reconcile(config, force=True)}

    # -- 设置 -----------------------------------------------------------
    @app.get("/api/v1/settings")
    def get_settings(user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        config = repo.get_settings()
        return {
            "admin_username": config.get("admin_username") or "",
            # 外观：light / dark / system，实测值存在 settings 表里。
            # 未配置（老版本升级上来的库）默认「跟随系统」，不再写死浅色
            "theme": config.get("theme") or "system",
            # 皮肤：classic（绿色沉浸）/ glass（蓝色玻璃）。未配置默认 classic，
            # 老版本升级上来的库不会突然变成另一套 UI
            "skin": config.get("skin") or "classic",
            # 隐私打码：实例 ID / IP / 域名以 * 脱敏，默认关闭
            "privacy_mask": config.get("privacy_mask") == "1",
            "timezone": config.get("timezone"),
            "traffic_threshold_pct": config.get("traffic_threshold_pct"),
            "reconcile_interval": config.get("reconcile_interval"),
            "reconcile_offset": config.get("reconcile_offset") or "0",
            # 空串 = 按请求头推断。反代挂子路径时填上完整地址，否则探针命令会少一段前缀。
            "public_url": config.get("public_url") or "",
            "billing_enabled": config.get("billing_enabled", "1") == "1",
            "billing_interval": config.get("billing_interval") or "600",
            "daily_report_enabled": config.get("daily_report_enabled") == "1",
            "daily_report_time": config.get("daily_report_time"),
            "notify_on_shift": config.get("notify_on_shift") == "1",
            "notify_on_balance": config.get("notify_on_balance") == "1",
            "notify_on_balance_error": config.get("notify_on_balance_error") == "1",
            "notify_on_failover": config.get("notify_on_failover") == "1",
            "notify_on_recovery": config.get("notify_on_recovery") == "1",
            "notify_on_breaker": config.get("notify_on_breaker") == "1",
            "notify_on_limit_stop": config.get("notify_on_limit_stop") == "1",
            "notify_on_error": config.get("notify_on_error") == "1",
            "notify_on_keepalive": config.get("notify_on_keepalive") == "1",
            "notify_on_login": config.get("notify_on_login", "1") == "1",
            "totp_enabled": config.get("totp_enabled") == "1",
            "totp_recovery_remaining": len(_parse_recovery_hashes(config.get("totp_recovery_codes") or "[]")),
            "last_login_ip": config.get("last_login_ip") or "",
            "ddns": {
                "enabled": config.get("ddns_enabled") == "1",
                "provider": config.get("ddns_provider") or "cloudflare",
                "cf_auth_mode": config.get("ddns_cf_auth_mode") or "token",
                "cf_token_configured": bool(config.get("ddns_cf_token")),
                "cf_email": config.get("ddns_cf_email") or "",
                "cf_key_configured": bool(config.get("ddns_cf_key")),
                "zone_id": config.get("ddns_zone_id") or "",
                "record": ddns.default_record(config),
                "records": ddns.records(config),
                "ttl": config.get("ddns_ttl"),
                "proxied": config.get("ddns_proxied") == "1",
                "last_ip": config.get("ddns_last_ip") or "",
                "last_status": config.get("ddns_last_status") or "",
            },
            "telegram": {
                "enabled": config.get("notify_tg_enabled") == "1",
                "token_configured": bool(config.get("notify_tg_token")),
                "chat_id": config.get("notify_tg_chat_id") or "",
                "proxy": config.get("notify_tg_proxy") or "",
            },
            "email": {
                "enabled": config.get("notify_mail_enabled") == "1",
                "host": config.get("notify_mail_host") or "",
                "port": config.get("notify_mail_port"),
                "security": config.get("notify_mail_security") or "ssl",
                "username": config.get("notify_mail_username") or "",
                "password_configured": bool(config.get("notify_mail_password")),
                "to": config.get("notify_mail_to") or "",
            },
            "webhook": {
                "enabled": config.get("notify_wh_enabled") == "1",
                "url": config.get("notify_wh_url") or "",
                "method": config.get("notify_wh_method") or "POST",
                "headers_configured": bool(config.get("notify_wh_headers")),
                "body": config.get("notify_wh_body") or "",
            },
            "bark": {
                "enabled": config.get("notify_bark_enabled") == "1",
                "url": config.get("notify_bark_url") or "",
                "device_key_configured": bool(config.get("notify_bark_device_key")),
                "group": config.get("notify_bark_group") or "",
                "sound": config.get("notify_bark_sound") or "",
                "basic_username": config.get("notify_bark_basic_username") or "",
                "basic_password_configured": bool(config.get("notify_bark_basic_password")),
            },
            "channels": notify.enabled_channels(config),
            "sdk_ready": aliyun.sdk_ready(),
            "dry_run": settings.DRY_RUN,
            "repo": settings.REPO,
            "version": settings.VERSION,
            "channel": settings.CHANNEL,
        }

    @app.post("/api/v1/settings")
    def save_settings(request: Request, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        updates: dict[str, str] = {}

        def put_str(key: str, value: Any) -> None:
            if value is not None:
                updates[key] = str(value)

        def put_bool(key: str, value: Any) -> None:
            if value is not None:
                updates[key] = "1" if value else "0"

        put_str("timezone", payload.get("timezone"))
        # 外观：只有这三档。存进别的值会让前端 resolveTheme 落到默认浅色，
        # 设置页却显示成空 —— 在入口挡掉更诚实
        theme = payload.get("theme")
        if theme is not None:
            text = str(theme).strip()
            if text not in ("light", "dark", "system"):
                raise ValueError("外观只能是 light / dark / system")
            updates["theme"] = text
        skin = payload.get("skin")
        if skin is not None:
            text = str(skin).strip()
            if text not in ("classic", "glass"):
                raise ValueError("皮肤只能是 classic / glass")
            updates["skin"] = text
        put_bool("privacy_mask", payload.get("privacy_mask"))
        if payload.get("traffic_threshold_pct") is not None:
            percent = _as_int(payload["traffic_threshold_pct"], "流量阈值百分比")
            if not 50 <= percent <= 100:
                raise ValueError("流量阈值百分比应在 50–100 之间")
            updates["traffic_threshold_pct"] = str(percent)
        if payload.get("reconcile_interval") is not None:
            interval = _as_int(payload["reconcile_interval"], "同步间隔")
            if not 30 <= interval <= 3600:
                raise ValueError("同步间隔应在 30–3600 秒之间")
            updates["reconcile_interval"] = str(interval)
        if payload.get("reconcile_offset") is not None:
            offset = _as_int(payload["reconcile_offset"], "巡检起始秒")
            if not 0 <= offset <= 59:
                raise ValueError("巡检起始秒应在 0–59 之间")
            updates["reconcile_offset"] = str(offset)
        if payload.get("public_url") is not None:
            url = str(payload["public_url"]).strip().rstrip("/")
            if url:
                if not url.startswith(("http://", "https://")):
                    raise ValueError("对外访问地址要以 http:// 或 https:// 开头")
                # 只做格式校验，不做连通性检查：填错了顶多是探针命令连不上，
                # 不该因此拦住整张设置表单保存。
                if len(url) > 200:
                    raise ValueError("对外访问地址过长")
            updates["public_url"] = url

        put_bool("billing_enabled", payload.get("billing_enabled"))
        if payload.get("billing_interval") is not None:
            interval = _as_int(payload["billing_interval"], "费用查询间隔")
            if not 60 <= interval <= 86400:
                raise ValueError("费用查询间隔应在 60–86400 秒之间")
            updates["billing_interval"] = str(interval)

        put_bool("daily_report_enabled", payload.get("daily_report_enabled"))
        report_time = payload.get("daily_report_time")
        if report_time is not None:
            text = str(report_time).strip()
            if text:
                # 存进越界值（如 25:00）会让调度线程每轮 now.replace() 抛异常，
                # 日报从此再也不发 —— 这种值必须在入口挡掉。
                if not repo.is_hhmm(text):
                    raise ValueError("日报时间格式应为 HH:MM（00:00–23:59）")
                hour, minute = (int(part) for part in text.split(":"))
                text = f"{hour:02d}:{minute:02d}"
            updates["daily_report_time"] = text
        for key in (
            "notify_on_shift",
            "notify_on_balance",
            "notify_on_balance_error",
            "notify_on_failover",
            "notify_on_recovery",
            "notify_on_breaker",
            "notify_on_limit_stop",
            "notify_on_error",
            "notify_on_keepalive",
            "notify_on_login",
        ):
            put_bool(key, payload.get(key))

        ddns_payload = payload.get("ddns") or {}
        if ddns_payload:
            put_bool("ddns_enabled", ddns_payload.get("enabled"))
            put_str("ddns_provider", ddns_payload.get("provider"))
            put_str("ddns_cf_auth_mode", ddns_payload.get("cf_auth_mode"))
            put_str("ddns_cf_email", ddns_payload.get("cf_email"))
            put_str("ddns_zone_id", ddns_payload.get("zone_id"))
            records_payload = ddns_payload.get("records")
            if records_payload is not None:
                if not isinstance(records_payload, list):
                    raise ValueError("DDNS 记录名需要是列表")
                cleaned: list[str] = []
                seen: set[str] = set()
                for item in records_payload:
                    name = str(item or "").strip()
                    if not name or name.lower() in seen:
                        continue
                    # 和解析层用同一把尺子：不带点的值存进去，ddns.records() 会当它
                    # 不存在，界面显示「未配置」、DDNS 也静默不动，只在日志里留一句。
                    if not ddns.is_valid_record(name):
                        raise ValueError(
                            f"DDNS 记录名要是完整域名（至少一层点、不带空格）：{name}"
                        )
                    seen.add(name.lower())
                    cleaned.append(name)
                updates["ddns_records"] = json.dumps(cleaned, ensure_ascii=False)
                # 兼容单记录时代的字段：默认域名永远等于第一条
                updates["ddns_record"] = cleaned[0] if cleaned else ""
            else:
                put_str("ddns_record", ddns_payload.get("record"))
            put_str("ddns_ttl", ddns_payload.get("ttl"))
            put_bool("ddns_proxied", ddns_payload.get("proxied"))
            if ddns_payload.get("cf_token"):
                updates["ddns_cf_token"] = str(ddns_payload["cf_token"])
            if ddns_payload.get("cf_key"):
                updates["ddns_cf_key"] = str(ddns_payload["cf_key"])

        tg = payload.get("telegram") or {}
        if tg:
            put_bool("notify_tg_enabled", tg.get("enabled"))
            put_str("notify_tg_chat_id", tg.get("chat_id"))
            put_str("notify_tg_proxy", tg.get("proxy"))
            if tg.get("token"):
                updates["notify_tg_token"] = str(tg["token"])

        mail = payload.get("email") or {}
        if mail:
            put_bool("notify_mail_enabled", mail.get("enabled"))
            put_str("notify_mail_host", mail.get("host"))
            put_str("notify_mail_port", mail.get("port"))
            put_str("notify_mail_security", mail.get("security"))
            put_str("notify_mail_username", mail.get("username"))
            put_str("notify_mail_to", mail.get("to"))
            if mail.get("password"):
                updates["notify_mail_password"] = str(mail["password"])

        wh = payload.get("webhook") or {}
        if wh:
            put_bool("notify_wh_enabled", wh.get("enabled"))
            put_str("notify_wh_url", wh.get("url"))
            put_str("notify_wh_method", wh.get("method"))
            put_str("notify_wh_body", wh.get("body"))
            if wh.get("headers"):
                updates["notify_wh_headers"] = str(wh["headers"])

        bark = payload.get("bark") or {}
        if bark:
            put_bool("notify_bark_enabled", bark.get("enabled"))
            put_str("notify_bark_url", bark.get("url"))
            put_str("notify_bark_group", bark.get("group"))
            put_str("notify_bark_sound", bark.get("sound"))
            put_str("notify_bark_basic_username", bark.get("basic_username"))
            if bark.get("device_key"):
                updates["notify_bark_device_key"] = str(bark["device_key"])
            if bark.get("basic_password"):
                updates["notify_bark_basic_password"] = str(bark["basic_password"])

        bumped_epoch: int | None = None
        new_session_user: str | None = None
        new_username = str(payload.get("new_username") or "").strip()
        new_password = payload.get("new_password")

        # 改用户名 / 改密码都会让所有旧票据失效，别让别的浏览器继续挂着；
        # 当前浏览器在最后重新签一张新票据。
        if new_username:
            if len(new_username) < 3:
                raise ValueError("用户名至少 3 个字符")
            if new_username != repo.get_setting("admin_username"):
                updates["admin_username"] = new_username
                bumped_epoch = int(time.time())
                updates["session_epoch"] = str(bumped_epoch)
                new_session_user = new_username

        if new_password:
            if len(str(new_password)) < 8:
                raise ValueError("新密码至少 8 个字符")
            updates["admin_password"] = security.hash_password(str(new_password))
            bumped_epoch = int(time.time())
            updates["session_epoch"] = str(bumped_epoch)

        if updates:
            # 前端每次保存都会把整张表单发上来，直接按 updates 记事件会写成「等 33 项」。
            # 只把值真的变了的字段记进去，事件里才是本次操作做了什么。
            before = repo.get_settings()
            changed = [
                key
                for key, value in updates.items()
                if str(before.get(key, "")) != str(value) and key not in SETTING_LABELS_SKIP
            ]
            repo.set_settings(updates)
            if "ddns_records" in updates:
                # 记录名列表变了，把表里的行同步一遍（增的补上、删的连绑定一起清掉）
                dns.sync_registry(repo.get_settings())
            if changed:
                repo.add_event("system", messages.ev("配置已更新"), f"已保存 / {_setting_labels(changed)}")

        if bumped_epoch is not None:
            # 改用户名 / 改密码的这个浏览器要留住，给它发一张新票据；
            # 改了用户名就用新名字签，否则沿用票据里的 user
            response = JSONResponse({"ok": True, "username": new_session_user or user})
            _attach_session(response, new_session_user or user, bumped_epoch)
            return response
        return {"ok": True}

    # -- 测试 -----------------------------------------------------------
    @app.post("/api/v1/settings/test/{channel}")
    def test_channel(request: Request, channel: str, payload: dict[str, Any] | None = None, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        # 用前端此刻表单里的草稿来测，而不是已保存的旧配置：
        # 这样改完 token / 主机地址不用先保存就能直接点「测试」。
        config = _config_from_draft(payload or {})
        if channel == "ddns":
            result = ddns.test(config)
            return {
                "ok": result.status.startswith("✅"),
                "status": result.status,
                "detail": notify.safe_error(result.detail, config),
            }

        if channel not in ("telegram", "email", "webhook", "bark"):
            raise ValueError("未知渠道")
        message = notify.Message(
            kind="test",
            title="通知通道测试",
            html=f"✅ <b>{settings.BRAND} 通知测试</b>\n\n配置工作正常。\n⏰ {dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            text="通知通道测试：配置工作正常。",
        )
        try:
            notify.send(config, channel, message)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "detail": notify.safe_error(exc, config)}
        return {"ok": True, "detail": "已发送"}

    # -- 事件 -----------------------------------------------------------
    @app.get("/api/v1/events")
    def events(limit: int = 100, kind: str = "", level: str = "", user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        return {"items": repo.list_events(limit=max(1, min(limit, 500)), kind=kind, level=level)}


# --------------------------------------------------------------------------
# 会话 cookie
# --------------------------------------------------------------------------

def _attach_session(response: JSONResponse, username: str, epoch: int | None = None) -> None:
    token = security.issue_session(username, _session_epoch() if epoch is None else epoch)
    response.set_cookie(
        settings.SESSION_COOKIE,
        token,
        max_age=settings.SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        path="/",
    )
    response.set_cookie(
        settings.CSRF_COOKIE,
        security.new_csrf_token(),
        max_age=settings.SESSION_TTL_SECONDS,
        httponly=False,
        samesite="lax",
        path="/",
    )


# --------------------------------------------------------------------------
# 登录限速
# --------------------------------------------------------------------------

def _client_keys(request: Request) -> list[str]:
    """登录限速用的桶：主桶（直连对端）严格，副桶（合法 XFF）放宽。

    只信 X-Forwarded-For 会被「每次伪造一个头就是一个新桶」绕过；只信直连对端
    又会在反向代理后面把所有人塞进同一个桶（Docker 端口映射下 peer 恒为 172.x
    网关），别人连错 8 次、管理员跟着被锁 5 分钟。

    所以两把都记：peer 一把，合法的 XFF 再一把。主桶按正常阈值判，副桶放宽
    `_LOGIN_BACKUP_FACTOR` 倍 —— 伪造 XFF 的攻击者只能把自己编的假桶打满，共用
    的那把网关桶迟早会到顶；正常用户也不会因为邻居手滑就立刻被牵连。
    """
    peer = (request.client.host if request.client else "") or "unknown"
    keys = [peer]
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    if forwarded and forwarded != peer:
        try:
            ipaddress.ip_address(forwarded)
        except ValueError:
            pass
        else:
            keys.append(forwarded)
    return keys


def _over_limit(client: str, limit: int, now: float) -> bool:
    """清掉窗口外的记录，再判断这个桶是否到顶。调用方必须已持有 _login_lock。"""
    attempts = [t for t in _login_failures.get(client, []) if now - t < LOGIN_WINDOW]
    if attempts:
        _login_failures[client] = attempts
    else:
        _login_failures.pop(client, None)
    return len(attempts) >= limit


def _rate_limited(keys: list[str]) -> bool:
    now = time.time()
    with _login_lock:
        # 顺手清掉过期条目：只清理当前 key 的话，字典会跟着来访 IP 一直长
        if len(_login_failures) > 256:
            for key in [
                k for k, v in _login_failures.items() if not v or now - v[-1] >= LOGIN_WINDOW
            ]:
                _login_failures.pop(key, None)
        if _over_limit(keys[0], LOGIN_MAX_FAILURES, now):
            return True
        return any(
            _over_limit(key, LOGIN_MAX_FAILURES * _LOGIN_BACKUP_FACTOR, now)
            for key in keys[1:]
        )


def _record_failure(keys: list[str]) -> None:
    now = time.time()
    with _login_lock:
        for key in keys:
            _login_failures.setdefault(key, []).append(now)


def _reset_failures(keys: list[str]) -> None:
    with _login_lock:
        for key in keys:
            _login_failures.pop(key, None)
