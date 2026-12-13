"""通知文案：与用户自用脚本 cdt.py 逐字对齐。

文案是用户长期打磨的，措辞、emoji、分隔线、字段顺序一律照抄，不做「优化」。
唯一改动过的地方，都是「成员多于两台时脚本的两块结构装不下」：
  · 换班完成：停止账号按成员数逐个列出（脚本只有两台，写死一块）
  · 当前班次：两台用 AM / PM（脚本原样）；三台以上一律写成「机名（起–止）」，
    因为三台轮班时每台都可能落在 AM 段，只写 AM / PM 根本看不出是谁
  · 故障转移：三台以上在「超限账号」之后再补「停止账号」
  · 全局熔断：两台说「双实例」，三台以上说「N 台实例」；单台（超限无处可换）
    沿用同一个标题，正文保留 ＩＰ 行

停机状态一律读实例真实返回的 StoppedMode（StopCharging 节省停机 / KeepCharging 普通停机），
不按脚本写死「Stopped (StopCharging)」——普通停机照常收规格费，写错会误导。

唯一在脚本之外统一加的一行是「📍 地域」：取 ECS DescribeInstances 返回的真实 RegionId
（如 cn-hongkong），和每日报告字段顺序一致。位置在 ＩＰ 行下面；块里带 DDNS 行时
DDNS 紧贴 ＩＰ（这两行说的都是同一台机器对外的那个地址），地域排在 DDNS 之后。

账号块（换班 / 流量均衡 / 抢占恢复）在「状态」上面还有一行 `📈 流量：x GB`：
前两类报告要列出整组，没有流量行就没法一眼比出「谁快超限、下一次会切给谁」；
抢占恢复只列一台，但「刚拉起来的那台用了多少」同样是看报告时的第一个问题。
这一行只写已用量，不带套餐额度——额度在每日报告里看（那里还有剩余和使用率），
通知里一行一台已经够长；阈值也不写进这一行，要解释「为什么切」靠概览那句和事件详情，
不在每个账号块里重复。除这一行之外，换班报告的每个字段、顺序、图标都保持 v1.6.8 原样。

本模块只做拼装，不查库、不调接口，方便和脚本对着看。
"""

from __future__ import annotations

import html as html_lib
import re
from typing import Any

from . import aliyun, notify

SEP = "━━━━━━━━━━━━━━━"

# 阿里云 StoppedMode 的取值，面板与通知统一用这套说法。
# Not-applicable = 本实例不支持停机不收费，停机后照常收费，语义等同普通停机。
MODE_LABELS = {
    "StopCharging": "节省停机",
    "KeepCharging": "普通停机",
    "Stop": "普通停机",
    "Not-applicable": "普通停机",
}

_TAG_RE = re.compile(r"<[^>]+>")


def mode_label(mode: str | None) -> str:
    """StopCharging → 节省停机；KeepCharging → 普通停机；空值返回空串。"""
    mode = str(mode or "").strip()
    return MODE_LABELS.get(mode, mode) if mode else ""


def stop_phrase(mode: str | None, prefix: str = "已") -> str:
    """「已节省停机 / 已普通停机」，模式读不到就退成「已停机」。

    有规格不支持节省停机，`stop_instance` 会 fallback 成普通停机（照常收规格费）。
    文案跟着**实际生效**的模式走，否则通知里说「已节省停机」而账单照扣，是骗人。
    """
    label = mode_label(mode)
    return f"{prefix}{label}" if label else f"{prefix}停机"


# 实例状态的中文说法，事件进度文案用（Running 到位 = 运行中；停机到位 = 真实停机模式）。
STATUS_LABELS = {
    "Running": "运行中",
    "Stopped": "已停机",
    "Starting": "启动中",
    "Stopping": "停止中",
    "Pending": "等待中",
}


def status_suffix(status: str | None, stopped_mode: str | None) -> str:
    """给「已确认 / 当前」后面的状态一个括号后缀。

    - Running → （运行中），不带停机模式（运行时 StoppedMode 可能是上次停机的残留值，
      硬拼「普通停机」是误导）
    - Stopped → （节省停机 / 普通停机 / 已停机），按真实 StoppedMode
    - 中间态 → （启动中 / 停止中 …）
    """
    status = str(status or "").strip()
    if not status:
        return ""
    if status == "Running":
        return "（运行中）"
    if status == "Stopped":
        label = mode_label(stopped_mode)
        return f"（{label}）" if label else "（已停机）"
    label = STATUS_LABELS.get(status)
    return f"（{label}）" if label else ""


def result_label(status: str | None, stopped_mode: str | None) -> str:
    """事件概览首段的「结果」短语：只讲最后落在什么状态，不带过程。

    - Running → 运行中
    - Stopped → 已停止（节省停机 / 普通停机），无模式时「已停止」
    - 其他 → 通用状态中文（启动中 / 停止中 …），未知值原样返回

    和 status_suffix 的区别：后缀是给「已确认 Running（运行中）」这种过程句用的，
    这里是概览摘要的主语，读起来要能独立成句。
    """
    status = str(status or "").strip()
    if not status:
        return "已完成"
    if status == "Running":
        return "运行中"
    if status == "Stopped":
        label = mode_label(stopped_mode)
        return f"已停止（{label}）" if label else "已停止"
    return STATUS_LABELS.get(status) or status


def stop_tail(servers: list[dict[str, Any]]) -> str:
    """一句话说明这批机器到底是怎么停的，按实例返回的真实 StoppedMode。"""
    modes = {_mode(s) for s in servers}
    # _mode 读不到模式时给的是「-」而不是空串，不排掉就会写出「均已-」这种车祸。
    # 有机器模式读不到就不猜，退成「均已停机」——说「均已节省停机」而实际照扣
    # 规格费比含糊更糟。
    if "-" in modes or "" in modes:
        return "均已停机"
    if modes == {"StopCharging"}:
        return "均已节省停机"
    if len(modes) == 1:
        return f"均已{mode_label(next(iter(modes)))}"
    return "均已停机"


