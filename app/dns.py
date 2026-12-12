"""DNS 记录与绑定。

这里是「域名 → 机器」的唯一出入口。规则只有一条：**绑定必须是显式的**。

以前是「没指定就用第一条记录」，结果两条保活任务、两个换班组会抢着往同一个域名上写，
谁最后跑完谁说了算 —— 这就是瞎绑。现在没绑的记录一律不动，界面上也明说「未绑定」。

三层分工：
  ddns.py   只跟 Cloudflare 说话（查 Zone、找 Record ID、PUT A 记录）
  dns.py    管绑定关系、谁该指向哪个 IP、什么时候需要更新（本文件）
  shift.py  换班/保活跑到该同步的时机时调 sync_record()，拿回状态塞进通知
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from . import ddns, messages, repo

log = logging.getLogger("cdt-management.dns")

TARGET_SERVER = "server"
TARGET_GROUP = "group"
TARGET_BALANCE = "balance"
TARGET_NONE = ""

STATUS_UNBOUND = "⏸ 未绑定"
# 概览摘要里统一带「DDNS」前缀（`✅ DDNS已同步（…）` / `⏸ DDNS未绑定`），
# 事件列表收起时那一行能直接看出是哪一项没绑；详情和通知仍用短句。
STATUS_UNBOUND_BRIEF = "⏸ DDNS未绑定"
STATUS_DISABLED_BRIEF = "⏸ DDNS未启用"
STATUS_IDLE = "⏸ 目标未运行"
STATUS_NO_IP = "⚠️ 目标没有公网 IP"

STATE_UNBOUND = "unbound"
STATE_IDLE = "idle"
STATE_PENDING = "pending"
STATE_SYNCED = "synced"
STATE_ERROR = "error"

# 一条记录同步失败后，这么多秒内不再重试。
# `ddns.sync` 内部本身就有多次重试，多条坏记录会让每分钟的对账被拖成几十秒；
# 失败原因（❌/⚠️）已经写在记录上，冷却期内界面上照样看得见，不需要反复打接口。
_RETRY_COOLDOWN = 120

# 中间态：机器在动（正在起来/正在停），别急着判「没在跑」
_TRANSIENT_STATUS = {"Starting", "Pending", "Stopping"}


@dataclass
class DDNSReport:
    """一次同步的三个说法，各用各的场合。

    detail  事件详情里的一行：带前后 IP，能看出到底改没改
    brief   事件概览/收尾摘要：一句话结论
    status  原来的汇总状态（✅ 已同步 / ❌ 更新失败…），**通知里用它**，
            保持和以前一样简洁，不夹带「已更新/未变化」
    """

    detail: str
    brief: str
    status: str
    results: list[ddns.DDNSResult] = field(default_factory=list)


def normalize(name: str | None) -> str:
    return (name or "").strip()


# --------------------------------------------------------------------------
# 登记：设置里的记录名 ⇄ dns_records 表
# --------------------------------------------------------------------------

def sync_registry(config: dict[str, str]) -> None:
    """把设置里的记录名同步进表里，设置里删掉的就从表里删掉。"""
    # 配置读不懂（不是列表、或混了非域名）时绝不能往下走：下面那段会把
    # 「不在名单里」的行连同 target 一起删光，用户从此不再有 DDNS。
    # 注意区分「读不懂」(None) 和「用户清空」(空列表)：后者该删就删。
    if ddns.parse_records(config) is None:
        log.warning(
            "DDNS 记录名配置无法解析，保留现有绑定不动：%r",
            (config.get("ddns_records") or "")[:80],
        )
        return
    names = ddns.records(config)
    keep = set(names)
    for name in names:
        repo.ensure_dns_record(name)
    for row in repo.list_dns_records():
        if row["record"] not in keep:
            repo.delete_dns_record(row["record"])


def adopt_legacy(config: dict[str, str]) -> None:
    """老版本把域名直接存在换班组上，没有绑定表。启动时接过来，只接没绑过的。"""
    names = {name.lower() for name in ddns.records(config)}
    for group in repo.list_groups():
        legacy = normalize(group.get("ddns_record"))
        if not legacy:
            continue
        if legacy.lower() not in names:
            # 设置里已经没有这个名字了，说明是升级前删掉的残留
            continue
        row = repo.get_dns_record(legacy)
        if row is not None and row.get("target_kind"):
            continue
        if repo.dns_record_of(TARGET_GROUP, int(group["id"])):
            continue
        repo.bind_dns_record(legacy, TARGET_GROUP, int(group["id"]))
        log.info("接手换班组「%s」的域名 %s", group.get("name"), legacy)


def _editable_records(config: dict[str, str]) -> list[str]:
    """加/删记录时用来当基底的旧列表。

    这两个入口都是「读出旧列表 → 改一项 → 整体写回」。基底若因为配置读不懂而
    退化成空列表，写回就等于把其它域名连同绑定一起删了 —— 所以读不懂时直接拒绝，
    让用户先把 ddns_records 修好。
    """
    if ddns.parse_records(config) is None:
        raise ValueError("记录名配置读不懂（ddns_records 不是合法列表），请先修好再改")
    return ddns.records(config)


def add_record(name: str, config: dict[str, str]) -> str:
    name = normalize(name)
    if not name:
        raise ValueError("域名不能为空")
    if any(ch.isspace() for ch in name):
        raise ValueError("域名不能带空格")
    if "." not in name:
        raise ValueError("域名至少要有一层，形如 cdt.example.com")

    names = _editable_records(config)
    if name.lower() not in {item.lower() for item in names}:
        names.append(name)
    repo.set_settings(
        {
            "ddns_records": json.dumps(names, ensure_ascii=False),
            # 老字段留个镜像，仅为了降级回旧版本时还能读
            "ddns_record": names[0] if names else "",
        }
    )
    repo.ensure_dns_record(name)
    return name


def remove_record(name: str, config: dict[str, str]) -> None:
    name = normalize(name)
    names = [item for item in _editable_records(config) if item.lower() != name.lower()]
    repo.set_settings(
        {
            "ddns_records": json.dumps(names, ensure_ascii=False),
            "ddns_record": names[0] if names else "",
        }
    )
    repo.delete_dns_record(name)


# --------------------------------------------------------------------------
# 目标解析
# --------------------------------------------------------------------------

def _servers() -> dict[int, dict[str, Any]]:
    return {int(server["id"]): server for server in repo.list_servers()}


def _group_runner(group_id: int, now_ts: float, servers: dict[int, dict[str, Any]]) -> dict[str, Any] | None:
    """换班组此刻真正在跑哪台。

    故障转移、人工换班都会让「实际当班」不同于时钟排出来的那台，统一交给
    shift.actual_duty 判定 —— 以前这里只认 failover，手动换完班域名框还挂在
    已经停机的那台机器卡片上（用户截图里的现象）。
    """
    from . import shift  # 延迟导入：shift 反过来要用本模块，顶层导入会成环

    group = repo.get_group(group_id)
    if group is None:
        return None
    picked = shift.actual_duty(group, now_ts)
    if not picked:
        return None
    return servers.get(int(picked[0]["server_id"]))


def target_info(
    kind: str,
    target_id: int,
    servers: dict[int, dict[str, Any]] | None = None,
    now_ts: float | None = None,
) -> dict[str, Any] | None:
    """绑定的目标现在是什么样：叫什么、在不在跑、当前 IP 是多少。"""
    if not kind or not target_id:
        return None
    servers = servers if servers is not None else _servers()
    now_ts = time.time() if now_ts is None else now_ts

    if kind == TARGET_SERVER:
        server = servers.get(int(target_id))
        if server is None:
            return None
        return {
            "kind": TARGET_SERVER,
            "id": int(target_id),
            "label": server.get("label") or f"#{target_id}",
            "status": server.get("instance_status") or "Unknown",
            "running": (server.get("instance_status") == "Running"),
            "ip": (server.get("public_ip") or "").strip(),
        }

    if kind == TARGET_GROUP:
        group = repo.get_group(int(target_id))
        if group is None:
            return None
        runner = _group_runner(int(target_id), now_ts, servers)
        return {
            "kind": TARGET_GROUP,
            "id": int(target_id),
            "label": group.get("name") or f"#{target_id}",
            "status": (runner or {}).get("instance_status") or "Unknown",
            "running": bool(runner) and runner.get("instance_status") == "Running",
            "ip": ((runner or {}).get("public_ip") or "").strip(),
            "duty": (runner or {}).get("label") or "",
        }

    if kind == TARGET_BALANCE:
        group = repo.get_balance_group(int(target_id))
        if group is None:
            return None
        state = repo.get_balance_state(int(target_id)) or {}
        runner = servers.get(int(state.get("duty_server_id") or 0))
        return {
            "kind": TARGET_BALANCE,
            "id": int(target_id),
            "label": group.get("name") or f"#{target_id}",
            "status": (runner or {}).get("instance_status") or "Unknown",
            "running": bool(runner) and runner.get("instance_status") == "Running",
            "ip": ((runner or {}).get("public_ip") or "").strip(),
            "duty": (runner or {}).get("label") or "",
        }

    return None


def desired_ip(target: dict[str, Any] | None) -> str:
    """这个目标现在该被解析到哪个 IP。没在跑就不该动解析，返回空串。"""
    if not target or not target.get("running"):
        return ""
    ip = str(target.get("ip") or "").strip()
    return ip if ddns.is_public_ipv4(ip) else ""


def is_failure(status: str) -> bool:
    """这条状态算不算失败（❌ / ⚠️ 开头）。⏸ 是「没做事」，不算失败。"""
    text = str(status or "")
    return text.startswith("❌") or text.startswith("⚠️")


def is_success(text: str) -> bool:
    """汇总文案是否整体成功：只要混进一条 ❌ / ⚠️ 就不算。

    combine_status 拼出来的「✅ 已同步 / ❌ 更新失败」开头也是 ✅，
    单看前缀会把它当成功，这里把整串都扫一遍。
    """
    text = str(text or "")
    return text.startswith("✅") and "❌" not in text and "⚠️" not in text


def state_of(row: dict[str, Any], target: dict[str, Any] | None) -> str:
    if target is None:
        return STATE_UNBOUND
    live = desired_ip(target)
    if not live:
        # 「在跑但公网 IP 还没拿到」（EIP 还没绑上 / 刚启动）跟「没在跑」是两件事：
        # 以前都判成 idle，界面写「目标未运行」，人看着像机器挂了，实际马上就绪。
        if target.get("running") or str(target.get("status") or "") in _TRANSIENT_STATUS:
            return STATE_PENDING
        return STATE_IDLE
    last = str(row.get("last_ip") or "")
    status = str(row.get("last_status") or "")
    # 失败优先判：失败路径故意保留上次成功的 IP（界面上要能看出「现在指向旧地址」），
    # 于是 last 永远不等于 live —— 先比 IP 就会把失败降级成「待同步」，错误详情看不见。
    if is_failure(status):
        return STATE_ERROR
    if last == live and status.startswith("✅"):
        return STATE_SYNCED
    return STATE_PENDING


# --------------------------------------------------------------------------
# 同步
# --------------------------------------------------------------------------

def sync_record(
    record: str,
    config: dict[str, str],
    ip: str | None = None,
    force: bool = False,
    verify: bool = False,
) -> ddns.DDNSResult:
    """把某条记录同步到它该指向的 IP。

    ip 留空时自己算（目标没在跑就不同步）。换班/保活那边已经知道 IP，直接传进来。

    verify=True 时去 Cloudflare 查一次真实值再决定要不要改（开机/换班这些关键时刻）；
    默认 False 走本地缓存判断，巡检对账不会因此多打请求。
    """
    record = normalize(record)
    if not record:
        return ddns.DDNSResult(STATUS_UNBOUND)
    row = repo.get_dns_record(record)
    if row is None:
        return ddns.DDNSResult(STATUS_UNBOUND, f"{record} 不在记录名列表里")

    if ip is not None and not ip:
        # 调用方明确给了空 IP（实例刚起、EIP 还没分配）：这一轮不同步，也**不要**
        # 按失败把 last_status 覆盖成「IP 无效」——上次的「✅ 已同步」还要留着，
        # 下一轮拿到真实 IP 再改。以前空串会一路走到 ddns.sync，界面开始报假异常。
        return ddns.DDNSResult(STATUS_NO_IP, "实例还没有可用的公网 IP", ip="")

    if ip is None:
        target = target_info(row.get("target_kind") or "", int(row.get("target_id") or 0))
        if target is None:
            repo.set_dns_state(record, row.get("last_ip") or "", STATUS_UNBOUND)
            return ddns.DDNSResult(STATUS_UNBOUND, f"{record} 还没绑定", ip="")
        ip = desired_ip(target)
        if not ip:
            status = STATUS_NO_IP if target.get("running") else STATUS_IDLE
            repo.set_dns_state(record, row.get("last_ip") or "", status)
            return ddns.DDNSResult(status, f"{target.get('label')} 没有可用的公网 IP", ip="")

    # 每条记录自己的「上次同步到哪」，不能借用全局那一个，否则会互相覆盖
    scoped = {
        **config,
        "ddns_last_ip": row.get("last_ip") or "",
        "ddns_last_status": row.get("last_status") or "",
    }
    result = ddns.sync(ip, scoped, force=force, record=record, verify=verify)
    if result.status in (ddns.STATUS_SYNCED, ddns.STATUS_UNCHANGED):
        # IP 和状态都没变就别写库。last_at 的语义是「上次真正同步的时间」，
        # 不是「上次检查的时间」：换班引擎每轮结算都会来问一次（IP 未变时
        # ddns.sync 直接返回 UNCHANGED，一个请求都不发），无条件写库会让界面
        # 永远显示「刚刚」，看着像解析被每分钟改写一遍，实际啥也没干。
        # force=True（手动「立即同步」）例外：用户点了按钮，时间戳就得动。
        unchanged = (row.get("last_ip") or "") == ip and (
            row.get("last_status") or ""
        ) == result.status
        if force or not unchanged:
            # verify 查完发现 CF 上本来就对：这是「纠正本地缓存」，不是真的写过
            # Cloudflare，时间戳得留着，否则界面又会跳到「刚刚」，跟事件里
            # 「IP 未变化」自相矛盾。
            keep_at = None
            if verify and not force and not result.changed:
                keep_at = row.get("last_at") or None
            repo.set_dns_state(record, ip, result.status, at=keep_at)
        # 成功后清掉失败去重标记（含手动「立即同步」这条路径），
        # 否则下一次真失败时会被历史标记压住，界面不再提醒
        repo.clear_flags_like(f"dns_fail:{record}:")
    else:
        # 失败时保留上次成功的 IP **与时间**：「现在解析到哪」「上次真同步是什么
        # 时候」都得能看出来是旧的。以前不传 at，last_at 被刷成当前时刻，界面显示
        # 「刚刚」但状态是失败，跟事件里的原因自相矛盾。
        repo.set_dns_state(
            record,
            row.get("last_ip") or "",
            result.status,
            at=int(row.get("last_at") or 0),
        )
    return result


def combine_status(statuses: list[str]) -> str:
    """多条记录的结果压成一句话，塞进事件进度和通知里的「DDNS：…」。"""
    if not statuses:
        return STATUS_UNBOUND
    unique = list(dict.fromkeys(statuses))
    if len(unique) == 1:
        return unique[0] if len(statuses) == 1 else f"{unique[0]}（{len(statuses)} 条）"
    # 结果不一致时逐条列出来，别用一个「已同步」盖掉某条的失败
    return " / ".join(unique)


def sync_target_full(
    kind: str,
    target_id: int,
    config: dict[str, str],
    ip: str | None = None,
    force: bool = False,
    verify: bool = False,
) -> tuple[list[str], list[ddns.DDNSResult]]:
    """同 sync_target，但把每条记录的完整结果带回来（详情要写前后 IP）。"""
    names = repo.dns_records_of(kind, int(target_id or 0))
    if not names:
        return [], []
    results = [
        sync_record(name, config, ip=ip, force=force, verify=verify) for name in names
    ]
    return names, results


def sync_target(
    kind: str,
    target_id: int,
    config: dict[str, str],
    ip: str | None = None,
    force: bool = False,
    verify: bool = False,
) -> tuple[list[str], list[str]]:
    """把这个目标绑定的**全部**记录同步一遍，返回 (记录名列表, 每条的状态列表)。

    一台机器可以挂好几个域名，开机时它们都得跟着指向这台机器；
    换班组同理，轮到谁当班就把它绑的每一条都指过去。
    文案用 combine_status() 汇总，多个目标合并同步时也能把状态拼在一起。
    """
    names, results = sync_target_full(
        kind, target_id, config, ip=ip, force=force, verify=verify
    )
    return names, [result.status for result in results]


def report(names: list[str], results: list[ddns.DDNSResult]) -> DDNSReport:
    """一次同步的三种说法：详情（前后 IP）、概览（改没改）、通知（保持简洁）。

    概览按用户的写法固定成「✅ DDNS已同步（已更新）」/「（IP 未变化）」；
    通知仍用 status（`✅ 已同步`），不夹带括号说明，保持短。
    """
    if not results:
        return DDNSReport(STATUS_UNBOUND, STATUS_UNBOUND_BRIEF, STATUS_UNBOUND, [])

    status = combine_status([result.status for result in results])
    # 有失败就照旧把原因摆出来，不包装成「已同步（…）」
    if not is_success(status):
        return DDNSReport(status, status, status, results)

    changed = [result for result in results if result.changed]
    if len(changed) == len(results):
        brief = "✅ DDNS已同步（已更新）"
    elif not changed:
        brief = "✅ DDNS已同步（IP 未变化）"
    else:
        brief = (
            f"✅ DDNS已同步（已更新 {len(changed)} 条 / "
            f"未变化 {len(results) - len(changed)} 条）"
        )

    multi = len(names) > 1
    parts: list[str] = []
    for index, result in enumerate(results):
        name = names[index] if index < len(names) else ""
        prefix = f"{name} " if multi and name else ""
        if result.changed:
            # 第一次指向没有「旧值」，写成「首次指向」比留一个空箭头清楚
            parts.append(
                f"{prefix}{result.previous} → {result.ip}"
                if result.previous
                else f"{prefix}{result.ip}（首次指向）"
            )
        else:
            parts.append(f"{prefix}{result.ip}（IP 未变化）")

    detail = f"{ddns.STATUS_SYNCED} " + "、".join(parts)
    return DDNSReport(detail, brief, status, results)


def no_sync_report(config: dict[str, str]) -> DDNSReport:
    """这一步没有可同步的东西时的统一说法：DDNS 关着 → 未启用，开着没绑 → 未绑定。

    事件概览里 DDNS 那一段必须始终在：「运行中」和「运行中 / ✅ DDNS已同步（…）」
    两种形状混在一个列表里，用户分不清是没绑域名还是漏写了。这里只拼文案，
    不碰记录状态、不打接口 —— DDNS 关着时更不能走 sync_record，它会顺手把
    记录的 last_status 刷成「未启用」，DNS 页开始报假状态。
    """
    if config.get("ddns_enabled") != "1":
        return DDNSReport(
            ddns.STATUS_DISABLED, STATUS_DISABLED_BRIEF, ddns.STATUS_DISABLED, []
        )
    return DDNSReport(STATUS_UNBOUND, STATUS_UNBOUND_BRIEF, STATUS_UNBOUND, [])


# 换班进行中，巡检让位多久（秒）。
# 换班本身最多 10 分钟就该结算完（超时会报「换班超时」），这里给到 15 分钟：
# 正常换班全程由结算统一写解析；真要卡死（非当班一直停不下来），超过这个时长
# 就由巡检接手，不能让域名长期指着已经停掉的旧机器。
_SHIFT_DNS_HOLD = 15 * 60


def _shift_events(kind: str, target_id: int) -> list[dict[str, Any]]:
    """这个目标身上还挂着哪些「进行中」的换班事件。"""
    if not target_id:
        return []

    from . import balance, shift  # 延迟导入：这两个模块反过来要用本模块

    if kind == TARGET_BALANCE:
        # 均衡组切换时同样要占住解析：结算那一步由 balance 自己同步并写清前因
        return repo.running_events(int(target_id), balance.RUNNING_EVENT_KINDS)

    if kind == TARGET_GROUP:
        group_ids = [int(target_id)]
        balance_ids: list[int] = []
    elif kind == TARGET_SERVER:
        # 这台机器自己绑的域名，换班 / 均衡时也会被一起指过去
        group_ids = shift.groups_of_server(int(target_id))
        balance_ids = balance.groups_of_server(int(target_id))
    else:
        return []
    # failover / shift_failover：当班超限或起不来时，事件 kind 会在转移过程中
    # 被改写成这两个。漏掉它们，转移期间巡检会以为「没在换班」，抢在换班事件
    # 之前单独把域名指过去，还多记一条 DNS 事件。
    kinds = ("shift_done", "manual", "group_new", "failover", "shift_failover")
    events: list[dict[str, Any]] = []
    for group_id in group_ids:
        events.extend(repo.running_events(group_id, kinds))
    for group_id in balance_ids:
        events.extend(repo.running_events(group_id, balance.RUNNING_EVENT_KINDS))
    return events


def _shift_busy(kind: str, target_id: int) -> bool:
    """这个目标是不是正处在一次换班里（换班事件自己会记 DDNS 那一步）。

    换班过程中当班机的 IP 变了，巡检也会发现「解析对不上」并同步。这次同步的结果
    不该再单开一条「xxx：解析已更新」事件 —— 用户点开换班事件时看到旁边还挂着
    一条 DNS 事件，读不出两者是一次操作。此时交给换班事件在「DDNS：…」那一步里
    写清楚前后 IP（由 report() 按 Cloudflare 的实际值生成）。
    """
    return bool(_shift_events(kind, target_id))


def _shift_hold(kind: str, target_id: int, now_ts: float | None = None) -> bool:
    """换班还在进行、且没有卡死：这一刻巡检**不要动解析**。

    只压事件是不够的。巡检抢在结算前把记录改动，结算那一轮去 Cloudflare 一看
    「已经对了」，事件里只能写「IP 未变化」—— 域名明明刚跟着机器换过，用户看到
    的却像没动（1.3.8 把这句话加进概览之后，一眼就能看出不对劲）。
    所以换班期间解析一律留给结算去改：它按 Cloudflare 的真实值决定改不改，并把
    「旧 IP → 新 IP」写进详情。超过 _SHIFT_DNS_HOLD 视为换班卡死，巡检接手。
    """
    events = _shift_events(kind, target_id)
    if not events:
        return False
    now = time.time() if now_ts is None else now_ts
    return any(now - float(event.get("ts") or 0) < _SHIFT_DNS_HOLD for event in events)


def reconcile(config: dict[str, str], force: bool = False) -> list[dict[str, Any]]:
    """巡检所有绑定：目标在跑、但 IP 跟上次不一样时才真打接口。

    稳定的机器这里一次网络请求都不会发，所以放在每分钟的对账里也不心疼。
    """
    if config.get("ddns_enabled") != "1":
        return []

    from . import eip  # 延迟导入：eip 反过来要用本模块

    sync_registry(config)
    servers = _servers()
    blocked = eip.pending_ids(critical=True)
    now_ts = time.time()
    results: list[dict[str, Any]] = []

    for row in repo.list_dns_records():
        kind = row.get("target_kind") or ""
        target_id = int(row.get("target_id") or 0)
        if not kind or eip.target_pending(kind, target_id, blocked):
            # 目标正在换 EIP：它的 IP 正在变，这时候同步只会写进中间态
            continue
        record = str(row["record"])
        target = target_info(kind, int(row.get("target_id") or 0), servers, now_ts)
        if target is None:
            continue
        live = desired_ip(target)
        if not live:
            continue
        if not force and live == (row.get("last_ip") or "") and (row.get("last_status") or "").startswith("✅"):
            continue
        # 刚失败过的记录先冷静一会儿：坏记录（记录名被删、Token 过期）每轮都重试
        # 只会把 60 秒的巡检拖长。手动「立即同步」force=True，不受此限。
        if not force:
            cooled = repo.flag_age(f"dns_retry:{record}")
            if 0 <= cooled < _RETRY_COOLDOWN:
                continue
            # 换班进行中（且没卡死）：解析交给换班结算统一改。抢在结算前同步的话，
            # 结算去 Cloudflare 核对时值已经对了，事件只能写「IP 未变化」。
            if _shift_hold(kind, int(row.get("target_id") or 0), now_ts):
                continue

        previous = row.get("last_ip") or ""
        result = sync_record(record, config, ip=live, force=force)
        results.append(
            {"record": record, "target": target.get("label"), "ip": live, "status": result.status}
        )
        if result.status in (ddns.STATUS_SYNCED, ddns.STATUS_UNCHANGED):
            repo.clear_flag(f"dns_retry:{record}")
            # 这次成功了就把这条记录历史上所有失败标记清掉。
            # 以前只清「当前这种失败」的标记，换一种失败方式时旧的告警标记永远留着，
            # 同一类失败第二次出现就不再提醒了。注意要在「IP 变了」分支之前清，
            # 否则恢复后的第一次成功走的正是那条路，标记留在原地。
            repo.clear_flags_like(f"dns_fail:{record}:")
            if previous != live and not _shift_busy(kind, int(row.get("target_id") or 0)):
                repo.add_event(
                    "dns",
                    messages.ev("DNS 记录已更新", messages.obj_server(record)),
                    f"已更新 / {previous or '—'} → {live}（{target.get('label')}）",
                )
        else:
            # 同一类失败不要每分钟刷一条
            flag = f"dns_fail:{record}:{result.status}"
            if not repo.get_flag(flag):
                repo.set_flag(flag)
                repo.add_event(
                    "error",
                    messages.ev(result.status, messages.obj_server(record)),
                    result.detail or target.get("label") or "",
                    level="warning",
                )
            # 冷却计时从现在开始：这段时间内不再为这条记录打接口。
            # set_flag 是 ON CONFLICT DO NOTHING，必须先清再置：否则 created_at
            # 停在**第一次**失败的时刻，120 秒后判定永远过期，每轮巡检都重试，
            # 注释承诺的冷却等于只生效一次。
            repo.clear_flag(f"dns_retry:{record}")
            repo.set_flag(f"dns_retry:{record}")
    return results


# --------------------------------------------------------------------------
# 绑定
# --------------------------------------------------------------------------

def bind(record: str, kind: str, target_id: int, config: dict[str, str] | None = None) -> dict[str, Any]:
    record = normalize(record)
    if record == "":
        raise ValueError("域名不能为空")
    if repo.get_dns_record(record) is None:
        raise ValueError(f"{record} 不在记录名列表里，请先在设置里添加")
    if kind in ("", None):
        repo.bind_dns_record(record, TARGET_NONE, 0)
        # 解绑后清掉残留的解析状态，界面别再把旧 IP 显示成「当前解析」
        repo.set_dns_state(record, "", "")
        return {"record": record, "target": None}

    if kind not in (TARGET_SERVER, TARGET_GROUP, TARGET_BALANCE):
        raise ValueError("只能绑定到服务器、换班组或均衡组")
    if kind == TARGET_SERVER and repo.get_server(int(target_id)) is None:
        raise ValueError("服务器不存在")
    if kind == TARGET_GROUP and repo.get_group(int(target_id)) is None:
        raise ValueError("换班组不存在")
    if kind == TARGET_BALANCE and repo.get_balance_group(int(target_id)) is None:
        raise ValueError("均衡组不存在")

    # 一条记录只属于一个目标；但一个目标可以挂多条记录 —— 换机器只是把这一条挪走，
    # 目标身上其它域名原样留着（以前这里会把同目标的另一条松掉）。
    repo.bind_dns_record(record, kind, int(target_id))
    target = target_info(kind, int(target_id))
    label = (target or {}).get("label") or f"#{target_id}"
    records = repo.dns_records_of(kind, int(target_id))
    result: dict[str, Any] = {"record": record, "target": target, "records": records}

    # 绑完立刻同步一次：用户刚把域名指到这台机器/这个换班组，不该等到下一轮
    # 巡检（最长一分钟）才生效。目标没在跑就只写状态，不硬塞 IP。
    synced: ddns.DDNSResult | None = None
    if config is not None and config.get("ddns_enabled") == "1":
        synced = sync_record(record, config)
        result["sync"] = {"status": synced.status, "detail": synced.detail, "ip": synced.ip}

    # 概览和详情统一带「DDNS」：概览用 brief（✅ DDNS已同步（已更新）），
    # 详情写带前后 IP 的那一行，与换班结算、保活拉起、手动开机同一套写法。
    # 以前写「绑定后立即同步：✅ 已同步」，列表里这一条和其他事件对不上。
    summary = f"已指向 {label}"
    if len(records) > 1:
        summary += f"（该目标现有 {len(records)} 条记录）"
    synced_report = report([record], [synced]) if synced is not None else None
    if synced_report is not None:
        summary += f" / {synced_report.brief}"
    # detail 留空：一次性事件会把 detail 按行拆成过程条目，这里概览和过程要分开写
    # —— 概览是「已指向 X / ✅ DDNS已同步（…）」，过程第一步只写「已指向 X」。
    event_id = repo.add_event("dns", messages.ev("DNS 绑定已更新", record), "")
    repo.add_event_progress(event_id, f"已指向 {label}")
    if synced_report is not None:
        repo.add_event_progress(event_id, f"DDNS：{synced_report.detail}")
    repo.update_event(event_id, detail=summary)
    return result


# --------------------------------------------------------------------------
# 界面快照
# --------------------------------------------------------------------------

def snapshot(config: dict[str, str], now_ts: float | None = None) -> dict[str, Any]:
    # 只读：记录名与表的同步在启动（main）和保存设置时做，
    # 否则每次打开 DNS 页（GET）都会写一次库。
    servers = _servers()
    now_ts = time.time() if now_ts is None else now_ts

    records = []
    for row in repo.list_dns_records():
        record = str(row["record"])
        target = target_info(row.get("target_kind") or "", int(row.get("target_id") or 0), servers, now_ts)
        records.append(
            {
                "record": record,
                "target": target,
                "last_ip": row.get("last_ip") or "",
                "last_status": row.get("last_status") or "",
                "last_at": int(row.get("last_at") or 0),
                "desired_ip": desired_ip(target),
                "state": state_of(row, target),
            }
        )

    return {
        "enabled": config.get("ddns_enabled") == "1",
        "provider": config.get("ddns_provider") or "cloudflare",
        "configured": bool(config.get("ddns_cf_token"))
        or bool(config.get("ddns_cf_email") and config.get("ddns_cf_key")),
        "ttl": config.get("ddns_ttl") or "60",
        "proxied": config.get("ddns_proxied") == "1",
        "records": records,
    }


def record_books() -> dict[str, dict[int, list[str]]]:
    """每台服务器 / 每个换班组 / 每个均衡组当前占着哪些记录。"""
    server_map: dict[int, list[str]] = {}
    group_map: dict[int, list[str]] = {}
    balance_map: dict[int, list[str]] = {}
    for row in repo.list_dns_records():
        kind = row.get("target_kind") or ""
        if not kind:
            continue
        if kind == TARGET_SERVER:
            server_map.setdefault(int(row["target_id"]), []).append(str(row["record"]))
        elif kind == TARGET_GROUP:
            group_map.setdefault(int(row["target_id"]), []).append(str(row["record"]))
        elif kind == TARGET_BALANCE:
            balance_map.setdefault(int(row["target_id"]), []).append(str(row["record"]))
    return {"servers": server_map, "groups": group_map, "balances": balance_map}


def books_for_cards(
    now_ts: float | None = None,
    books: dict[str, dict[int, list[str]]] | None = None,
) -> dict[int, list[str]]:
    """服务器卡片用：把换班组绑定的域名挂到「此刻当班」那台机器上。

    换班组的域名只解析到当班机，所以域名框也只该出现在当班机的卡片上；
    非当班成员不显示 —— 否则会让人以为那几台也在占着这个记录。
    故障转移过的班次按 run.duty_server_id 走，跟界面高亮保持一致。
    """
    books = books if books is not None else record_books()
    merged: dict[int, list[str]] = {
        int(server_id): list(names) for server_id, names in books.get("servers", {}).items()
    }
    group_map = books.get("groups") or {}
    balance_map = books.get("balances") or {}
    if not group_map and not balance_map:
        return merged

    now_ts = time.time() if now_ts is None else now_ts
    servers = _servers()
    for group_id, names in group_map.items():
        runner = _group_runner(int(group_id), now_ts, servers)
        if runner is None:
            continue
        bucket = merged.setdefault(int(runner["id"]), [])
        for name in names:
            if name not in bucket:
                bucket.append(name)
    # 均衡组的域名只出现在当班那台上，和换班组一个道理
    for group_id, names in balance_map.items():
        state = repo.get_balance_state(int(group_id)) or {}
        runner = servers.get(int(state.get("duty_server_id") or 0))
        if runner is None:
            continue
        bucket = merged.setdefault(int(runner["id"]), [])
        for name in names:
            if name not in bucket:
                bucket.append(name)
    return merged
