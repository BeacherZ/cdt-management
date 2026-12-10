"""流量探针（vnstat）：把机器上的实时读数折算成 GB，与阿里云 API 的池值取大。

为什么要这一层
--------------
`cdt:ListCdtInternetTraffic` 拿到的是**账号级流量包合计**，按分钟级聚合，
不是实时值。突发流量下，等接口反映出超限时额度已经烧穿了。vnstat 装在机器
上，能给出本机的实时读数，用来补这段延迟。

两条硬约束
----------
1. **探针只能让保护更早，不能让它更晚。** 所以判定值永远是 `max(API, 探针)`，
   探针读数偏低时由 API 兜底，偏高时立刻生效。任何一侧读不到都不影响另一侧。
2. **探针是可选的高级项。** 没生成令牌的实例，`probe_last_at` 恒为 0，
   `current()` 直接返回 None，整条链路与没有这个功能时逐字节一致。

口径
----
* 单位统一 GiB（`bytes / 1024**3`），与 `aliyun.get_traffic_gb()` 完全同源。
  面板一直按 GiB 显示，改成 GB(1000³) 会让同一个数字和阿里云控制台差 7%。
* 月份固定按**北京时间**算（`CDT_TZ`），不能用面板时区：CDT 免费额度按北京
  时间自然月重置，而面板时区是用户可改的显示设置。面板设成 UTC 时，月初会有
  8 小时错位 —— 脚本已经翻月、服务端还没翻，上报会被整条丢掉。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import math
import secrets
import time
from typing import Any
from zoneinfo import ZoneInfo

from . import repo

log = logging.getLogger("cdt-management.probe")

# CDT 免费额度按北京时间自然月重置，与面板时区解耦（见模块注释）。
CDT_TZ = ZoneInfo("Asia/Shanghai")

# 探针读数超过这么久没更新就不再参与取大。脚本 1 分钟上报一次，
# 留五次余量：丢一两次包、重启一次不至于立刻掉出保护。
STALE_AFTER = 5 * 60

# 公网计费口径。注意别写成「计费方式」—— 项目一直宣称「只看用量、不看计费方式」，
# 这里区分的是**流量怎么算**（出方向 / 出入取大），不是按量还是包年包月。
NET_MODES = ("eip", "shared_bw")
DEFAULT_NET_MODE = "eip"
MODE_LABELS = {"eip": "弹性公网 IP", "shared_bw": "共享带宽"}

TOKEN_PREFIX = "cdt_probe_"
GIB = 1024 ** 3

# 单次上报的字节上限：2 PiB。超过这个数一定是脚本算错了（比如把 KiB 当字节
# 又乘了 1024），直接拒绝，别让它进库。
MAX_BYTES = 2 * 1024 ** 5


def normalize_net_mode(value: Any) -> str:
    mode = str(value or "").strip()
    return mode if mode in NET_MODES else DEFAULT_NET_MODE


def cdt_month(now: float | None = None) -> str:
    """当前 CDT 账期（北京时间 YYYY-MM）。"""
    moment = dt.datetime.fromtimestamp(now if now is not None else time.time(), CDT_TZ)
    return moment.strftime("%Y-%m")


def make_token() -> tuple[str, str]:
    """生成令牌，返回 (明文, 哈希)。明文只在这里出现一次，库里只存哈希。"""
    raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
    return raw, hash_token(raw)


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.strip().encode("utf-8")).hexdigest()


def fold(net_mode: str, rx: int, tx: int) -> float:
    """把本机本月原始字节折算成计费口径的 GB。

    弹性公网 IP 按使用流量计费只收**出方向**；共享带宽按主流量计费，取
    入方向与出方向中较大的那个。注意共享带宽的「取大」在阿里云是**包维度**
    （整包 rx 之和 vs tx 之和），单机取大只会偏低、不会虚高 —— 偏低由 API
    池值兜底，安全；要做包级聚合得先知道同包成员，这里刻意不做。
    """
    if net_mode == "shared_bw":
        return max(int(rx), int(tx)) / GIB
    return int(tx) / GIB


def guard(probe_gb: float | None, api_gb: float | None, quota_gb: float) -> float | None:
    """异常读数一律丢弃，返回 None。

    两道闸：
    1. 超过配额 1.5 倍 —— 网卡选错（把 docker0 / br- / VPC 内网都算进来了）
       或者单位算错，这时候的数字没有任何参考价值，用它只会误停。
    2. 超过 API 值的 3 倍 —— 同一类问题，API 有值时可以判得更准。

    第二道只在 API 已经涨到配额的 20% 以上时才启用：月初 API 还在个位数、
    探针因为带修正值或聚合更细而高出一截是**正常现象**，这时候按倍数判会把
    刚生效的探针误杀一整个月的前几天。
    """
    if probe_gb is None:
        return None
    quota = float(quota_gb or 0)
    if quota > 0 and probe_gb > quota * 1.5:
        return None
    if (
        api_gb is not None
        and quota > 0
        and float(api_gb) >= quota * 0.2
        and probe_gb > float(api_gb) * 3
    ):
        return None
    return probe_gb


def merge(api_gb: float | None, probe_gb: float | None) -> float | None:
    """判定值 = 两者取大。任一侧为 None 时用另一侧。

    两边都读不到才返回 None —— 调用方据此保留上一次的读数，不写假 0。
    """
    if api_gb is None:
        return probe_gb
    if probe_gb is None:
        return api_gb
    return max(float(api_gb), float(probe_gb))


def api_side(server: dict[str, Any]) -> float | None:
    """判定时「API 那一侧」的值。

    优先用 `traffic_api_gb`（本轮巡检真正读到的池合计）。老库刚升级上来时
    这一列还是 NULL，但 `traffic_used` 里存着上一次的 API 值 —— 直接当没有，
    会让一次探针上报把判定值从 188 拉回到探针读数（比如 10），保护被悄悄放松。
    所以回退到 `traffic_used`：它只会更高，取大不会因此低估。
    """
    value = server.get("traffic_api_gb")
    if value is not None:
        try:
            return float(value)
        except (TypeError, ValueError):
            pass
    legacy = server.get("traffic_used")
    if legacy is not None:
        try:
            return float(legacy)
        except (TypeError, ValueError):
            return None
    return None


def current(server: dict[str, Any], now: float | None = None) -> float | None:
    """这台机器当前可用的探针值；没启用、过期、跨月、没读过都返回 None。"""
    try:
        last = int(server.get("probe_last_at") or 0)
    except (TypeError, ValueError):
        return None
    if not last:
        return None
    stamp = now if now is not None else time.time()
    if stamp - last > STALE_AFTER:
        return None
    # 跨月：月初到脚本下一次上报之间（最多一个上报周期），库里还是上个月的
    # 读数，而 probe_last_at 看着「几十秒前」、完全新鲜。上月 190 GB 配上月初
    # API 的 0.2 GB，取大会直接判成超限、把一台好好的机器停掉。
    # 账期不一致时一律不用，回退纯 API。
    if cdt_month(stamp) != cdt_month(last):
        return None
    value = server.get("traffic_probe_gb")
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_report(payload: dict[str, Any]) -> dict[str, Any]:
    """校验上报体，返回规整后的字段。非法值抛 ValueError（由路由转成 400）。"""
    try:
        rx = int(payload.get("rx"))
        tx = int(payload.get("tx"))
    except (TypeError, ValueError):
        raise ValueError("rx / tx 必须是整数字节") from None
    if rx < 0 or tx < 0:
        raise ValueError("rx / tx 不能是负数")
    if rx > MAX_BYTES or tx > MAX_BYTES:
        raise ValueError("rx / tx 超出合理范围，检查单位是不是写成了字节")

    try:
        offset = float(payload.get("offset_gb") or 0)
    except (TypeError, ValueError):
        offset = 0.0
    if offset < 0:
        offset = 0.0

    # 脚本侧的 peak 账本：vnstat 从安装时刻才开始记账，库被删 / 重装系统后
    # 本月值会掉回 0。脚本把「历史最大读数」一并带上来，服务端取大兜住。
    # 只信任不高于配额的量级，否则等于让脚本随便报一个天文数字。
    try:
        peak = float(payload.get("peak_gb") or 0)
    except (TypeError, ValueError):
        peak = 0.0
    if peak < 0:
        peak = 0.0

    month = str(payload.get("month") or "").strip()
    ok = payload.get("vnstat_ok")
    # 只接受真布尔或明确的假值：bool("false") 是 True，会把「vnstat 没就绪」
    # 当成就绪，读数照收 —— 宁可保守，只认 False/0/false/no/off。
    if ok is None:
        vnstat_ok = True
    elif isinstance(ok, bool):
        vnstat_ok = ok
    else:
        vnstat_ok = str(ok).strip().lower() not in ("", "0", "false", "no", "off")
    return {
        "rx": rx,
        "tx": tx,
        "offset_gb": offset,
        "peak_gb": peak,
        "month": month,
        "vnstat_ok": vnstat_ok,
    }


def compute(
    server: dict[str, Any],
    report: dict[str, Any],
    now: float | None = None,
) -> tuple[float | None, float, str]:
    """把一次上报折算成探针 GB，返回 (含修正的判定值, 不含修正的原始值, 丢弃原因)。

    值对是 (probe_gb, base_gb)：
      * `base_gb` —— vnstat 本月读数与脚本账本取大，不含修正值。脚本拿它回填账本，
        这样账本里存的永远是「机器真实跑掉的量」，不会被修正值重复累加。
      * `probe_gb` —— `base_gb + offset`，参与判定。

    值为 None 时原因非空，调用方据此决定要不要更新 `probe_last_at`：
    **只有真正落库的值才算「新鲜」**，否则一次失败的上报会把过期时间续上，
    探针看着在跑、其实一直是旧数。
    """
    if not report.get("vnstat_ok"):
        return None, 0.0, "vnstat 未就绪"

    stamp = now if now is not None else time.time()
    if report.get("month") and report["month"] != cdt_month(stamp):
        return None, 0.0, f"账期不符（脚本 {report['month']}，服务端 {cdt_month(stamp)}）"

    quota = float(server.get("quota_gb") or 0)
    offset = float(report.get("offset_gb") or 0)
    if quota > 0 and offset > quota:
        # 修正值填错（比如把池合计当成单机用量填了进来）。丢掉修正值，
        # 保留 vnstat 原始读数 —— 那个至少还是准的。
        log.warning(
            "探针修正值异常，已忽略：server=%s offset=%.2f quota=%.2f",
            server.get("id"),
            offset,
            quota,
        )
        offset = 0.0

    mode = normalize_net_mode(server.get("net_mode"))
    base = fold(mode, report["rx"], report["tx"])

    # 账本兜底：vnstat 库被删、重装系统之后本月值会掉回 0，但机器其实已经跑掉
    # 那么多流量了。脚本把历史最大读数带上来，这里取大，读数只增不减。
    peak = float(report.get("peak_gb") or 0)
    if quota > 0 and peak > quota * 1.5:
        peak = 0.0  # 账本本身被写坏了，宁可不用
    if peak > base:
        base = peak

    probe_gb = base + offset
    api_value = api_side(server)

    guarded = guard(probe_gb, api_value, quota)
    if guarded is None:
        return None, base, "读数超出合理范围（检查网卡与单位）"
    return guarded, base, ""


def apply(
    server: dict[str, Any],
    report: dict[str, Any],
    now: float | None = None,
    *,
    persist: bool = True,
) -> dict[str, Any]:
    """处理一次上报：折算 → 护栏 → 落库。返回给脚本的回执。

    `persist=False` 用于被限速的重复上报：照常折算并回执，只是不写库。
    回执必须是真实结果 —— 返回一个空的 `{"ok": true}` 会让脚本以为上报成功
    却看不到读数，排查时无法判断到底是限速还是逻辑丢包。
    """
    stamp = int(now if now is not None else time.time())
    value, base, reason = compute(server, report, stamp)
    if value is None:
        return {
            "ok": False,
            "reason": reason,
            "expect_month": cdt_month(stamp),
        }

    api_value = api_side(server)
    used = merge(api_value, value)
    if persist:
        repo.record_probe(int(server["id"]), value, stamp, used=used)
    return {
        "ok": True,
        "month": cdt_month(stamp),
        "probe_gb": round(value, 3),
        # 不含修正值的那份，脚本拿它回填账本 —— 账本里存修正值的话，
        # 下个月一翻页、offset 归零，读数会凭空掉下去。
        "base_gb": round(base, 3),
        "api_gb": None if api_value is None else round(api_value, 3),
        "used_gb": None if used is None else round(used, 3),
    }


def describe(server: dict[str, Any]) -> dict[str, Any]:
    """探针状态，给实例设置里那块卡片用。"""
    enabled = bool(str(server.get("probe_token_hash") or "").strip())
    value = current(server)
    last = int(server.get("probe_last_at") or 0)
    if not enabled:
        state = "disabled"
    elif not last:
        state = "pending"
    elif value is None:
        state = "stale"
    else:
        state = "active"
    # 脏值不能把整个详情接口打成 500：这列是 REAL，正常只会是数字或 NULL，
    # 但手工改过库、或旧版本留下的字符串会让 float() 直接抛。
    raw_probe = server.get("traffic_probe_gb")
    try:
        probe_gb = None if raw_probe is None else float(raw_probe)
    except (TypeError, ValueError):
        probe_gb = None
    # 这里**不做四舍五入**：实例卡片读的是 traffic_probe_gb 原值，这一侧若先
    # round(,3)，同一份读数会先被压成 8.155、再在前端取两位，和卡片差 0.01。
    # 只挡 NaN/Inf —— 它们序列化成 JSON 是非法的，会把整个详情接口打挂。
    # 显示精度统一交给前端 gb()，读数本身（含 vnstat 折算）保持原值。
    if probe_gb is not None and not math.isfinite(probe_gb):
        probe_gb = None
    return {
        "enabled": enabled,
        "state": state,
        "net_mode": normalize_net_mode(server.get("net_mode")),
        "probe_gb": probe_gb,
        "last_at": last,
    }