# --------------------------------------------------------------------------
# 字段取值
# --------------------------------------------------------------------------

def _label(server: dict[str, Any]) -> str:
    return html_lib.escape(str(server.get("label") or ""))


def _instance(server: dict[str, Any]) -> str:
    return html_lib.escape(str(server.get("instance_id") or ""))


def _ip(server: dict[str, Any]) -> str:
    # 脚本里 get_ecs_info 取不到 IP 时给的就是这个字符串
    return str(server.get("public_ip") or "N/A")


def _mode(server: dict[str, Any]) -> str:
    # Not-applicable = 本实例不支持停机不收费，停机后照常收费，语义等同普通停机
    # （KeepCharging）。归一化后再走 mode_label / _status，避免漏成英文。
    mode = str(server.get("stopped_mode") or "-")
    return "KeepCharging" if mode == "Not-applicable" else mode


def _status(server: dict[str, Any]) -> str:
    """脚本里的 disp：Running 时不带括号，其它状态带上停机模式。

    模式还没读到（刚下发指令、实例还在 Stopping）时只写状态，不补空括号。
    脚本里模式名是英文原值（StopCharging / KeepCharging），保持一致；唯独
    Not-applicable 是「不支持节省停机」的说明性值，映射成「普通停机」以免漏英文。
    """
    status = str(server.get("instance_status") or "Unknown")
    if status == "Running":
        return status
    mode = _mode(server)
    return f"{status} ({mode})" if mode and mode != "-" else status


def _state_icon(server: dict[str, Any]) -> str:
    """状态行图标：运行中 🟢，其余（停机 / 中间态）⚪。

    换班异常报告里当班「应当运行」却超时未就绪，停机的那台该 ⚪；
    应当停止的那台若还赖在 Running，该 🟢。写死 🚧 会让图标和状态文字打架。

    均衡组里非当班的成员走 `standby_icon`：它们即便在跑也不该和当班同色。
    """
    return "🟢" if str(server.get("instance_status") or "") == "Running" else "⚪"


def standby_icon(server: dict[str, Any]) -> str:
    """非当班成员的状态图标：真在跑用蓝球 🔵，其余同 `_state_icon`（⚪）。

    绿色只留给当班那台（此刻在服务的实例）。待机成员即便设了「下班后保持运行」
    确实开着，也不该和当班共用一个绿球：扫一眼报告时绿球应当只有一个，
    「谁在承载流量」不用读标签就能看出来。状态文字仍是真实的 Running，
    蓝球表达的是「在跑，但不在这班」，不是另一种状态。
    """
    return "🔵" if str(server.get("instance_status") or "") == "Running" else "⚪"


def _used(server: dict[str, Any]) -> float:
    return float(server.get("traffic_used") or 0)


def _threshold_text(server: dict[str, Any]) -> str:
    """阈值取这台机器自己在服务器设置里填的 threshold_gb，不是组里共用的那个。

    每台机器的套餐和阈值可以不一样，用组阈值会张冠李戴。
    没填（0 或缺失）时返回空串，调用方就别写括号 —— 「阈值 0 GB」比不写更糟。
    """
    try:
        value = float(server.get("threshold_gb") or 0)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _used_line(server: dict[str, Any]) -> str:
    """「已用」行带上这台机器自己的阈值，一眼能看出超了多少。"""
    line = f"┃ 📈 已用：{_used(server):.2f} GB"
    threshold = _threshold_text(server)
    if not threshold:
        return line
    # 不再补「含探针」：判定值已经是 API 与探针取大后的唯一结果，
    # 通知里区分来源只会让人以为有两套数。来源只在实例管理里看。
    return f"{line}（阈值 {threshold} GB）"


def traffic_line(server: dict[str, Any]) -> str:
    """账号块里的流量行：`┃ 📈 流量：31.20 GB`，固定排在「状态」上面一行。

    只写「用了多少」，不带套餐额度：账号块要列全部组员，一行一台已经够长，而额度
    对「谁快超限、下一次切给谁」没有增量信息（判据是阈值，阈值同样不写进这一行）。
    额度去每日报告看，那里有剩余和使用率。口径和每日报告的流量行一致。
    抢占恢复也带这一行：那台刚被拉起，用户下一个问题就是「它现在用了多少」，
    少这一行，报告里只剩地址和状态，跟换班、均衡的报告对不上。
    流量还没查过（traffic_used 为 None）时写「—」，不写 0.00 GB —— 那会被读成
    「这台一点流量都没用」。
    """
    raw = server.get("traffic_used")
    if raw is None or raw == "":
        used = "—"
    else:
        try:
            used = f"{float(raw):.2f} GB"
        except (TypeError, ValueError):
            used = "—"
    return f"┃ 📈 流量：{used}"


# --------------------------------------------------------------------------
# 标题：CDT {事件}报告（{范围}）
# --------------------------------------------------------------------------
# 三种托管范围，标题末尾永远带一个全角括号说明「这条报告属于谁」：
#   换班组   → （换班组：港新联合保活）
#   单机保活 → （单机保活）
#   闲散手动 → （闲散手动）
# 统一之后，推送列表里一眼能认出事件归属，不用去点开正文。
SCOPE_GROUP = "换班组"
SCOPE_BALANCE = "均衡组"
SCOPE_KEEPALIVE = "单机保活"
SCOPE_IDLE = "闲散手动"


def scope_tag(group_name: str = "", scope: str = SCOPE_GROUP, note: str = "") -> str:
    """标题末尾的范围括号。

    note 是给同一事件补的修饰（目前只有「延迟恢复」），跟在范围后面共用
    一个括号：`（换班组：X，延迟恢复）`。排两个括号看着像两件事。
    """
    label = SCOPE_GROUP if scope in ("", SCOPE_KEEPALIVE, SCOPE_IDLE) else scope
    inner = f"{label}：{group_name}" if group_name else (scope or SCOPE_GROUP)
    if note:
        inner = f"{inner}，{note}"
    return f"（{inner}）"


