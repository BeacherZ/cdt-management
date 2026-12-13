"""更换 ECS 普通 IP。落库后才发写请求，重启时按已确认的提交点恢复。

两条路径的时间预算是分开的：
- 预览（preview）只打一次阿里云接口，单次 6s、总预算 8s，失败返回 problem 而不是抛错。
  原来串行调「实例 + IP + 带宽包」三次，最坏拖到几十秒，经 Cloudflare 隧道会被掐成 502。
- 执行（_switch）走完整状态机，允许慢，因为它是后台线程，不占 HTTP 请求。
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import hmac
import json
import logging
import threading
import time
from typing import Any
import uuid

from . import aliyun, db, ddns, dns, messages, notify, repo, security, settings

log = logging.getLogger("cdt-management.eip")

KIND = "eip_replace"
POLL_INTERVAL = 2
POLL_TIMEOUT = 60
AMBIGUOUS_TIMEOUT = 120
ALLOCATION_LOOKUP_WINDOW = 600
# 同一任务连续失败多少次就判失败，不再无限重试。重试间隔 30s（回退/释放旧 IP）
# 与 300s（清理、等待运行模式/实例登记恢复）不等，取 5 次让两类都在几分钟到半小时内收敛。
MAX_CONSECUTIVE_FAILURES = 5
# 预览路径：单次阿里云调用超时、整段预算、结果缓存
PREVIEW_TIMEOUT = 6
PREVIEW_BUDGET = 8
PREVIEW_CACHE = 60
WAKE = threading.Event()

_preview_cache: dict[int, tuple[float, dict[str, Any]]] = {}
_preview_lock = threading.Lock()

# 保留巡检、换班加速、均衡加速之间原有的并发。只有 IP 执行时独占。
_gate = threading.Lock()
_readers = 0
_exclusive = False


@contextmanager
def shared():
    global _readers
    with _gate:
        allowed = not _exclusive
        if allowed:
            _readers += 1
    try:
        yield allowed
    finally:
        if allowed:
            with _gate:
                _readers -= 1
                if not _readers:
                    WAKE.set()


def _job(row: Any) -> dict[str, Any]:
    return {**row, "data": json.loads(row["data"])}


def _latest(server_id: int) -> Any:
    return db.query_one(
        "SELECT * FROM eip_replacements WHERE server_id=? ORDER BY event_id DESC LIMIT 1",
        (server_id,),
    )


def _public(job: dict[str, Any]) -> dict[str, Any]:
    data = job["data"]
    finished = job["stage"] == "finished"
    kept = bool(data.get("old_kept")) and finished
    return {
        "event": repo.get_event(job["event_id"]),
        "old_ip": data.get("old_ip", ""),
        "new_ip": data.get("new_ip", ""),
        "reason": data.get("reason", ""),
        "warning": _warnings(data),
        "pending": not finished,
        "dry_run": bool(data.get("dry_run")),
        # 本次任务选的是「换完保留旧 IP」还是「换完释放旧 IP」
        "keep_old": bool(data.get("keep_old")),
        # 旧 IP 现在是否还挂在账号里（换完保留、且没被回退或手动释放）
        "old_kept": kept,
        "can_rollback": kept and bool(data.get("new_id")),
        "can_release_old": kept and bool(data.get("old_id")),
        "stage": job["stage"],
    }


def status(server_id: int, event_id: int = 0) -> dict[str, Any] | None:
    row = db.query_one(
        "SELECT e.* FROM eip_replacements e JOIN servers original ON original.id=e.server_id "
        "JOIN servers s ON s.instance_id=original.instance_id AND s.region_id=original.region_id "
        "WHERE s.id=? AND (?=0 OR e.event_id=?) ORDER BY e.stage='finished', e.event_id DESC LIMIT 1",
        (server_id, event_id, event_id),
    )
    return _public(_job(row)) if row is not None else None


def summaries() -> dict[tuple[str, str], dict[str, Any]]:
    """每台实例最近一条任务的精简状态，按 (实例 ID, 地域) 归并。

    实例列表一次取全，避免前端为每台机器单发一次 status 请求（N+1）。
    同一个实例被登记多次时，几行面板记录共用这一份。
    """
    rows = db.query(
        "SELECT e.data, e.stage, s.instance_id, s.region_id FROM eip_replacements e "
        "JOIN (SELECT server_id, MAX(event_id) AS event_id FROM eip_replacements GROUP BY server_id"
        ") latest ON latest.event_id = e.event_id "
        "JOIN servers s ON s.id = e.server_id"
    )
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        try:
            data = json.loads(row["data"] or "{}")
        except (TypeError, ValueError):
            # 单条任务数据损坏不该让整个实例列表 500：跳过它，其余照常显示。
            continue
        out[(str(row["instance_id"] or ""), str(row["region_id"] or ""))] = {
            "pending": row["stage"] != "finished",
            "stage": row["stage"],
            "old_ip": str(data.get("old_ip") or ""),
            "new_ip": str(data.get("new_ip") or ""),
            "old_kept": bool(data.get("old_kept")) and row["stage"] == "finished",
        }
    return out


def pending_ids(*, critical: bool = False) -> set[int]:
    # 同一个地域和实例 ID 可能被登记多次，所有对应的面板记录都需要互斥。
    stages = "('finished','cleanup_old','cleanup_new')" if critical else "('finished')"
    return {int(row["id"]) for row in db.query(
        "SELECT s.id FROM eip_replacements e JOIN servers original ON original.id=e.server_id "
        "JOIN servers s ON s.instance_id=original.instance_id AND s.region_id=original.region_id "
        f"WHERE e.stage NOT IN {stages}"
    )}


def group_pending(group: dict[str, Any] | None, blocked: set[int] | None = None) -> bool:
    ids = pending_ids(critical=True) if blocked is None else blocked
    return any(int(m["server_id"]) in ids for m in (group or {}).get("members", []))


def target_pending(kind: str, target_id: int, blocked: set[int]) -> bool:
    if not blocked:
        return False
    if kind == dns.TARGET_SERVER:
        return target_id in blocked
    if kind == dns.TARGET_GROUP:
        return group_pending(repo.get_group(target_id), blocked)
    if kind == dns.TARGET_BALANCE:
        return group_pending(repo.get_balance_group(target_id), blocked)
    return False


def _instance_ids(account: dict) -> set[int]:
    return {int(row["id"]) for row in db.query(
        "SELECT id FROM servers WHERE instance_id=? AND region_id=?",
        (account["instance_id"], account["region_id"]),
    )}


def _access_key_hash(account: Any) -> str:
    return hashlib.sha256(account["access_key_id"].encode()).hexdigest()


def enqueue(
    server_id: int, request_id: str, expected_ip: str, confirmation: str = "", *, keep_old: bool = False,
) -> dict[str, Any]:
    try:
        request_id = uuid.UUID(request_id).hex
    except (ValueError, AttributeError):
        raise ValueError("更换 IP 请求标识无效") from None
    if expected_ip and not ddns.is_public_ipv4(expected_ip):
        raise ValueError("待更换的公网 IP 无效")
    conn = db.connect()
    conn.execute("BEGIN IMMEDIATE")
    try:
        server = db.query_one("SELECT * FROM servers WHERE id=?", (server_id,))
        if server is None:
            raise ValueError("服务器不存在")
        if not server["instance_id"]:
            raise ValueError("请先填写 ECS 实例 ID")
        row = db.query_one("SELECT * FROM eip_replacements WHERE request_id=?", (request_id,))
        if row is not None and row["server_id"] != server_id:
            raise ValueError("更换 IP 请求标识已用于另一台实例")
        if row is None:
            row = db.query_one(
                "SELECT e.* FROM eip_replacements e JOIN servers s ON s.id=e.server_id "
                "WHERE e.stage<>'finished' AND s.instance_id=? AND s.region_id=?",
                (server["instance_id"], server["region_id"]),
            )
        if row is None:
            # 上一轮换了 IP 却把旧 IP 留着没处理：不许再换。再换一次会把当前 IP 也顶掉，
            # 被保留的那个就只能在阿里云控制台手动收拾了。
            last = conn.execute(
                "SELECT e.data FROM eip_replacements e JOIN servers s ON s.id=e.server_id "
                "WHERE e.stage='finished' AND s.instance_id=? AND s.region_id=? "
                "ORDER BY e.event_id DESC LIMIT 1",
                (server["instance_id"], server["region_id"]),
            ).fetchone()
            if last and json.loads(last["data"]).get("old_kept"):
                raise ValueError("旧 IP 未释放，请先回退或释放旧 IP，再更换")
            if not expected_ip or len(confirmation) != 64 or any(
                char not in "0123456789abcdef" for char in confirmation
            ):
                raise ValueError("请刷新页面，从「更换 IP」查询并确认当前 IP 配置")
            event_id = repo.add_event(
                KIND, messages.ev("更换 IP 进行中", messages.obj_server(server["label"])),
                "等待执行", server_id=server_id, status="running",
            )
            data = {
                "label": server["label"], "instance_id": server["instance_id"],
                "region_id": server["region_id"], "expected_ip": expected_ip, "dry_run": settings.DRY_RUN,
                "confirmation": confirmation, "access_key_hash": _access_key_hash(server),
                # 换完怎么处理旧 IP：False = 立即释放（默认，省钱），True = 先留着当退路
                "keep_old": bool(keep_old),
            }
            db.execute(
                "INSERT INTO eip_replacements(event_id,request_id,server_id,data) VALUES (?,?,?,?)",
                (event_id, request_id, server_id, json.dumps(data, ensure_ascii=False)),
            )
            row = _latest(server_id)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    WAKE.set()
    return _public(_job(row))


def _save(job: dict[str, Any], stage: str | None = None, retry_at: int = 0, **data: Any) -> None:
    job["data"].update(data)
    # stage 前进说明上一个阶段已有结论，连续失败计数归零：否则「重试一次成功后再次失败」
    # 会带着之前攒的失败次数，第二次失败就被误判成连续上限。
    if stage is not None and stage != job["stage"]:
        job["data"]["consecutive_failures"] = 0
    job["stage"] = stage or job["stage"]
    db.execute(
        "UPDATE eip_replacements SET stage=?,retry_at=?,data=? WHERE event_id=?",
        (job["stage"], retry_at, json.dumps(job["data"], ensure_ascii=False), job["event_id"]),
    )


def _bump_fail(job: dict[str, Any]) -> int:
    """记一次「处理未完成、需要延后重试」，返回累计连续失败次数。"""
    n = int(job["data"].get("consecutive_failures", 0)) + 1
    job["data"]["consecutive_failures"] = n
    return n


def _too_many_failures(job: dict[str, Any], config: dict[str, str], warning: str) -> None:
    """连续失败达上限：任务判失败、解除互斥，不再无限重试。

    分两种形态——事件还在 running（主流程没走完），直接判失败、发失败通知；
    事件已经在第一次失败时收尾（如换 IP 成功但旧 IP 释放迟迟失败），不再改标题、
    不再推送，只把任务置 finished 并留一条告警，让用户去控制台手动收尾。
    """
    if (repo.get_event(job["event_id"]) or {}).get("status") == "running":
        _save(job, reason=warning)
        _step(job, warning)
        _finish(job, config, success=False)
    else:
        _step(job, f"自动重试已达上限，请手动处理：{warning}")
        _save(job, "finished", warning=warning)


def _step(job: dict[str, Any], detail: str) -> None:
    repo.add_event_progress(job["event_id"], detail)
    if (repo.get_event(job["event_id"]) or {}).get("status") == "running":
        repo.update_event(job["event_id"], detail=detail)


def _summary(data: dict[str, Any]) -> str:
    """事件概览的方向：跟通知首行一致，更换是「旧 → 新」，回退是「新 → 旧」。

    以前一律写「旧 → 新」，回退事件在列表里看着像又换了一次 IP。
    """
    if data.get("summary"):
        return str(data["summary"])
    old, new = str(data.get("old_ip") or ""), str(data.get("new_ip") or "")
    action = str(data.get("action") or "")
    if action == "rollback":
        return f"{new} → {old}" if new and old else (old or new)
    if action == "release":
        return f"已释放旧 IP {old}" if old else ""
    if new:
        return f"{old} → {new}"
    return old


def _warnings(data: dict[str, Any]) -> str:
    return " / ".join(filter(None, (data.get("dns_warning"), data.get("warning"))))


def _detail(data: dict[str, Any], success: bool = True) -> str:
    """事件概览那一行：方向 / 原因 / DDNS / 警告，四段都可能缺。

    失败时不写方向：那时 IP 通常已经退回旧的，再摆一个「旧 → 新」会让人以为换成了；
    到底停在哪一步由「原因」那段交代（回滚成功时那里会补「已恢复旧 IP」）。
    """
    return " / ".join(filter(None, (
        _summary(data) if success else "",
        data.get("reason"),
        _ddns_brief(data),
        _warnings(data),
    )))


def _ddns_text(data: dict[str, Any]) -> str:
    # 只看这一轮真正写过的域名：attempted 是上一轮遗留的快照，拿它计数会把
    # 「释放旧 IP」这种不动解析的收尾也写成「已同步 N 个域名」。
    #
    # 文案跟换班、均衡、保活完全一致：成功就是一句「✅ 已同步」，不带域名条数。
    # 之前写「已同步 3 个域名」，多实例账号看着像有三条解析出了问题；失败也走
    # 同一套「❌ 更新失败」，具体是哪个域名、为什么失败由 ⚠️ 注意 那行交代。
    outcomes = data.get("dns_outcomes") or {}
    if not outcomes:
        return ""
    if any(error for error in outcomes.values()):
        return "❌ 更新失败"
    return "✅ 已同步"


def _ddns_brief(data: dict[str, Any]) -> str:
    """事件概览里那段 DDNS：跟换班 / 均衡 / 保活写成同一句。

    通知用短句（`✅ 已同步`），概览要交代「到底动没动」，所以照 dns.report 的
    写法补成 `✅ DDNS已同步（已更新）` / `（IP 未变化）`。以前概览写
    `DDNS ✅ 已同步`，和换班事件那一行的形状对不上，同一个列表里像两套系统。
    """
    outcomes = data.get("dns_outcomes") or {}
    if not outcomes:
        return ""
    if any(outcomes.values()):
        return "❌ DDNS更新失败"
    moved = len([name for name in outcomes if name in set(data.get("dns_changed") or [])])
    total = len(outcomes)
    if moved == total:
        return "✅ DDNS已同步（已更新）"
    if not moved:
        return "✅ DDNS已同步（IP 未变化）"
    return f"✅ DDNS已同步（已更新 {moved} 条 / 未变化 {total - moved} 条）"


def _event_title(job: dict[str, Any], success: bool) -> str:
    """事件与通知共用的标题：更换 IP 成功 / 回退 IP 成功 / 释放 IP 成功……

    命名固定成「动作 + IP + 结果」，跟 README 的功能名（一键更换 IP）和弹窗标题
    （更换 IP / 回退 IP / 释放 IP）同一个词序。以前写「IP 更换成功」，同一件事在
    事件列表、通知、弹窗里三种词序；再早失败一律「更换 IP 失败」、回退成功写
    「已回退旧 IP」。对外只说「IP」，不写 EIP。
    """
    action = str(job["data"].get("action") or "")
    if action == "rollback":
        return "回退 IP 成功" if success else "回退 IP 失败"
    if action == "release":
        return "释放 IP 成功" if success else "释放 IP 失败"
    return "更换 IP 成功" if success else "更换 IP 失败"


def _bandwidth_text(data: dict[str, Any]) -> str:
    """带宽行：独立 IP 写自己的带宽，包内写共享带宽包的峰值。

    新 IP 是照旧 IP 的模板申请的（独立带宽一样、是否入包也一样），
    包内入包后对外峰值就是包带宽，所以这里报包的数字。
    """
    if str(data.get("bandwidth_package_id") or ""):
        peak = str(data.get("package_bandwidth") or "")
        return f"共享带宽包 {peak} Mbps" if peak else "共享带宽包"
    bandwidth = str(data.get("bandwidth") or "")
    return f"EIP 独立带宽 {bandwidth} Mbps" if bandwidth else ""


def _peer(data: dict[str, Any], success: bool) -> tuple[str, str, str]:
    """通知里「另一张 IP 的下场」，返回 (标签, 地址, 状态)。

    三类动作都是「一张生效的 IP + 一张另一张的去向」：
    更换 → 旧 IP（已释放 / 已保留）；回退 → 被释放的新 IP；释放旧 IP → 旧 IP。
    失败通知不写这一行：这时旧 IP 有没有绑回来、新 IP 有没有清干净都还没定论。
    """
    if not success:
        return "", "", ""
    action = str(data.get("action") or "")
    old_ip = str(data.get("old_ip") or "")
    new_ip = str(data.get("new_ip") or "")
    released = str(data.get("released") or "")
    if action == "rollback":
        return "新 IP", new_ip, "已释放" if released == str(data.get("new_id") or "") else "释放未确认"
    if data.get("old_kept"):
        return "旧 IP", old_ip, "已保留"
    return "旧 IP", old_ip, "已释放" if released == str(data.get("old_id") or "") else "释放未确认"


def _notify(
    job: dict[str, Any], title: str, detail: str, config: dict[str, str], *, success: bool = True,
) -> None:
    data = job["data"]
    if data["dry_run"]:
        return
    action = str(data.get("action") or "")
    if action == "rollback":
        # 回退是「新 IP → 旧 IP」，箭头方向跟普通更换相反
        from_ip, to_ip = str(data.get("new_ip") or ""), str(data.get("old_ip") or "")
        shown_ip = str(data.get("old_ip") or "")
    elif action == "release":
        from_ip, to_ip = "", ""
        shown_ip = str(data.get("new_ip") or "")
    else:
        from_ip, to_ip = str(data.get("old_ip") or ""), str(data.get("new_ip") or "")
        shown_ip = str(data.get("new_ip") or "")
    peer_label, peer_ip, peer_state = _peer(data, success)
    note = messages.eip_replace(
        title,
        str(data.get("label") or ""),
        success=success,
        instance_id=str(data.get("instance_id") or ""),
        region_id=str(data.get("region_id") or ""),
        from_ip=from_ip,
        to_ip=to_ip,
        ip=shown_ip if success else "",
        ddns=_ddns_text(data),
        bandwidth=_bandwidth_text(data),
        peer_label=peer_label,
        peer_ip=peer_ip,
        peer_state=peer_state,
        reason=str(data.get("reason") or detail) if not success else "",
        warning=_warnings(data),
    )
    notify.note_notify(job["event_id"], notify.send_all(config, note))


def _finish(job: dict[str, Any], config: dict[str, str], *, success: bool, stage: str = "finished") -> None:
    data = job["data"]
    # 事件可能已经被别处收尾（重启后补跑、重试与正常流程撞上）：那时只把任务落库，
    # 不再改标题、不再推送。否则同一件事会收到两条报告，后到的那条还带着旧结论。
    if (repo.get_event(job["event_id"]) or {}).get("status") != "running":
        _save(job, stage)
        return
    title = _event_title(job, success)
    warning = _warnings(data)
    # DDNS 结果同时进事件概览：光写在进度里，事件列表那行看不出解析到底改没改
    detail = _detail(data, success)
    conn = db.connect()
    conn.execute("BEGIN IMMEDIATE")
    try:
        repo.update_event(
            job["event_id"], title=messages.ev(title, messages.obj_server(data["label"])),
            level="warning" if warning else "info" if success else "error",
        )
        repo.finish_event(job["event_id"], "done" if success else "error", detail)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    with _preview_lock:
        _preview_cache.pop(int(job["server_id"]), None)
    # 通知要写在 stage 置 finished 之前：前端一看到 pending=false 就停止轮询，
    # 晚一步写进去的「通知已发送」在弹窗里永远看不到（只有事件详情刷新才有）。
    try:
        _notify(job, title, detail, config, success=success)
    except Exception:  # noqa: BLE001 - 通知出岔子不能把已经换完的 IP 判成失败
        log.exception("EIP 通知发送异常 event=%s", job["event_id"])
    _save(job, stage, retry_at=int(time.time()) + 300 if stage != "finished" else 0)


def _error(exc: Exception, config: dict[str, str]) -> str:
    text = aliyun.brief_error(exc) if isinstance(exc, aliyun.AliyunError) else str(exc)
    return notify.safe_error(text, config)


def _defer(job: dict[str, Any], config: dict[str, str], warning: str, *, seconds: int = 30) -> None:
    if _bump_fail(job) >= MAX_CONSECUTIVE_FAILURES:
        _too_many_failures(job, config, warning)
        return
    first = not job["data"].get("warning")
    _save(job, retry_at=int(time.time()) + seconds, warning=warning)
    _step(job, warning)
    repo.update_event(job["event_id"], level="warning")
    if first:
        # 标题跟着动作走：回退卡住时写「更换 IP 等待恢复」，用户会以为是另一件事
        verb = {"rollback": "回退", "release": "释放"}.get(str(job["data"].get("action") or ""), "更换")
        _notify(job, f"{verb} IP 等待恢复", warning, config, success=False)


def _wait(label: str, check):
    deadline = time.monotonic() + POLL_TIMEOUT
    detail = ""
    while True:
        try:
            value = check()
            if value:
                return value
        except aliyun.AliyunError as exc:
            detail = f"（{aliyun.brief_error(exc)}）"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError(f"{label}超时{detail}")
        time.sleep(min(POLL_INTERVAL, remaining))


def _bound(row: dict | None, account: dict) -> bool:
    return bool(row and row.get("Status") == "InUse"
                and row.get("InstanceId") == account["instance_id"]
                and row.get("InstanceType") == "EcsInstance")


def _free(row: dict | None) -> bool:
    return bool(row and row.get("Status") == "Available" and not row.get("InstanceId"))


def _described(account: dict, allocation_id: str) -> dict | None:
    return aliyun.describe_eip(account, allocation_id=allocation_id)


def _profile(row: dict) -> dict[str, str]:
    def enabled(field: str) -> bool:
        return str(row.get(field) or "").lower() in ("true", "1")

    if (
        any(row.get(field) for field in ("PublicIpAddressPoolId", "SegmentInstanceId", "CommonBandwidthPackageIpBandwidth"))
        or row.get("BandwidthPackageType") not in (None, "", "CommonBandwidthPackage")
        or row.get("Mode") not in (None, "", "NAT")
        or row.get("BizType") not in (None, "", "Default")
        or row.get("Netmode") not in (None, "", "public")
        or (row.get("OperationLocks") or {}).get("LockReason")
        or (row.get("SecurityProtectionTypes") or {}).get("SecurityProtectionType")
        or any(enabled(field) for field in (
            "DeletionProtection", "ServiceManaged", "HasReservationData", "SecondLimited", "HDMonitorStatus",
        ))
    ):
        raise ValueError("当前 IP 含有二级限速、保护或其他高级配置，暂不支持更换")
    if row.get("ChargeType") != "PostPaid" or row.get("InternetChargeType") != "PayByTraffic":
        raise ValueError("仅支持后付费、按流量计费的 IP")
    # 新 IP 完全照旧 IP 的模板来：独立带宽取旧 IP 自己的带宽 —— 独立 IP 读 `Bandwidth`，
    # 包内读 `EipBandwidth`（这条 IP 自身的带宽，不是包带宽）；是否入包也跟着旧 IP 走。
    # 只读不写：包带宽永远不调（国内 2G / 海外 1G，拉高会撞账号风控）。
    if row.get("BandwidthPackageId"):
        bandwidth = str(row.get("EipBandwidth") or row.get("Bandwidth") or "")
    else:
        bandwidth = str(row.get("Bandwidth") or "")
    isp = str(row.get("ISP") or "")
    if not bandwidth.isdecimal() or int(bandwidth) <= 0 or not isp:
        raise ValueError("无法确认 IP 的独立带宽或线路类型")
    profile = {
        "Bandwidth": bandwidth, "ISP": isp, "Netmode": "public",
        "InstanceChargeType": "PostPaid", "InternetChargeType": "PayByTraffic",
    }
    if row.get("ResourceGroupId"):
        profile["ResourceGroupId"] = str(row["ResourceGroupId"])
    return profile


def _package_member(package: dict | None, allocation_id: str) -> dict | None:
    if not package:
        return None
    members = (package.get("PublicIpAddresses") or {}).get("PublicIpAddresse") or []
    return next((
        row for row in members
        if row.get("IpType") in (None, "", "EIP")
        and (row.get("IpInstanceId") or row.get("AllocationId")) == allocation_id
    ), None)


def _bandwidth_package(account: dict, row: dict) -> dict | None:
    package_id = row.get("BandwidthPackageId")
    if not package_id:
        return None
    package = aliyun.describe_bandwidth_package(account, package_id)
    member = _package_member(package, row["AllocationId"])
    if not package or package.get("Status") != "Available" or not member or (
        member.get("BandwidthPackageIpRelationStatus") != "BINDED"
    ):
        raise ValueError("共享带宽包或 IP 的入包状态尚未就绪")
    if (
        package.get("BizType") not in (None, "", "Default")
        or package.get("BusinessStatus") not in (None, "", "Normal")
        or package.get("RegionId") not in (None, "", account["region_id"])
        or package.get("ISP") != row.get("ISP")
        or not all(package.get(field) for field in ("Bandwidth", "InstanceChargeType", "InternetChargeType"))
    ):
        raise ValueError("无法确认共享带宽包的地域、线路或计费配置")
    if member.get("CommonBandwidthPackageIpBandwidth"):
        raise ValueError("当前 IP 启用了共享带宽包二级限速，暂不支持更换")
    return package


def _current_eip(account: dict, info: aliyun.InstanceInfo) -> dict:
    if not info.eip_id or not info.eip_detachable or not ddns.is_public_ipv4(info.public_ip):
        raise ValueError("当前 ECS 未绑定可解绑的普通 IP，固定公网 IP 暂不支持")
    old = _described(account, info.eip_id)
    if old is None or not _bound(old, account) or old.get("IpAddress") != info.public_ip:
        raise ValueError("ECS 与 VPC 的 IP 绑定状态不一致")
    return old


def _ensure_ready(account: dict, info: aliyun.InstanceInfo) -> None:
    if any(
        dns._shift_hold(dns.TARGET_SERVER, server_id)
        or any(repo.pending_event(server_id, kind) for kind in (
            "manual", "keepalive", "keepalive_stop", "limit_stop",
        ))
        for server_id in _instance_ids(account)
    ):
        raise ValueError("实例正在启停、换班或均衡，请待状态稳定后再更换 IP")
    if info.status not in ("Running", "Stopped"):
        raise ValueError("实例状态尚未稳定，请稍后再试")


def _preview_fields(account: dict, old: dict) -> dict[str, str]:
    """核对配置的 12 项，固定 12 条、两列正好 6 行。

    条数固定不是为了好看：条件字段会让最后一行落单，两列网格就歪了。
    所以「共享带宽包带宽」没入包也占一格写「—」，公网地址池 / 安全防护 / 释放保护
    这些「本来就不支持更换」的配置不进清单（它们会先在 `_profile` 里被拦下）。

    两行带宽都读旧 IP 的值，因为新 IP 就是照旧 IP 的模板申请：
    - 峰值带宽：独立 IP 是它自己的带宽；包内是共享带宽包的带宽。
    - EIP 独立带宽：这条 IP 自身的带宽（包内读 `EipBandwidth`），新 IP 按这个值申请。
    只用 IP 自带字段：预览为了避开隧道 502 不查带宽包详情，包带宽取
    `BandwidthPackageBandwidth`（DescribeEipAddresses 会一起返回）。
    """
    def display(value: Any, labels: dict[str, str], fallback: str = "未返回") -> str:
        value = str(value or "")
        return labels.get(value, value or fallback)

    bandwidth = str(old.get("Bandwidth") or "")
    package_id = str(old.get("BandwidthPackageId") or "")
    package_bandwidth = str(old.get("BandwidthPackageBandwidth") or "")
    if package_id:
        # 入包后对外峰值就是包带宽
        peak = f"{package_bandwidth} Mbps" if package_bandwidth else "未返回"
        own_bandwidth = str(old.get("EipBandwidth") or bandwidth or "")
    else:
        peak = f"{bandwidth} Mbps" if bandwidth else "未返回"
        own_bandwidth = bandwidth
    charge_labels = {"PostPaid": "后付费", "PrePaid": "预付费"}
    internet_labels = {
        "PayByTraffic": "按流量", "PayByBandwidth": "按带宽",
        "PayBy95": "增强型 95 计费", "PayByDominantTraffic": "按主流量",
    }
    fields = {
        "IP 资源 ID": str(old["AllocationId"]),
        "资源组": str(old.get("ResourceGroupId") or "未返回"),
        "地域": account["region_id"],
        "线路": str(old.get("ISP") or "未返回"),
        "网络类型": display(old.get("Netmode"), {"public": "公网"}, "公网"),
        "绑定模式": display(old.get("Mode"), {"NAT": "普通（NAT）"}, "普通（NAT）"),
        "付费方式": display(old.get("ChargeType"), charge_labels),
        "公网计费": display(old.get("InternetChargeType"), internet_labels),
        "峰值带宽": peak,
        "EIP 独立带宽": f"{own_bandwidth} Mbps" if own_bandwidth else "未返回",
        "共享带宽包": package_id or "未加入",
        "共享带宽包带宽": f"{package_bandwidth} Mbps" if package_id and package_bandwidth else "—",
    }
    return fields


def _confirmation(account: dict, old: dict, profile: dict[str, str]) -> str:
    """确认值只覆盖「实例 + AK + 当前 IP 的配置」，不掺共享带宽包的实时状态。

    预览与执行必须用同一份口径：预览为了快只查一次 IP，查不到包级详情；
    如果确认值里包含包信息，执行时重算就会对不上，永远提示「配置已变化」。
    """
    data = {
        "instance_id": account["instance_id"], "access_key_hash": _access_key_hash(account),
        "ip": old["IpAddress"], "fields": _preview_fields(account, old),
        "profile": profile, "dry_run": settings.DRY_RUN,
    }
    return hmac.new(security.master_key(), json.dumps(data, sort_keys=True).encode(), "sha256").hexdigest()


def preview(server_id: int, *, force: bool = False) -> dict[str, Any]:
    """只读预览：整段只打一次阿里云接口，任何失败都写进 problem，不抛错。

    慢查询经 Cloudflare 隧道会被掐成 502（源站没来得及应答），所以这里刻意：
    ① 不查实例状态、不查带宽包详情，只用面板库里的状态和 IP 自带字段；
    ② 单次调用 6s 超时、整段 8s 预算，超时立刻返回可读文案；
    ③ 结果缓存 60s，重复打开弹窗不重复打阿里云。
    """
    now = time.time()
    if force:
        with _preview_lock:
            _preview_cache.pop(server_id, None)
    with _preview_lock:
        # 顺手清掉过期条目：缓存只有读取方才会消费，过期不删就一直占着；
        # 条目数有界（每实例一条），但清理一下让 dict 不随时间累积。
        for key in [key for key, (ts, _) in _preview_cache.items() if now - ts >= PREVIEW_CACHE]:
            del _preview_cache[key]
        cached = _preview_cache.get(server_id)
    if cached and now - cached[0] < PREVIEW_CACHE:
        return {**cached[1], "cached": True}

    account = repo.get_server(server_id, decrypt_secret=True)
    result: dict[str, Any] = {
        "old_ip": "", "fields": {}, "confirmation": "", "problem": "",
        "bandwidth_package_id": "", "cached": False,
    }
    if account is None or not account["instance_id"]:
        result["problem"] = "请先填写 ECS 实例 ID"
        return result
    ip = str(account.get("public_ip") or "")
    result["old_ip"] = ip
    if not ddns.is_public_ipv4(ip):
        result["problem"] = "面板还没有这台实例的公网 IP，请先点「刷新」再试"
        return result
    deadline = time.monotonic() + PREVIEW_BUDGET
    try:
        old = aliyun.describe_eip_address(account, ip, timeout=PREVIEW_TIMEOUT)
        if old is None:
            result["problem"] = "阿里云上没有查到这条 IP，固定公网 IP 或已解绑的实例暂不支持"
            return result
        if not _bound(old, account) or str(old.get("IpAddress") or "") != ip:
            result["problem"] = "ECS 与 IP 的绑定状态不一致，请先点「刷新」再试"
            return result
        # 状态用库里上次巡检读到的值：预览不为了一个状态再多打一次实例接口
        status = str(account.get("instance_status") or "")
        info = aliyun.InstanceInfo(
            status, "", ip, str(account.get("region_id") or ""), str(old.get("AllocationId") or ""), True,
        )
        _ensure_ready(account, info)
        if server_id in pending_ids():
            result["problem"] = "此实例正在更换 IP 或清理 IP"
            return result
        profile = _profile(old)
        result["fields"] = _preview_fields(account, old)
        result["bandwidth_package_id"] = str(old.get("BandwidthPackageId") or "")
        result["confirmation"] = _confirmation(account, old, profile)
    except aliyun.AliyunError as exc:
        result["problem"] = (
            "阿里云响应超时，请点「重新查询」"
            if time.monotonic() > deadline
            else f"查询 IP 配置失败：{aliyun.brief_error(exc)}"
        )
    except ValueError as exc:
        result["problem"] = str(exc)
    if not result["problem"]:
        with _preview_lock:
            _preview_cache[server_id] = (now, dict(result))
    return result


def _sync_dns(job: dict[str, Any], account: dict, config: dict[str, str]) -> None:
    data = job["data"]
    if config.get("ddns_enabled") != "1":
        _step(job, "DDNS 未启用")
        return
    cards = dns.books_for_cards()
    names = sorted({name for server_id in _instance_ids(account) for name in cards.get(server_id, [])})
    if not names:
        _step(job, "没有由当前实例提供服务的托管域名")
        return
    old, new = data["old_ip"], data["new_ip"]
    outcomes = data.get("dns_outcomes", {})
    # 落一份记录快照：回退旧 IP 时要按同一批记录把解析改回去，不能临时再猜。
    # records 存「改之前的那份记录」，attempted 存「确实动过的域名」。
    records = {item["name"]: item for item in data.get("records", [])}
    attempted = set(data.get("attempted", []))
    for name in names:
        if name in outcomes:
            continue
        row = repo.get_dns_record(name) or {}
        _step(job, f"正在核对 {name} 的 A 记录")
        error = ""
        try:
            record = ddns.snapshot_ip(config, name, str(row.get("last_ip") or old))
            if record["ip"] in (old, new):
                if name not in records:
                    records[name] = record
                    _save(job, records=list(records.values()))
                _step(job, f"正在确认 DDNS {name} → {new}")
                _move_dns(job, record, config)
                if name not in attempted:
                    attempted.add(name)
                    _save(job, attempted=sorted(attempted))
            else:
                _step(job, f"跳过 {name}，当前解析指向 {record['ip']}")
        except Exception as exc:  # noqa: BLE001
            error = _error(exc, config) or type(exc).__name__
            warning = f"DDNS 更新失败 {name}：{error}"
            _step(job, warning)
            log.warning("%s", warning)
            if row:
                repo.set_dns_state(
                    name, str(row.get("last_ip") or ""), ddns.STATUS_UPDATE_FAILED,
                    at=int(row.get("last_at") or 0),
                )
        outcomes[name] = error
        failed = [domain for domain, reason in outcomes.items() if reason]
        warning = ""
        if failed:
            first = failed[0]
            warning = f"DDNS 更新失败 {first}：{outcomes[first]}"
            if len(failed) > 1:
                warning += f"。共 {len(failed)} 条域名失败，详见事件进度"
        _save(job, dns_outcomes=outcomes, dns_warning=warning)


def _move_dns(job: dict[str, Any], record: dict, config: dict[str, str], rollback: bool = False) -> None:
    data = job["data"]
    name = record["name"]
    old, new = data["old_ip"], data["new_ip"]
    previous, ip = (new, old) if rollback else (old, new)
    row = repo.get_dns_record(name) or {}
    current = ddns.move_ip(config, record, previous, ip, str(row.get("last_ip") or old))
    if current != ip:
        if not rollback:
            raise ValueError(f"{name} 当前解析指向 {current}，已停止切换")
        _step(job, f"跳过恢复 {name}，当前解析已指向 {current}")
        return
    if row:
        repo.set_dns_state(name, ip, ddns.STATUS_SYNCED)
        repo.clear_flag(f"dns_retry:{name}")
        repo.clear_flags_like(f"dns_fail:{name}:")
    # 记下「这条记录确实被改过」：事件概览要跟换班一样写「已更新」，
    # 只写「已同步」看不出解析到底动没动（本来就已经指向目标时会跳过）。
    changed = [str(item) for item in (data.get("dns_changed") or [])]
    if name not in changed:
        changed.append(name)
        _save(job, dns_changed=changed)
    _step(job, f"{'已恢复' if rollback else '已更新'} DNS {name} → {ip}")


def _runtime(account: dict, allocation_id: str, ip: str, *, label: str) -> aliyun.InstanceInfo:
    def confirmed():
        info = aliyun.get_instance(account)
        return info if info.eip_id == allocation_id and info.public_ip == ip else None

    info = _wait(label, confirmed)
    for server_id in _instance_ids(account):
        repo.update_server_runtime(
            server_id, status=info.status, stopped_mode=info.stopped_mode, public_ip=info.public_ip,
        )
    return info


def _wait_instance_detached(account: dict, *detaching_ids: str) -> None:
    def detached():
        current = aliyun.get_instance(account).eip_id
        if current and current not in detaching_ids:
            raise ValueError("实例当前绑定其他 IP")
        return not current

    _wait("等待 ECS 确认 IP 解绑", detached)


def _write_and_wait(job, action, check, label: str) -> None:
    try:
        action()
    except aliyun.EIPRequestError as exc:
        if not exc.uncertain:
            # 明确被拒绝时也读一次；有些业务错误表示请求的目标状态已经达到。
            if check():
                return
            _save(job, pending="")
            raise ValueError(f"{label}失败：{aliyun.brief_error(exc)}") from exc
        _step(job, f"{label}请求结果未知，查询实际状态")
    _wait(f"确认{label}", check)


def _switch(job: dict[str, Any], account: dict) -> None:
    data = job["data"]
    _step(job, "正在检查 ECS 当前绑定的 IP")
    info = aliyun.get_instance(account)
    _ensure_ready(account, info)
    old = _current_eip(account, info)
    old_id, old_ip = info.eip_id, info.public_ip
    _save(job, old_id=old_id, old_ip=old_ip)
    if data["expected_ip"] and data["expected_ip"] != old_ip:
        raise ValueError("实例的公网 IP 已变化，请刷新并重新确认")
    profile = _profile(old)
    package = _bandwidth_package(account, old)
    package_id = str(old.get("BandwidthPackageId") or "")
    current_confirmation = _confirmation(account, old, profile)
    if not hmac.compare_digest(data.get("confirmation", ""), current_confirmation):
        raise ValueError("IP 配置已变化或缺少确认，请重新查询并确认")
    name = f"cdt-eip-{job['request_id']}"
    _save(
        job, "allocating", name=name, allocation_started=int(time.time()),
        bandwidth_package_id=package_id,
        # 带宽只作展示：新 IP 按旧 IP 自己的独立带宽申请，是否入包也跟着旧 IP 走
        bandwidth=str(profile["Bandwidth"]),
        package_bandwidth=str((package or {}).get("Bandwidth") or ""),
    )
    spec = (
        f"{profile['Bandwidth']} Mbps，申请完加入共享带宽包 {package_id} / "
        f"{profile['ISP']} / 按流量计费"
        if package_id
        else f"{profile['Bandwidth']} Mbps / {profile['ISP']} / 按流量计费"
    )
    _step(job, f"正在申请新 IP（{spec}）")
    try:
        new_id = aliyun.allocate_eip(account, profile, name, job["request_id"])
    except aliyun.EIPRequestError as exc:
        if not exc.uncertain:
            _save(job, allocation_rejected=True)
            raise ValueError(f"申请新 IP 被拒绝：{aliyun.brief_error(exc)}") from exc
        _step(job, "申请请求结果未知，按本次资源名称查询")
        found = _wait("查询新申请的 IP", lambda: aliyun.describe_eip(account, name=name))
        new_id = str(found.get("AllocationId") or "")
    # 先落 ID，任何后续检查失败也能定位并清理新资源。
    if not new_id or new_id == old_id:
        raise ValueError("申请接口返回的 IP ID 无法确认")
    _save(job, "switching", new_id=new_id)

    def available():
        row = _described(account, new_id)
        return row if _free(row) else None

    new = _wait("确认新 IP 可用", available)
    new_ip = str(new.get("IpAddress") or "")
    _save(job, new_ip=new_ip)
    new_profile = _profile(new)
    if (not ddns.is_public_ipv4(new_ip) or new_ip == old_ip or new.get("Name") != name
            or new.get("BandwidthPackageId") or any(new_profile.get(key) != value for key, value in profile.items())):
        raise ValueError("新 IP 的地址或配置与申请条件不一致")
    _step(job, f"已核对新 IP {new_ip}（{new_id}）的配置")

    if package_id:
        def joined():
            row = _described(account, new_id)
            current = aliyun.describe_bandwidth_package(account, package_id)
            member = _package_member(current, new_id)
            return _free(row) and row.get("BandwidthPackageId") == package_id and (
                current and current.get("Status") == "Available"
                and member and member.get("BandwidthPackageIpRelationStatus") == "BINDED"
            )

        _save(job, pending="package_join", pending_since=int(time.time()))
        _step(job, f"正在将新 IP 加入原共享带宽包 {package_id}")
        _write_and_wait(
            job, lambda: aliyun.add_bandwidth_package_ip(
                account, package_id, new_id, job["request_id"] + "-join-package",
            ),
            joined, "将新 IP 加入共享带宽包",
        )
        _save(job, pending="")
        joined_eip = _described(account, new_id)
        if not _free(joined_eip) or joined_eip.get("BandwidthPackageId") != package_id:
            raise ValueError("无法确认新 IP 的入包状态")
        joined_profile = _profile(joined_eip)
        if any(joined_profile.get(key) != value for key, value in profile.items()):
            raise ValueError("新 IP 入包后的配置与申请条件不一致")
        _step(job, f"已确认新 IP 加入原共享带宽包 {package_id}")

    current_old = _described(account, old_id)
    if current_old is None or not _bound(current_old, account):
        raise ValueError("旧 IP 的绑定状态已发生变化")
    if _confirmation(
        account, current_old, _profile(current_old),
    ) != current_confirmation:
        raise ValueError("旧 IP 配置已变化，请重新查询并确认")
    _save(job, cut_started=True, pending="detach", pending_since=int(time.time()))
    _step(job, f"等待旧 IP {old_ip} 解绑")
    _write_and_wait(
        job, lambda: aliyun.unassociate_eip(account, old_id, job["request_id"] + "-detach"),
        lambda: _free(_described(account, old_id)), "解绑旧 IP",
    )
    _save(job, pending="")
    _wait_instance_detached(account, old_id)
    _save(job, pending="attach", pending_since=int(time.time()))
    _step(job, f"旧 IP 已解绑，等待新 IP {new_ip} 绑定")
    _write_and_wait(
        job, lambda: aliyun.associate_eip(account, new_id, job["request_id"] + "-attach"),
        lambda: _bound(_described(account, new_id), account), "绑定新 IP",
    )
    _save(job, pending="")
    info = _runtime(account, new_id, new_ip, label="等待 ECS 公网 IP 刷新")
    _step(job, f"已确认 ECS 公网 IP 为 {new_ip}")
    if package_id:
        current_new = _described(account, new_id)
        if not _bound(current_new, account) or current_new.get("BandwidthPackageId") != package_id:
            raise ValueError("新 IP 已不在原共享带宽包，停止切换")
        _bandwidth_package(account, current_new)
    # 新 IP 已确认。重启后继续更新 DDNS 和清理旧 IP。
    _save(job, "sync_dns", warning="")


def _release(account: dict, allocation_id: str) -> None:
    row = _described(account, allocation_id)
    if row is None:
        return
    if row.get("BandwidthPackageId"):
        raise ValueError("安全检查未通过，IP 仍属于共享带宽包")
    if _free(row):
        try:
            aliyun.release_eip(account, allocation_id)
        except aliyun.EIPRequestError as exc:
            if not exc.uncertain and _described(account, allocation_id) is not None:
                raise
    elif row.get("Status") != "Releasing" or row.get("InstanceId"):
        raise ValueError("安全检查未通过，IP 尚未处于未绑定状态")
    _wait("确认 IP 已释放", lambda: _described(account, allocation_id) is None)


def _leave_package(job: dict[str, Any], account: dict, allocation_id: str, kind: str) -> None:
    """把 IP 移出共享带宽包。kind 是「对象」不是「阶段」，只取 old / new。

    幂等键按对象取、不按阶段取：回退 / 释放也复用这个函数，早先用 stage
    判断会把「释放旧 IP」写成 -leave-new-package。label 由 kind 派生，
    不靠调用方传来的文案反推对象（改文案就会让幂等键串号）。
    """
    label = "旧 IP" if kind == "old" else "新 IP"
    data = job["data"]
    package_id = data.get("bandwidth_package_id")
    if not package_id:
        return
    row = _described(account, allocation_id)
    if row is None:
        return
    if not _free(row):
        raise ValueError("安全检查未通过，IP 尚未处于未绑定状态")
    current = row.get("BandwidthPackageId")
    if current and current != package_id:
        raise ValueError(f"{label}已加入其他共享带宽包，无法自动清理")
    package = aliyun.describe_bandwidth_package(account, package_id)
    member = _package_member(package, allocation_id)
    if not current and member is None:
        if data.get("pending") == "package_join" and time.time() - data["pending_since"] < AMBIGUOUS_TIMEOUT:
            raise ValueError("等待新 IP 的入包请求状态稳定")
        return
    if not current or member is None or (
        member.get("BandwidthPackageIpRelationStatus") != "BINDED" or package.get("Status") != "Available"
    ):
        raise ValueError(f"等待{label}的共享带宽包状态稳定")

    def removed():
        state = _described(account, allocation_id)
        current_package = aliyun.describe_bandwidth_package(account, package_id)
        return not (state or {}).get("BandwidthPackageId") and _package_member(
            current_package, allocation_id,
        ) is None

    _step(job, f"正在将{label}移出共享带宽包 {package_id}")
    _write_and_wait(
        job, lambda: aliyun.remove_bandwidth_package_ip(
            account, package_id, allocation_id, job["request_id"] + f"-leave-{kind}-package",
        ),
        removed, f"将{label}移出共享带宽包",
    )
    _step(job, f"已确认{label}移出共享带宽包 {package_id}")


def _rollback(job: dict[str, Any], account: dict, config: dict[str, str]) -> None:
    data = job["data"]
    old_id, new_id = data.get("old_id"), data.get("new_id")
    if not new_id and data.get("name") and not data.get("allocation_rejected"):
        found = aliyun.describe_eip(account, name=data["name"])
        if found is None:
            if time.time() - data["allocation_started"] < ALLOCATION_LOOKUP_WINDOW:
                raise ValueError(f"正在查找可能延迟创建的 IP（{data['name']}）")
            _step(job, f"在观察窗口内未查到新 IP（{data['name']}）")
        else:
            new_id = str(found.get("AllocationId") or "")
            if not new_id or new_id == old_id:
                raise ValueError("按操作名称查到的 IP ID 无法确认")
            _save(job, new_id=new_id, new_ip=str(found.get("IpAddress") or ""))

    if data.get("cut_started"):
        old = _described(account, old_id)
        new = _described(account, new_id)
        if data.get("bandwidth_package_id") and (
            not old or old.get("BandwidthPackageId") != data["bandwidth_package_id"]
        ):
            raise ValueError("旧 IP 的共享带宽包已变化，暂无法安全回滚")
        pending = data.get("pending")
        if time.time() - data.get("pending_since", 0) < AMBIGUOUS_TIMEOUT and (
            (pending == "detach" and _bound(old, account)) or (pending == "attach" and _free(new))
        ):
            raise ValueError("等待上一个云端请求的状态稳定")
        if new and not _free(new):
            if not _bound(new, account):
                raise ValueError("新 IP 正在转换状态或已绑定其他资源")
            _step(job, "正在解绑新 IP，准备恢复旧 IP")
            _write_and_wait(
                job, lambda: aliyun.unassociate_eip(account, new_id, job["request_id"] + "-undo-new"),
                lambda: _free(_described(account, new_id)), "回滚解绑新 IP",
            )
        if _free(old):
            _wait_instance_detached(account, old_id, new_id)
            _step(job, "正在重新绑定旧 IP")
            _write_and_wait(
                job, lambda: aliyun.associate_eip(account, old_id, job["request_id"] + "-undo-old"),
                lambda: _bound(_described(account, old_id), account), "回滚绑定旧 IP",
            )
        elif not _bound(old, account):
            raise ValueError("旧 IP 正在转换状态、已不存在或已绑定其他资源")
        _runtime(account, old_id, data["old_ip"], label="等待 ECS 恢复旧 IP")
        _step(job, f"已确认 ECS 恢复旧 IP {data['old_ip']}")
        for record in data.get("records", []):
            if record["name"] in data.get("attempted", []):
                _move_dns(job, record, config, rollback=True)
        restored = "已恢复旧 IP"
        if data.get("attempted"):
            restored += "及本次改动的解析"
        _save(job, reason=f"{data['reason']} / {restored}")

    if new_id:
        _save(job, "cleanup_new", warning="")
    else:
        _save(job, warning="")
        _finish(job, config, success=False)


def _cleanup(job: dict[str, Any], account: dict, config: dict[str, str]) -> None:
    data = job["data"]
    success = job["stage"] == "cleanup_old"
    if success and data.get("keep_old"):
        # 用户选的是「保留旧 IP」：旧 IP 只解绑、不释放，留在账号里当退路。
        # 它仍挂在原共享带宽包里（未绑定不占带宽），回退时直接绑回去即可。
        _step(job, f"旧 IP {data.get('old_ip')} 已保留（未释放），可在实例上回退或手动释放")
        _save(job, old_kept=True, warning="", summary=f"{data['old_ip']} → {data['new_ip']}（旧 IP 保留未释放）")
        if (repo.get_event(job["event_id"]) or {}).get("status") == "running":
            _finish(job, config, success=True)
        else:
            _save(job, "finished")
        return
    allocation_id = data["old_id" if success else "new_id"]
    label = "旧 IP" if success else "新 IP"
    event = repo.get_event(job["event_id"]) or {}
    try:
        _leave_package(job, account, allocation_id, "old" if success else "new")
        _step(job, f"正在释放{label}（{allocation_id}）")
        _release(account, allocation_id)
        _step(job, f"{label} 已释放（{allocation_id}）")
    except Exception as exc:  # noqa: BLE001
        warning = f"{label}（{allocation_id}）释放未确认，将自动重试：{_error(exc, config)}"
        if _bump_fail(job) >= MAX_CONSECUTIVE_FAILURES:
            _too_many_failures(job, config, warning)
            return
        _save(job, retry_at=int(time.time()) + 300, warning=warning)
        _step(job, warning)
        if event.get("status") == "running":
            _finish(job, config, success=success, stage=job["stage"])
        return
    _save(job, warning="", released=allocation_id)
    if event.get("status") == "running":
        _finish(job, config, success=success)
    else:
        detail = " / ".join(filter(None, (_detail(data, success), f"{label}已自动释放")))
        level = "warning" if _warnings(data) else "info" if success else "error"
        repo.update_event(job["event_id"], level=level, detail=detail)
        _save(job, "finished")


def _kept_source(server_id: int) -> tuple[dict[str, Any], dict[str, Any]]:
    """取最近一次「换完并保留旧 IP」的任务，作为回退/释放的起点。"""
    row = _latest(server_id)
    if row is None:
        raise ValueError("这台实例还没有更换 IP 的记录")
    job = _job(row)
    if job["stage"] != "finished":
        raise ValueError("此实例还有未完成的 IP 任务")
    if not job["data"].get("old_kept"):
        raise ValueError("旧 IP 已释放，没有可回退或释放的旧 IP")
    return job, job["data"]


def _start_action(server_id: int, stage: str, title: str) -> dict[str, Any]:
    """回退 IP / 释放 IP 都新起一条任务，复用原任务的 IP 与解析快照。"""
    job, data = _kept_source(server_id)
    server = repo.get_server(server_id)
    if server is None:
        raise ValueError("服务器不存在")
    payload = {
        "label": server["label"], "instance_id": server["instance_id"],
        "region_id": server["region_id"], "expected_ip": str(data.get("new_ip") or ""),
        "dry_run": settings.DRY_RUN, "access_key_hash": _access_key_hash(server),
        "old_id": data.get("old_id", ""), "old_ip": data.get("old_ip", ""),
        "new_id": data.get("new_id", ""), "new_ip": data.get("new_ip", ""),
        "records": data.get("records", []), "attempted": data.get("attempted", []),
        "bandwidth_package_id": data.get("bandwidth_package_id", ""),
        # 回退 / 释放的通知也要带带宽行，从原任务继承
        "bandwidth": data.get("bandwidth", ""), "package_bandwidth": data.get("package_bandwidth", ""),
        "source_event_id": job["event_id"], "old_kept": True,
        "action": stage.split("_")[0],
    }
    conn = db.connect()
    conn.execute("BEGIN IMMEDIATE")
    try:
        event_id = repo.add_event(
            KIND, messages.ev(title, messages.obj_server(server["label"])), "等待执行",
            server_id=server_id, status="running",
        )
        db.execute(
            "INSERT INTO eip_replacements(event_id,request_id,server_id,stage,data) VALUES (?,?,?,?,?)",
            (event_id, uuid.uuid4().hex, server_id, stage, json.dumps(payload, ensure_ascii=False)),
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    WAKE.set()
    return _public(_job(_latest(server_id)))


def request_rollback(server_id: int) -> dict[str, Any]:
    return _start_action(server_id, "rollback_old", "回退 IP 进行中")


def request_release_old(server_id: int) -> dict[str, Any]:
    return _start_action(server_id, "release_old", "释放 IP 进行中")


def _rollback_kept(job: dict[str, Any], account: dict, config: dict[str, str]) -> None:
    """把旧 IP 绑回去、新 IP 解绑，再交给 rollback_cleanup 释放新 IP。

    每一步都先看云端现状再动手，所以中断后重跑不会重复解绑/绑定。
    """
    data = job["data"]
    old_id, old_ip = data.get("old_id"), data.get("old_ip")
    new_id, new_ip = data.get("new_id"), data.get("new_ip")
    if not old_id or not new_id:
        raise ValueError("缺少旧 IP 或新 IP 的记录，无法回退")
    old = _described(account, old_id)
    if old is None:
        raise ValueError("旧 IP 已不存在，无法回退")
    if not _bound(old, account):
        if not _free(old):
            raise ValueError("旧 IP 已被其他资源占用，无法回退")
        new = _described(account, new_id)
        if new is None or not _bound(new, account):
            raise ValueError("新 IP 当前未绑定到这台实例，回退操作已中止")
        _save(job, pending="detach", pending_since=int(time.time()))
        _step(job, f"正在解绑新 IP {new_ip}")
        _write_and_wait(
            job, lambda: aliyun.unassociate_eip(account, new_id, job["request_id"] + "-undo-new"),
            lambda: _free(_described(account, new_id)), "解绑新 IP",
        )
        _save(job, pending="attach", pending_since=int(time.time()))
        _wait_instance_detached(account, new_id)
        _step(job, f"正在重新绑定旧 IP {old_ip}")
        _write_and_wait(
            job, lambda: aliyun.associate_eip(account, old_id, job["request_id"] + "-undo-old"),
            lambda: _bound(_described(account, old_id), account), "重新绑定旧 IP",
        )
        _save(job, pending="")
    _runtime(account, old_id, old_ip, label="等待 ECS 恢复旧 IP")
    _step(job, f"已确认 ECS 公网 IP 恢复为 {old_ip}")
    # 回退也要在事件和通知里留下解析的去向：这一轮重新记 outcomes，
    # 不继承上一次更换时那份（那批是「改到新 IP」的结果，跟这次方向相反）。
    # dns_changed 同理要清空，否则概览会拿上一轮「改到新 IP」的记录说「已更新」。
    outcomes: dict[str, str] = {}
    _save(job, dns_changed=[])
    for record in data.get("records", []):
        if record["name"] not in data.get("attempted", []):
            continue
        try:
            _move_dns(job, record, config, rollback=True)
            outcomes[record["name"]] = ""
        except Exception as exc:  # noqa: BLE001
            error = _error(exc, config)
            outcomes[record["name"]] = error
            warning = f"解析恢复失败 {record['name']}：{error}"
            _step(job, warning)
            _save(job, dns_warning=warning)
    if outcomes:
        _save(job, dns_outcomes=outcomes)
    _save(job, "rollback_cleanup", summary=f"{new_ip} → {old_ip}", warning="")
    _step(job, "正在收尾：释放本次换上的新 IP")


def _rollback_cleanup(job: dict[str, Any], account: dict, config: dict[str, str]) -> None:
    data = job["data"]
    new_id = data.get("new_id")
    if new_id:
        try:
            _leave_package(job, account, new_id, "new")
            _step(job, f"正在释放新 IP（{new_id}）")
            _release(account, new_id)
            # 收尾这一步必须有回执：_release 内部已经等到「查不到这张 IP」才返回，
            # 但日志里只留下「正在释放」，弹窗停在最后一句像是被截断了。
            _step(job, f"新 IP 已释放（{new_id}），回退完成")
        except Exception as exc:  # noqa: BLE001
            warning = f"新 IP（{new_id}）释放未确认，将自动重试：{_error(exc, config)}"
            if _bump_fail(job) >= MAX_CONSECUTIVE_FAILURES:
                _too_many_failures(job, config, warning)
                return
            _save(job, retry_at=int(time.time()) + 300, warning=warning, old_kept=False)
            _step(job, warning)
            if (repo.get_event(job["event_id"]) or {}).get("status") == "running":
                _finish(job, config, success=True, stage=job["stage"])
            return
    _save(job, warning="", old_kept=False, released=new_id)
    if (repo.get_event(job["event_id"]) or {}).get("status") == "running":
        _finish(job, config, success=True)
    else:
        _save(job, "finished")


def _release_kept(job: dict[str, Any], account: dict, config: dict[str, str]) -> None:
    """手动释放「保留下来」的旧 IP：先出共享带宽包，再释放。"""
    data = job["data"]
    old_id, old_ip = data.get("old_id"), data.get("old_ip")
    if not old_id:
        raise ValueError("缺少旧 IP 记录，无法释放")
    row = _described(account, old_id)
    if row is not None:
        if not _free(row):
            raise ValueError("旧 IP 已不是未绑定状态，暂不释放")
        _leave_package(job, account, old_id, "old")
        _step(job, f"正在释放旧 IP（{old_id}）")
        _release(account, old_id)
        _step(job, f"旧 IP 已释放（{old_id}），本次更换已结束")
    _save(job, warning="", old_kept=False, released=old_id, summary=f"已释放旧 IP {old_ip}")
    if (repo.get_event(job["event_id"]) or {}).get("status") == "running":
        _finish(job, config, success=True)
    else:
        _save(job, "finished")


def _run(job: dict[str, Any]) -> None:
    config = repo.get_settings()
    data = job["data"]
    if data["dry_run"] != settings.DRY_RUN:
        _defer(job, config, "运行模式已变更，恢复原来的 DRY_RUN 设置后可继续处理", seconds=300)
        return
    try:
        account = repo.get_server(job["server_id"], decrypt_secret=True)
        if account is None or any(account[key] != data[key] for key in ("instance_id", "region_id")):
            raise ValueError("实例登记已变更，请恢复原地域和实例 ID")
        if _access_key_hash(account) != data["access_key_hash"]:
            raise ValueError("实例的 AccessKey ID 已变更，请恢复提交任务时的 AccessKey ID")
    except ValueError as exc:
        if job["stage"] in ("queued", "preparing"):
            _save(job, reason=_error(exc, config))
            _step(job, data["reason"])
            _finish(job, config, success=False)
        else:
            _defer(job, config, _error(exc, config), seconds=300)
        return
    if job["stage"] in ("queued", "preparing"):
        try:
            _save(job, "preparing")
            _switch(job, account)
        except Exception as exc:  # noqa: BLE001
            reason = _error(exc, config)
            _step(job, f"更换失败：{reason}")
            _save(job, "reverting", reason=reason)
    elif job["stage"] in ("allocating", "switching"):
        reason = "运行中断，正在恢复旧 IP 并清理本次申请的资源"
        _step(job, reason)
        _save(job, "reverting", reason=reason)
    if job["stage"] == "reverting":
        try:
            _rollback(job, account, config)
        except Exception as exc:  # noqa: BLE001
            _defer(job, config, f"恢复尚未确认，将自动重试：{_error(exc, config)}")
    if job["stage"] == "sync_dns":
        try:
            _sync_dns(job, account, config)
        except Exception as exc:  # noqa: BLE001
            warning = f"DDNS 更新未完成：{_error(exc, config)}"
            _step(job, warning)
            log.warning("%s", warning)
            _save(job, "cleanup_old", dns_warning=warning, warning="")
        else:
            _save(job, "cleanup_old", warning="")
    if job["stage"] in ("cleanup_old", "cleanup_new"):
        _cleanup(job, account, config)
    if job["stage"] == "rollback_old":
        try:
            _rollback_kept(job, account, config)
        except Exception as exc:  # noqa: BLE001
            _defer(job, config, f"回退旧 IP 尚未完成，将自动重试：{_error(exc, config)}")
            return
    if job["stage"] == "rollback_cleanup":
        _rollback_cleanup(job, account, config)
    if job["stage"] == "release_old":
        try:
            _release_kept(job, account, config)
        except Exception as exc:  # noqa: BLE001
            _defer(job, config, f"释放旧 IP 尚未完成，将自动重试：{_error(exc, config)}")


def process_one() -> bool:
    """调度线程推进一个操作。容器重启后会重新扫描 SQLite 中未收尾的资源。"""
    global _exclusive
    with _gate:
        if _readers or _exclusive:
            return False
        row = db.query_one(
            "SELECT * FROM eip_replacements WHERE stage<>'finished' AND retry_at<=? "
            "ORDER BY CASE WHEN stage IN ('allocating','switching','reverting','sync_dns') THEN 0 "
            "WHEN stage IN ('queued','preparing') THEN 1 ELSE 2 END, event_id LIMIT 1",
            (int(time.time()),),
        )
        if row is None:
            return False
        _exclusive = True
    try:
        _run(_job(row))
        return True
    finally:
        with _gate:
            _exclusive = False