def title_of(
    event: str,
    group_name: str = "",
    scope: str = SCOPE_GROUP,
    note: str = "",
) -> str:
    """统一拼标题。event 不带「报告」二字，例如「换班完成」「全局熔断」。"""
    return f"CDT {event}报告{scope_tag(group_name, scope, note)}"


# --------------------------------------------------------------------------
# 事件标题：{结论}（{对象}）
# --------------------------------------------------------------------------
# 与通知标题同构 —— 结论在前、对象进括号，扫列表时先看「发生了什么」，
# 需要再确认「是谁」。结论里不再重复对象名，也不再用「对象：结论」的写法：
# 以前「别名：保活拉起完成」和「别名 状态巡检已恢复」两种写法混在一起，
# 名字长短一变，结论就没法对齐，列表看着很乱。
def ev(conclusion: str, obj: str = "") -> str:
    """事件标题。obj 为空时按系统级事件处理，写成「（系统）」。"""
    return f"{conclusion}（{obj or '系统'}）"


def obj_server(label: str) -> str:
    """单台服务器：裸别名。换班组才带前缀，避免与同名实例混淆。"""
    return str(label or "—")


def obj_group(name: str) -> str:
    return f"{SCOPE_GROUP}：{name or '—'}"


def obj_balance(name: str) -> str:
    return f"{SCOPE_BALANCE}：{name or '—'}"


def obj_duty(name: str, label: str) -> str:
    """换班组里的当班机：点名到具体实例，一眼看出是谁出问题。"""
    return f"{SCOPE_GROUP}：{name or '—'}，当班 {label or '—'}"


def obj_member(name: str, label: str) -> str:
    return f"{SCOPE_GROUP}：{name or '—'}，成员 {label or '—'}"


def obj_balance_duty(name: str, label: str) -> str:
    """均衡组里跟具体某台有关的事件：和换班一样点名到实例。"""
    return f"{SCOPE_BALANCE}：{name or '—'}，当班 {label or '—'}"


def obj_balance_member(name: str, label: str) -> str:
    return f"{SCOPE_BALANCE}：{name or '—'}，成员 {label or '—'}"


def _message(kind: str, title_html: str, title: str, body: str) -> notify.Message:
    raw = f"{title_html}\n\n{body}"
    return notify.Message(kind=kind, title=title, html=raw, text=_TAG_RE.sub("", raw))


def _titled(kind: str, emoji: str, title: str, body: str) -> notify.Message:
    """标题只写一份：html 版加 emoji 与 <b>，text 版用纯文本，省得两处改漏。"""
    return _message(kind, f"{emoji} <b>{title}</b>", title, body)


def eip_replace(
    event: str,
    label: str,
    *,
    success: bool = True,
    instance_id: str = "",
    region_id: str = "",
    from_ip: str = "",
    to_ip: str = "",
    ip: str = "",
    ddns: str = "",
    bandwidth: str = "",
    peer_label: str = "",
    peer_ip: str = "",
    peer_state: str = "",
    reason: str = "",
    warning: str = "",
) -> notify.Message:
    """更换 IP / 回退 IP / 释放 IP 报告。版式跟换班、均衡通知一致：
    标题 `CDT {事件}报告（实例：别名）`，正文一行一个 `┃ 图标 字段：值`，末尾分隔线。

    三类动作共用一套字段：`🌐 IP` 永远是**当前生效的那张**，`peer` 行永远是
    **另一张的下场**——更换时是旧 IP（已释放 / 已保留），回退时是那张被释放的
    新 IP，释放旧 IP 时是旧 IP。这样四种情形都是「一个 IP + 一个去向」，行数固定，
    不会再出现回退报告比更换报告少一行的情况。

    图标不再复用 📦（那是实例的图标）：保留用 🔙，释放用 🗑。
    对外一律说「IP」—— 用户只关心公网地址变了没有。
    """
    icon = "✅" if success else "⚠️"
    title = f"CDT {event}报告（实例：{label or '—'}）"
    lines: list[str] = []
    if not success:
        lines += [f"❌ <b>{reason or '未知原因'}</b>", ""]
    elif from_ip and to_ip:
        lines += [f"🌐 <b>{from_ip} → {to_ip}</b>", ""]
    lines.append(f"🖥 {label or '—'}")
    if instance_id:
        lines.append(f"┃ 📦 实例：<code>{instance_id}</code>")
    if region_id:
        lines.append(f"┃ 📍 地域：{REGION_LABELS.get(region_id, region_id)}")
    if not success and from_ip:
        lines.append(f"┃ 🌐 当前 IP：{from_ip}")
    elif success and ip:
        lines.append(f"┃ 🌐 IP：{ip}")
    if ddns:
        lines.append(f"┃ ☁️ DDNS：{ddns}")
    if bandwidth:
        lines.append(f"┃ 📶 带宽：{bandwidth}")
    if peer_label and (peer_ip or peer_state):
        # 保留的用回退箭头，释放掉的用垃圾桶：一眼能看出那张 IP 还在不在
        peer_icon = "🔙" if "保留" in peer_state else "🗑"
        detail = f"{peer_ip} {peer_state}".strip() if peer_ip else peer_state
        lines.append(f"┃ {peer_icon} {peer_label}：{detail}")
    if warning:
        lines.append(f"┃ ⚠️ 注意：{warning}")
    lines.append(SEP)
    return _titled("eip_replace", icon, title, "\n".join(lines))


# --------------------------------------------------------------------------
# 块
# --------------------------------------------------------------------------

REGION_LABELS = {
    # -- 中国内地 --
    "cn-qingdao": "华北 1（青岛）",
    "cn-beijing": "华北 2（北京）",
    "cn-zhangjiakou": "华北 3（张家口）",
    "cn-huhehaote": "华北 5（呼和浩特）",
    "cn-wulanchabu": "华北 6（乌兰察布）",
    "cn-hangzhou": "华东 1（杭州）",
    "cn-shanghai": "华东 2（上海）",
    "cn-nanjing": "华东 5（南京-本地地域）",
    "cn-fuzhou": "华东 6（福州-本地地域）",
    "cn-shenzhen": "华南 1（深圳）",
    "cn-heyuan": "华南 2（河源）",
    "cn-guangzhou": "华南 3（广州）",
    "cn-chengdu": "西南 1（成都）",
    "cn-wuhan-lr": "华中 1（武汉-本地地域）",
    # -- 中国港澳台 --
    "cn-hongkong": "中国香港",
    "cn-macau": "中国澳门",
    # -- 亚太 --
    "ap-southeast-1": "新加坡",
    "ap-southeast-2": "澳大利亚（悉尼）",
    "ap-southeast-3": "马来西亚（吉隆坡）",
    "ap-southeast-5": "印度尼西亚（雅加达）",
    "ap-southeast-6": "菲律宾（马尼拉）",
    "ap-southeast-7": "泰国（曼谷）",
    "ap-southeast-8": "马来西亚（柔佛）",
    "ap-northeast-1": "日本（东京）",
    "ap-northeast-2": "韩国（首尔）",
    "ap-south-1": "印度（孟买）",
    # -- 欧洲 --
    "eu-central-1": "德国（法兰克福）",
    "eu-west-1": "英国（伦敦）",
    # -- 美洲 --
    "us-west-1": "美国（硅谷）",
    "us-east-1": "美国（弗吉尼亚）",
    "na-south-1": "墨西哥",
    "sa-east-1": "巴西（圣保罗）",
    # -- 中东 --
    "me-east-1": "阿联酋（迪拜）",
    "me-central-1": "沙特阿拉伯（利雅得）",
}


def _region(server: dict[str, Any]) -> str:
    """地域：ECS DescribeInstances 返回的 RegionId 翻成中文名，没读到给「-」。

    RegionId 本身是 API 原值（cn-hongkong / ap-northeast-1 这种代码），
    直接摆进通知用户看不懂，这里翻译成人话，清单外的代码原样返回、不猜。
    表里是阿里云全局地域（含已关停的本地地域，仅用于翻译老旧机器）；
    创建服务器时的可选列表是 web/src/regions.ts，那边只管能买到的地域。
    """
    raw = str(server.get("region_id") or "").strip()
    if not raw:
        return "-"
    return REGION_LABELS.get(raw, raw)


def running_block(
    heading: str,
    server: dict[str, Any],
    ddns_status: str,
    status_text: str = "Running",
    icon: str = "🟢",
) -> str:
    """线上运行的那台。脚本里叫「运行账号 / 接替账号」。

    与 v1.6.8 逐字一致，只在「状态」行上面多一行流量（`📈 流量：x GB`）。
    DDNS 行跟在 ＩＰ 后面：一个是机器当前的地址，一个是域名指到哪儿，读的时候
    本来就该连在一起看；地域是背景信息，往后排。
    status_text / icon 只给均衡报告用：它还要求状态是回读的真值，不能写死 Running。
    """
    return "\n".join(
        [
            f"{icon} <b>{heading} </b>",
            f"┃ 🏷 别名：{_label(server)}",
            f"┃ 📦 实例：<code>{_instance(server)}</code>",
            f"┃ 🌐 ＩＰ：{_ip(server)}",
            f"┃ ☁️ DDNS：{ddns_status}",
            f"┃ 📍 地域：{_region(server)}",
            traffic_line(server),
            f"┃ {icon} 状态：{status_text}",
        ]
    )


def stopped_block(
    heading: str, server: dict[str, Any], status_text: str, icon: str = "⚪"
) -> str:
    """停机的那台。脚本里「停止账号 / 超限账号 / 离线账号」都用这一块。

    同样是 v1.6.8 原样，只把原来超限账号才有的 `┃ 📈 已用：x GB` 换成
    所有块统一的一行 `📈 流量：x GB`（位置不变：状态行上面）。

    icon 让均衡组的「待机账号」能跟着真实状态走：设了「下班后保持运行」的成员
    确实在跑，那块就该是 🟢 + Running，不能因为排在待机里就刷成 ⚪。
    """
    return "\n".join(
        [
            f"{icon} <b>{heading} </b>",
            f"┃ 🏷 别名：{_label(server)}",
            f"┃ 📦 实例：<code>{_instance(server)}</code>",
            f"┃ 🌐 ＩＰ：{_ip(server)}",
            f"┃ 📍 地域：{_region(server)}",
            traffic_line(server),
            f"┃ {icon} 状态：{status_text}",
        ]
    )


def _join_blocks(parts: list[str]) -> str:
    return f"\n{SEP}\n".join(parts) + f"\n{SEP}"


# --------------------------------------------------------------------------
# 各类报告
# --------------------------------------------------------------------------

def shift_done(
    duty: dict[str, Any],
    stopped: list[dict[str, Any]],
    period: str,
    ddns_status: str,
    group_name: str = "",
    delayed: bool = False,
    manual: bool = False,
) -> notify.Message:
    """✅ 换班完成 / 换班成功（延迟恢复）/ 手动换班完成。

    手动换班走完整流程（确认成员状态 → DDNS → 结算），报告照发，事件名改成
    「手动换班完成」而不是加后缀 —— 标题统一为 `CDT {事件}报告（范围）` 之后，
    后缀那一串只能塞进范围括号里，读起来像范围本身有毛病。
    """
    body = f"🕒 <b>当前班次</b>：{period}\n{SEP}\n" + _join_blocks(
        [running_block("运行账号", duty, ddns_status)]
        + [stopped_block("停止账号", s, _status(s)) for s in stopped]
    )
    if delayed:
        return _titled(
            "shift_done",
            "✅",
            title_of("换班成功", group_name, note="延迟恢复"),
            body,
        )
    event = "手动换班完成" if manual else "换班完成"
    return _titled("shift_done", "✅", title_of(event, group_name), body)


def shift_failover(
    duty: dict[str, Any],
    over: list[dict[str, Any]],
    standby: list[dict[str, Any]],
    ddns_status: str,
    group_name: str = "",
    reason: str = "traffic",
) -> notify.Message:
    """⚠️ 故障转移（原「临时换班」）。两块是脚本原样，三台以上才补「停止账号」。

    reason 决定「为什么换人」：
      - traffic（默认）：当班流量到阈值，换一台没超的；
      - stall：当班被抢占后拉不起来、或启动卡住，换一台顶这一班。

    两者共用同一个状态机和同一条事件类型，只是原因和「被接管账号」的叫法不同：
    起不来的机器谈不上「超限」，还写「超限账号」会把人往流量方向带偏。
    """
    stall = reason == "stall"
    # 起不来的原因不可穷举（库存不足、竞价失败、被回收没及时回来都长得一样），
    # 所以写「疑被抢占」而不是断言「被抢占」——把话留一点，别让通知替阿里云下结论。
    cause = "当班实例疑被抢占，保活超时" if stall else "当班实例流量超限"
    taken_label = "离线账号" if stall else "超限账号"
    parts = [running_block("接替账号", duty, ddns_status)]
    parts += [stopped_block(taken_label, s, _status(s)) for s in over]
    parts += [stopped_block("停止账号", s, _status(s)) for s in standby]
    return _titled(
        "shift_failover",
        "⚠️",
        title_of("故障转移", group_name),
        f"📢 <b>故障转移</b>：{cause}，已启用备用实例。\n{SEP}\n" + _join_blocks(parts),
    )


def _member_id(server: dict[str, Any]) -> int:
    """成员去重用的服务器 id。

    换班那边的成员 dict 是 servers 行（`id`），均衡组是 balance_members 联表
    （成员行是 `id`，服务器是 `server_id`）—— 这里统一取服务器 id，别拿成员行 id
    去和服务器 id 比，否则去重永远失效、同一台会列两遍。
    """
    for key in ("server_id", "id"):
        try:
            value = int(server.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if value:
            return value
    return 0


def balance_switch(
    duty: dict[str, Any],
    members: list[dict[str, Any]],
    ddns_status: str,
    group_name: str = "",
    prev: dict[str, Any] | None = None,
    manual: bool = False,
    reason: str = "",
) -> notify.Message:
    """✅ 流量均衡完成：域名从用得多的那台换到用得最少的那台。

    **正文照换班完成报告写**（`shift_done`）：只有标题（均衡组）和概览那行不同，
    下面同样是「当班账号」+ 其余每台一块「待机账号」。以前这里自造了「接替账号 /
    交班账号 / 待机账号」三套标签，同一件事在两份报告里叫法不一样，读通知的人得
    先在脑子里对一遍哪个对哪个；统一之后，只有概览那句在说「为什么切」。

    台账用「当班 / 待机」而不是「运行 / 停止」：均衡组的待机成员可以设「下班后
    保持运行」，真在跑的那台要是写成「停止账号」，标签和状态行当场打架。

    members 是组内全部成员（含当班那台），按服务器 id 去重。prev 是交班那台的
    停机后副本（可能已停机、也可能按「下班保持运行」还开着），用它替换 members
    里的旧快照，报告才写得出交班后的真实状态。

    reason 只影响概览那句原因：首次指派不是「用量领先」，把它写成领先会让人
    以为系统刚做了一次流量判断。
    """
    parts = [running_block("当班账号", duty, ddns_status, _status(duty), _state_icon(duty))]
    seen = {_member_id(duty)}
    prev_id = _member_id(prev) if prev else 0
    for member in members:
        member_id = _member_id(member)
        if not member_id or member_id in seen:
            continue
        seen.add(member_id)
        row = prev if prev_id and member_id == prev_id else member
        # 均衡组的非当班成员可以设「下班后保持运行」，真在跑就写 🔵 Running：
        # 绿球只留给当班那台。写成「待机账号 ⚪ 状态：Running」既自相矛盾，
        # 也和当班撞色，一眼看不出谁在承载流量。
        parts.append(stopped_block("待机账号", row, _status(row), icon=standby_icon(row)))
    if manual:
        cause = "手动触发，已切到当前累计流量最少的成员"
    elif reason in ("first", "new"):
        cause = "首次指派，已指向累计用量最少的成员"
    else:
        cause = "当班成员累计用量领先，已切到流量最少的成员"
    return _titled(
        "balance_switch",
        "✅",
        title_of("手动均衡完成" if manual else "均衡完成", group_name, scope=SCOPE_BALANCE),
        f"📊 <b>流量均衡</b>：{cause}。\n{SEP}\n" + _join_blocks(parts),
    )


def balance_failover(
    duty: dict[str, Any],
    over: list[dict[str, Any]],
    members: list[dict[str, Any]],
    ddns_status: str,
    group_name: str = "",
    reason: str = "traffic",
) -> notify.Message:
    """⚠️ 故障转移（均衡组）：当班超限，或起不来，换成流量最少的成员。

    **正文照故障转移报告写**（`shift_failover`）：当班账号 → 超限账号（起不来时写
    离线账号）→ 其余每台「待机账号」，只有标题和概览那行不同。
    """
    stall = reason == "stall"
    # 起因措辞与换班的故障转移逐字对齐：同一类事故在两份报告里该说同一句话，
    # 只有「已交给谁」不同（均衡组没有时刻表，交的是用量最少的成员）。
    cause = "当班实例疑被抢占，多次拉起未成功" if stall else "当班实例流量超限"
    taken_label = "离线账号" if stall else "超限账号"
    parts = [running_block("当班账号", duty, ddns_status, _status(duty), _state_icon(duty))]
    seen = {_member_id(duty)}
    for server in over:
        server_id = _member_id(server)
        if server_id in seen:
            continue
        seen.add(server_id)
        # 超限 / 离线那台也不算当班：还赖在 Running 时用蓝球，别和当班撞色。
        parts.append(
            stopped_block(taken_label, server, _status(server), icon=standby_icon(server))
        )
    for member in members:
        member_id = _member_id(member)
        if member_id in seen:
            continue
        seen.add(member_id)
        parts.append(stopped_block("待机账号", member, _status(member), icon=standby_icon(member)))
    return _titled(
        "balance_failover",
        "⚠️",
        # 标题跟换班的故障转移同名：同一类事在两份报告里该叫同一个名字，
        # 由范围括号（换班组 / 均衡组）区分归属，别再造一个「均衡转移」的新词。
        title_of("故障转移", group_name, scope=SCOPE_BALANCE),
        f"📢 <b>故障转移</b>：{cause}，已交给当前用量最少的成员。\n{SEP}\n"
        + _join_blocks(parts),
    )


def balance_error(
    duty: dict[str, Any] | None,
    minutes: int,
    group_name: str = "",
    reason: str = "",
) -> notify.Message:
    """⚠️ 均衡异常：切换超过预期时间还没就绪。

    与换班异常同一个口径 —— 只报「该在跑的那台现在什么样」和卡了多久，
    不再罗列全部成员：异常时用户要的是「现在谁在线」，不是整张表。
    """
    header = f"⏳ <b>均衡超时：切换指令已执行 {minutes} 分钟，但状态未就绪。</b>"
    if reason:
        header += f"\n原因：{reason}"
    parts: list[str] = []
    if duty is not None:
        parts.append(
            "\n".join(
                [
                    "🚩 <b>应当运行账号 </b>",
                    f"┃ 🏷 别名：{_label(duty)}",
                    f"┃ 📦 实例：<code>{_instance(duty)}</code>",
                    f"┃ 🌐 ＩＰ：{_ip(duty)}",
                    f"┃ 📍 地域：{_region(duty)}",
                    traffic_line(duty),
                    f"┃ {_state_icon(duty)} 状态：{_status(duty)}",
                ]
            )
        )
    body = header + ("\n\n" + _join_blocks(parts) if parts else "")
    return _titled("balance_error", "⚠️", title_of("均衡异常", group_name, scope=SCOPE_BALANCE), body)


def _breaker_block(server: dict[str, Any]) -> str:
    """熔断报告里的一台机器。换班的「全局熔断」和均衡组的「全局熔断」共用这一块。

    以前均衡那份自己写了一套（少地域、少阈值、多一行不带阈值的流量），同一件事
    在两份报告里字段不一样，对照着看要来回换口径。字段顺序与账号块保持一致：
    别名 → 实例 → IP → 地域 → 流量 → 状态。
    """
    return "\n".join(
        [
            f"🖥 {_label(server)}",
            f"┃ 📦 实例：<code>{_instance(server)}</code>",
            f"┃ 🌐 ＩＰ：{_ip(server)}",
            f"┃ 📍 地域：{_region(server)}",
            _used_line(server),
            f"┃ {_state_icon(server)} 状态：{_status(server)}",
        ]
    )


def stop_claim(server: dict[str, Any], mode: str | None = None, prefix: str = "已") -> str:
    """「停机」这件事该怎么写：只有真读回来是 Stopped 才敢说「已节省停机」。

    下发成功只代表阿里云接受了指令，实例还在 Stopping。这时候写「已停机」，
    用户去控制台一看还在转圈，报告就失去了可信度。还在停的路上就如实写
    「已下发停机指令（节省停机）」，等确认器读到真实状态再改成结论。
    """
    mode = mode if mode is not None else server.get("stopped_mode")
    if str(server.get("instance_status") or "") == "Stopped":
        # 停稳了就以实例回读的 StoppedMode 为准：包年包月 / 本地盘不支持节省停机，
        # 下发的是 StopCharging、实际按 KeepCharging 执行，这里不能照抄请求值。
        return stop_phrase(server.get("stopped_mode") or mode, prefix)
    label = mode_label(mode)
    return f"已下发{label}指令" if label else "已下发停机指令"


def stop_summary(servers: list[dict[str, Any]]) -> str:
    """一批机器停成什么样：全部真实 Stopped 才敢说「均已节省停机」。

    中间的 Stopping / Pending 写「停机中」，指令失败（还是 Running）写「未停机」——
    两件事都叫「没停完」，但用户该做的处理不一样。
    """
    if not servers:
        return "已下发停机指令"
    done = [s for s in servers if str(s.get("instance_status") or "") == "Stopped"]
    if len(done) == len(servers):
        return stop_tail(servers)
    rest = [s for s in servers if str(s.get("instance_status") or "") != "Stopped"]
    moving = all(
        str(s.get("instance_status") or "") in ("Stopping", "Pending", "Starting")
        for s in rest
    )
    if not done:
        return "已下发停机指令，等待停机到位" if moving else "停机未完成"
    return f"{len(done)} 台已停机，{len(rest)} 台{'停机中' if moving else '未停机'}"


def balance_exhausted(
    servers: list[dict[str, Any]], group_name: str = "", note: str = ""
) -> notify.Message:
    """🚨 均衡组全员到阈值：没有可以接班的成员，全部停机。"""
    count = "双实例" if len(servers) == 2 else f"{len(servers)} 台实例"
    tail = stop_summary(servers)
    warn = (
        f"当班流量已到阈值，{note}，按“全局熔断”处理，{tail}。"
        if note
        else f"{count}流量均已到达到阈值，“全局熔断”，{tail}。"
    )
    blocks = [_breaker_block(s) for s in servers]
    return _titled(
        "balance_breaker",
        "🚨",
        title_of("全局熔断", group_name, scope=SCOPE_BALANCE),
        f"📢 <b>全局熔断</b>：{warn}\n{SEP}\n" + _join_blocks(blocks),
    )


def breaker(
    servers: list[dict[str, Any]], group_name: str = "", note: str = ""
) -> notify.Message:
    """🚨 全局熔断。脚本原文含「到达到阈值」「“全局熔断”」，保持原样。

    尾巴按真实停机模式写：脚本默认全是节省停机，但有的规格不支持，
    会退化成普通停机（照常收规格费），这时候还说「均已节省停机」就是骗人。

    note 非空表示「不是因为全员超限、而是找不到替班」（其他成员状态读不到）：
    此时我们并不知道别人用了多少流量，不能照抄「N 台流量均已到达到阈值」。
    """
    count = "双实例" if len(servers) == 2 else f"{len(servers)} 台实例"
    tail = stop_summary(servers)
    if note:
        warn = f"当班流量已到达到阈值，{note}，按“全局熔断”处理，{tail}。"
    else:
        warn = f"{count}流量均已到达到阈值，“全局熔断”，{tail}。"
    blocks = [_breaker_block(s) for s in servers]
    return _titled(
        "breaker",
        "🚨",
        title_of("全局熔断", group_name),
        f"⚠ <b>警告：{warn}</b>\n\n" + _join_blocks(blocks),
    )


def limit_stop(
    server: dict[str, Any],
    group_name: str = "",
    mode: str | None = None,
    scope: str = SCOPE_GROUP,
) -> notify.Message:
    """🚨 全局熔断（单台场景）：当班超限，这台机器只停它自己。

    两种情况：组里关掉了「允许流量故障转移」，或当班自身状态都读不到、无从判断。
    和 breaker() 共用同一个标题「全局熔断报告」——两者都是「流量到阈值被迫停机」，
    只是范围不同（单台 / 全组），分两个标题在推送里只会让人以为是两件事。
    正文保留 ＩＰ 行，与其它通知的实例块字段顺序一致。

    换班组和均衡组共用这一份：同一件事（当班超限 + 组里关了故障转移）该用同一套
    话说，只有组名和「点哪个按钮」不同。以前均衡组走的是 over_limit()，标题成了
    「超限停机报告」，正文也没提「没有启用故障转移」，读起来像两回事。

    停机措辞：已经读到 Stopped 的，以实例回读的 StoppedMode 为准（不支持节省停机的
    规格会 fallback 成普通停机，照常收规格费）；还在停的路上就写「已下发…指令」，
    结论等确认器读到真实状态再补。
    """
    stopped = stop_claim(server, mode, "已强制")
    balance = scope == SCOPE_BALANCE
    who = "该均衡组" if balance else "该换班组"
    action = "立即均衡" if balance else "立即换班"
    return _titled(
        "limit_stop",
        "🚨",
        title_of("全局熔断", group_name, scope=scope),
        "\n".join(
            [
                f"当班实例流量超限，{who}没有启用故障转移，{stopped}。",
                f"如有需要，请开启故障转移或者去管理后台手动点击“{action}”。",
                "",
                f"🖥 {_label(server)}",
                f"┃ 📦 实例：<code>{_instance(server)}</code>",
                f"┃ 🌐 ＩＰ：{_ip(server)}",
                f"┃ 📍 地域：{_region(server)}",
                _used_line(server),
                f"┃ {_state_icon(server)} 状态：{_status(server)}",
                SEP,
            ]
        ),
    )


def over_limit(server: dict[str, Any], scope: str, mode: str | None = None) -> notify.Message:
    """🚨 超限停机：单机保活 / 闲散手动的机器到阈值，被迫停机。

    标题不叫「全局熔断」——那套说的是换班组里「没得换所以全停」，单机场景
    底下没有「全局」可言，混用会让人以为换班组出了事。范围括号标明是谁被停了。

    停机措辞同样按实际生效的模式走（见 limit_stop）。
    """
    # 单机保活除了停机还要暂停保活，但停机模式同样必须写出来：只写「已暂停保活」，
    # 用户看不出这台是省钱停了还是照常计费，和事件标题「流量超限，已节省停机」也对不上。
    stopped = stop_claim(server, mode)
    paused = f"{stopped}，并暂停保活" if scope == SCOPE_KEEPALIVE else stopped
    return _titled(
        "limit_stop",
        "🚨",
        title_of("超限停机", scope=scope),
        "\n".join(
            [
                f"流量已到阈值，{paused}，不再自动开机。",
                "流量回落到阈值以下（流量包重置或调高阈值）后自动恢复。",
                "",
                f"🖥 {_label(server)}",
                f"┃ 📦 实例：<code>{_instance(server)}</code>",
                f"┃ 🌐 ＩＰ：{_ip(server)}",
                f"┃ 📍 地域：{_region(server)}",
                _used_line(server),
                f"┃ {_state_icon(server)} 状态：{_status(server)}",
                SEP,
            ]
        ),
    )


def recovery(
    server: dict[str, Any],
    ddns_status: str,
    headline: str = "当班实例疑被抢占，已自动恢复运行。",
    kind: str = "recovery",
    group_name: str = "",
    scope: str = SCOPE_GROUP,
) -> notify.Message:
    """🟢 抢占恢复。单机保活拉起也用这套版式（脚本里没有单独的保活通知）。

    范围靠标题括号区分：单机保活「（单机保活）」、换班组「（换班组：组名）」、
    均衡组「（均衡组：组名）」。三个入口（scheduler / shift / balance）都传完整的
    机器记录，所以流量行直接取 `traffic_used`；刚开机还没查过流量时写「—」。
    """
    if kind == "keepalive":
        title = title_of("抢占恢复", scope=SCOPE_KEEPALIVE)
    else:
        title = title_of("抢占恢复", group_name, scope)
    lines = [
        headline,
        "",
        f"🖥 {_label(server)}",
        f"┃ 📦 实例：<code>{_instance(server)}</code>",
        f"┃ 🌐 ＩＰ：{_ip(server)}",
        f"┃ ☁️ DDNS：{ddns_status}",
        f"┃ 📍 地域：{_region(server)}",
        traffic_line(server),
        "┃ 🟢 状态：Running",
        SEP,
    ]
    return _titled(kind, "🟢", title, "\n".join(lines))


def shift_error(
    duty: dict[str, Any],
    stopped: list[dict[str, Any]],
    minutes: int,
    group_name: str = "",
    ddns_status: str = "",
) -> notify.Message:
    """⚠️ 换班异常（超时未就绪）。

    ddns_status 与其它换班报告取同一套文案（`✅ 已同步` / `❌ 更新失败`），
    只挂在「应当运行账号」那台上 —— 域名本来就该指向它。异常时这一行尤其有用：
    用户不用切到 DNS 页就知道解析此刻有没有跟着走。
    """
    duty_lines = [
        "🚩 <b>应当运行账号 </b>",
        f"┃ 🏷 别名：{_label(duty)}",
        f"┃ 📦 实例：<code>{_instance(duty)}</code>",
        f"┃ 🌐 ＩＰ：{_ip(duty)}",
    ]
    if ddns_status:
        duty_lines.append(f"┃ ☁️ DDNS：{ddns_status}")
    duty_lines.append(f"┃ 📍 地域：{_region(duty)}")
    duty_lines.append(traffic_line(duty))
    duty_lines.append(f"┃ {_state_icon(duty)} 状态：{_status(duty)}")
    parts = ["\n".join(duty_lines)]
    for server in stopped:
        parts.append(
            "\n".join(
                [
                    "🚩 <b>应当停止账号 </b>",
                    f"┃ 🏷 别名：{_label(server)}",
                    f"┃ 📦 实例：<code>{_instance(server)}</code>",
                    f"┃ 🌐 ＩＰ：{_ip(server)}",
                    f"┃ 📍 地域：{_region(server)}",
                    traffic_line(server),
                    f"┃ {_state_icon(server)} 状态：{_status(server)}",
                ]
            )
        )
    return _titled(
        "shift_error",
        "⚠️",
        title_of("换班异常", group_name),
        f"⏳ <b>换班超时：换班指令已执行 {minutes} 分钟，但状态未就绪。</b>\n\n"
        + _join_blocks(parts),
    )


CURRENCY_SIGNS = {
    "CNY": "¥",
    "USD": "$",
    "HKD": "HK$",
    "JPY": "JP¥",
    "EUR": "€",
    "GBP": "£",
}


def _currency_sign(currency: str | None) -> str:
    """货币代码 → 符号。清单外的原样带空格（如「SGD 12.34」）。"""
    currency = str(currency or "").strip().upper()
    return CURRENCY_SIGNS.get(currency, f"{currency} " if currency else "")


def _money(value: Any, currency: str | None) -> str:
    """金额 → `¥12.34`；查不到给「—」。"""
    if value is None:
        return "—"
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return "—"
    return f"{_currency_sign(currency)}{amount:.2f}"


def _balance_text(server: dict[str, Any]) -> str:
    """余额：直接显示 BSS 返回的 AvailableAmount。

    国际站后付费账号恒为 0（显示 $0.00），代理商注册的预付费账号有真实余额，
    按站点一刀切写「后付费」会把预付费的真实余额也抹掉，所以统一显示真值。
    """
    return _money(server.get("balance_amount"), server.get("billing_currency"))


def report_block(server: dict[str, Any]) -> str:
    """脚本里的 build_report_block。额度取每台自己的配额，没填（坏数据）才按地域的默认额度兜底。"""
    used = _used(server)
    quota = float(server.get("quota_gb") or 0) or aliyun.pool_quota_gb(server.get("region_id"))
    remain = quota - used
    percent = used / quota * 100 if quota > 0 else 0.0
    color = "🟢 正常" if percent < 60 else ("🟡 注意" if percent < 90 else "🔴 危险")
    return "\n".join(
        [
            f"🖥 {_label(server)}",
            f"┃ 📦 实例：<code>{_instance(server)}</code>",
            f"┃ 🌐 ＩＰ：{_ip(server)}",
            f"┃ 📍 地域：{_region(server)}",
            f"┃ 💰 费用：{_money(server.get('monthly_cost'), server.get('billing_currency'))}",
            f"┃ 💳 余额：{_balance_text(server)}",
            f"┃ 📈 流量：{used:.2f} GB",
            f"┃ 💾 剩余：{remain:.2f} GB",
            f"┃ 🔥 使用率：{percent:.2f}%  {color}",
        ]
    )


def daily_report(servers: list[dict[str, Any]], timestamp: str) -> notify.Message:
    """📊 每日报告。"""
    return _message(
        "daily_report",
        "📊 <b>CDT-Management 每日报告</b>",
        "CDT-Management 每日报告",
        "\n\n".join(report_block(s) for s in servers) + f"\n\n⏰ 更新时间：{timestamp}",
    )


def shift_period(
    slot_name: str,
    start: str,
    end: str,
) -> str:
    """当前班次：班次名称（起–止）。

    起止是 HH:MM 字符串（时刻表模式直接从成员字段拿）；没有名称时退回只写时间段。
    结束 00:00 显示成 24:00（当天到午夜），不写「次日」—— 排班就是在一天
    0–24 点之内切分，真正的跨天班次保存时会被拒绝。
    """
    slot_name = (slot_name or "").strip()
    start = (start or "").strip()
    end = (end or "").strip()
    if not start and not end:
        return slot_name or "—"
    if not end:
        return f"{slot_name}（{start}）" if slot_name else start
    # 结束 00:00 就是「当天到午夜」，写成 24:00 才不会读成第二天凌晨。
    # 时刻表按一天 0–24 点切分，真正的跨天班次在保存时已被拒绝。
    if end == "00:00" and start != "00:00":
        end = "24:00"
    span = f"{start}–{end}"
    return f"{slot_name}（{span}）" if slot_name else span
