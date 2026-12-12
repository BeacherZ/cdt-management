"""阿里云 ECS / CDT 客户端封装。

用官方 SDK 保证签名正确；SDK 缺失时（纯前端调试）自动降级为 dry-run 桩。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import socket
import threading
import time
from typing import Any

from . import settings

log = logging.getLogger("cdt-management.aliyun")

try:  # pragma: no cover - 依赖是否装好由运行环境决定
    import requests.packages.urllib3.util.connection as urllib3_conn
    from aliyunsdkcore.client import AcsClient
    from aliyunsdkcore.request import CommonRequest
    from aliyunsdkecs.request.v20140526 import (
        DescribeInstancesRequest,
        StartInstancesRequest,
        StopInstancesRequest,
    )

    _SDK_READY = True
except Exception:  # pragma: no cover
    _SDK_READY = False
    urllib3_conn = None
    AcsClient = None  # type: ignore
    CommonRequest = None  # type: ignore
    DescribeInstancesRequest = None  # type: ignore
    StartInstancesRequest = None  # type: ignore
    StopInstancesRequest = None  # type: ignore

# 强制 IPv4，避免容器内 IPv6 路由不通导致 API 调用悬挂超时
if urllib3_conn is not None:
    try:
        urllib3_conn.allowed_gai_family = lambda: socket.AF_INET
    except Exception:
        pass


class AliyunError(RuntimeError):
    """带分类的阿里云调用错误。kind：stock / auth / throttle / transient / other。"""

    def __init__(self, message: str, *, kind: str = "") -> None:
        super().__init__(message)
        self.kind = kind


def classify_error(exc: Exception | str) -> str:
    """把异常归成大类，供上层决定重试策略：auth 停手、throttle 退避、stock 换机、transient 计重试。"""
    text = str(exc)
    low = text.lower()
    if any(hint in low for hint in _AUTH_ERROR_HINTS):
        return "auth"
    if any(hint in low for hint in _THROTTLE_HINTS):
        return "throttle"
    if any(hint in low for hint in _NO_STOCK_HINTS):
        return "stock"
    if any(hint in low for hint in _NET_ERROR_HINTS) or any(hint in low for hint in _TIMEOUT_HINTS):
        return "transient"
    return "other"


# SDK 原始异常动辄几百字符：整条签名 URL + 对象地址，还带 AccessKeyId / Signature。
# 直接写进事件既没法看，也等于把凭据摊在通知里。这里归成一句人话再往上抛。
_NET_ERROR_HINTS = (
    "network is unreachable",
    "max retries exceeded",
    "newconnectionerror",
    "failed to establish a new connection",
    "connection refused",
    "connection reset",
    "connection aborted",
    "temporary failure in name resolution",
    "name or service not known",
)
_TIMEOUT_HINTS = ("timed out", "timeout", "readtimeout")
_AUTH_ERROR_HINTS = (
    "signaturedoesnotmatch",
    "invalidaccesskeyid",
    "invalidaccesskeysecret",
    "authfailure",
    "authsitefail",
    "forbidden",
    "unauthorized",
    "accessdenied",
)
_THROTTLE_HINTS = ("throttling", "requestlimitexceeded", "serviceunavailable")
# 开机被阿里云拒掉时「库存不足」的几个错误码：抢占式规格售罄时会命中。
# 和限流 / 欠费 / 鉴权是两回事：库存等一会儿可能就有了，欠费 / 权限得人去处理。
_NO_STOCK_HINTS = ("insufficientinventory", "nostock")

_SECRET_PARAM_RE = re.compile(
    r"(?i)\b(Signature|AccessKeyId|AccessKeySecret|SecurityToken|SignatureNonce)=([^&\s'\"]+)"
)


def _error_host(text: str) -> str:
    match = re.search(r"host=(?:'|\")?([^'\",\s\)]+)", text)
    return match.group(1) if match else ""


def _redact(text: str) -> str:
    text = _SECRET_PARAM_RE.sub(r"\1=***", text)
    text = re.sub(r"<[^>]*object at 0x[0-9a-fA-F]+>", "<sdk-error>", text)
    # 对象地址每次调用都不一样。留着它，同一句错误在事件进度里「每行都不同」，
    # 相邻去重就失效了 —— 5 秒一轮的确认器能把一条保活事件刷满。
    text = re.sub(r"\b0x[0-9a-fA-F]{4,}\b", "0x***", text)
    return text.strip()


def brief_error(exc: Exception | str) -> str:
    """把 SDK 原始异常压成一句能直接放进事件/通知的话（脱敏 + 分类）。"""
    text = str(exc)
    low = text.lower()
    host = _error_host(text)

    if any(hint in low for hint in _NET_ERROR_HINTS):
        return f"网络不可达（{host}）" if host else "网络不可达"
    if any(hint in low for hint in _TIMEOUT_HINTS):
        return f"连接超时（{host}）" if host else "连接超时"
    if any(hint in low for hint in _AUTH_ERROR_HINTS):
        return "鉴权失败（AccessKey 无效或无权限）"
    if any(hint in low for hint in _THROTTLE_HINTS):
        return "接口限流，稍后重试"

    # 拿得到阿里云错误码就「错误码：消息」，否则脱敏后截断，绝不整段照搬
    code = ""
    message = ""
    get_code = getattr(exc, "get_error_code", None)
    get_msg = getattr(exc, "get_error_msg", None)
    if callable(get_code):
        try:
            code = str(get_code() or "").strip()
        except Exception:  # noqa: BLE001
            code = ""
    if callable(get_msg):
        try:
            message = str(get_msg() or "").strip()
        except Exception:  # noqa: BLE001
            message = ""
    if code and code.lower() not in ("sdk.httperror", "sdk.servererror", "sdk.clienterror"):
        # 这一支也要过 _redact：部分接口的 Message 会回显请求参数（含
        # AccessKeyId / Signature），整段照搬等于把凭据写进事件和通知。
        text = f"{code}：{message}" if message else code
        return _redact(text)[:140]
    return _redact(text)[:140]


# --------------------------------------------------------------------------
# endpoint 解析
#
# 站点只影响 BSS（费用/余额）：
#   中国站   business.aliyuncs.com             / cn-hangzhou
#   国际站   business.ap-southeast-1.aliyuncs.com / ap-southeast-1
# ECS 与 CDT 两个站用的是同一套域名（ecs.{region}.aliyuncs.com / cdt.aliyuncs.com），
# 所以换站点不会影响保活与流量统计，只在接账单类接口时才需要区分。
# 下面是 BSS 两个站点的 endpoint 对照。
# --------------------------------------------------------------------------

CDT_DOMAIN = "cdt.aliyuncs.com"
# CDT 是中心化接口，与实例所在地域无关，固定用香港
CDT_REGION = "cn-hongkong"

# CDT 免费额度按账号分两个池：中国内地 20 GB/月、非中国内地 200 GB/月。
# 中国香港算「非中国内地」，和所有海外地域共用一个池。
# 池内所有地域的用量合并累计（账号级），不是每台实例一份。
# 前端的同一套规则在 web/src/regions.ts 的 poolOf()，改这里记得同步。
CHINA_POOL = "china"
INTERNATIONAL_POOL = "international"

CHINA_POOL_QUOTA_GB = 20.0
INTERNATIONAL_POOL_QUOTA_GB = 200.0


def pool_of(region_id: str | None) -> str:
    """地域所属的 CDT 流量包：中国香港（含可用区）与其余海外地域 → 海外包。

    判定连同可用区一起认：`cn-hongkong-b` 这种带后缀的也归海外包。运行态会把
    ECS 返回的 RegionId 回填进库里，万一拿到的是 ZoneId，前缀判断会把香港的可用区
    误判成中国内地，于是配额从 200 掉到 20、阈值跟着压缩，机器会在远没到额度时
    就被停机 —— 这种误判必须是「宁可判成海外」。
    """
    region = (region_id or "").strip()
    if region.startswith("cn-hongkong"):
        return INTERNATIONAL_POOL
    if region.startswith("cn-"):
        return CHINA_POOL
    return INTERNATIONAL_POOL


def pool_quota_gb(region_id: str | None) -> float:
    """地域所属流量包的**默认**额度，用来给实例配额的初始值。

    只是个默认值：阿里调额度、或账号单独谈过配额时，用户在实例设置里直接改，
    这里不参与写入校验（改小配额时仍要保证阈值不超过它）。
    """
    if pool_of(region_id) == CHINA_POOL:
        return CHINA_POOL_QUOTA_GB
    return INTERNATIONAL_POOL_QUOTA_GB

BSS_ENDPOINTS: dict[str, tuple[str, str]] = {
    "china": ("cn-hangzhou", "business.aliyuncs.com"),
    "international": ("ap-southeast-1", "business.ap-southeast-1.aliyuncs.com"),
}


def ecs_domain(region: str) -> str:
    return f"ecs.{region}.aliyuncs.com"


def bss_endpoint(site: str) -> tuple[str, str]:
    """返回 (region, domain)：余额与账单接口按站点走不同域名。"""
    return BSS_ENDPOINTS.get(site, BSS_ENDPOINTS["china"])


# --------------------------------------------------------------------------
# 费用 / 余额（BSS OpenAPI 2017-12-14）
#
# 两个接口都是「按账号」维度的慢数据，做两层缓存：
#   aliyun 层：进程内 TTL（余额 6 小时），避免多个入口重复打接口
#   billing 层：落 SQLite，容器重启后不用立刻再查一遍
#
# 需要的 RAM 权限：AliyunBSSReadOnlyAccess（或 bss:QueryAccountBalance /
# bss:DescribeInstanceBill）。缺权限时会抛 AliyunError，由上层降级显示。
# --------------------------------------------------------------------------

BSS_VERSION = "2017-12-14"
BALANCE_TTL = 6 * 3600

# key: sha256(ak:site) 前 20 位 —— 不把明文 AccessKey 留在内存字典的键里
_balance_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_balance_lock = threading.Lock()


def _cache_key(account: dict) -> str:
    raw = f"{account.get('access_key_id') or ''}:{account.get('site') or 'china'}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def _bss_request(account: dict, action: str, params: dict[str, str] | None = None) -> dict[str, Any]:
    """BSS 接口统一入口：按站点选 region/domain，返回解析后的 JSON。"""
    region, domain = bss_endpoint(str(account.get("site") or "china"))
    client = _client(account, region)
    request = CommonRequest()
    request.set_domain(domain)
    request.set_version(BSS_VERSION)
    request.set_action_name(action)
    request.set_method("POST")
    for key, value in (params or {}).items():
        request.add_query_param(key, value)
    raw = client.do_action_with_exception(request)
    return json.loads(raw.decode("utf-8"))


# 站点选错时阿里云的回法：AuthSiteFail / NotApplicable + "site matches"
_SITE_ERROR_HINTS = ("AuthSiteFail", "NotApplicable", "site matches", "AuthPrincipal")


def _looks_like_site_error(exc: Exception) -> bool:
    text = str(exc)
    return any(hint in text for hint in _SITE_ERROR_HINTS)


def _bss_with_site_fallback(
    account: dict, action: str, params: dict[str, str] | None = None
) -> tuple[dict[str, Any], str]:
    """调 BSS；站点选错时换另一个站点重试一次。

    阿里云的 RAM 子账号是绑站点的：中国站账号打 business.aliyuncs.com 之外的域名
    会直接 AuthSiteFail。与其让用户对着错误码猜，不如自己试一遍 —— 成功就用哪个。
    返回 (数据, 实际生效的站点)。
    """
    site = str(account.get("site") or "china")
    try:
        return _bss_request(account, action, params), site
    except Exception as exc:  # noqa: BLE001
        if not _looks_like_site_error(exc):
            raise
        other = "international" if site == "china" else "china"
        try:
            data = _bss_request({**account, "site": other}, action, params)
        except Exception:  # noqa: BLE001
            # 换站也失败：原始错误更能说明问题（通常是没权限）
            raise exc from None
        log.info("BSS 站点自动纠正：%s -> %s（action=%s）", site, other, action)
        return data, other


def get_account_balance(account: dict, force: bool = False) -> dict[str, Any]:
    """账户余额（可用额度 AvailableAmount）。返回 {"amount": float, "currency": "CNY", "site": str}。

    同一 AK + 站点 6 小时内复用缓存：余额变动慢，没必要每次对账都问一遍。
    """
    if settings.DRY_RUN:
        state = _mock(account)
        return {
            "amount": float(state["balance"]),
            "currency": state["currency"],
            "site": str(account.get("site") or "china"),
        }

    key = _cache_key(account)
    now = time.time()
    with _balance_lock:
        cached = _balance_cache.get(key)
        if cached and not force and now - cached[0] < BALANCE_TTL:
            return dict(cached[1])

    try:
        data, site = _bss_with_site_fallback(account, "QueryAccountBalance")
    except Exception as exc:  # noqa: BLE001
        raise AliyunError(f"账户余额查询失败：{brief_error(exc)}") from exc

    payload = data.get("Data") or {}
    try:
        amount = float(payload.get("AvailableAmount") or 0)
    except (TypeError, ValueError):
        amount = 0.0
    currency = str(payload.get("Currency") or "").strip() or "CNY"
    value = {"amount": amount, "currency": currency, "site": site}

    with _balance_lock:
        _balance_cache[key] = (now, value)
    return dict(value)


def get_instance_bill(account: dict, cycle: str) -> dict[str, Any]:
    """某台实例在指定账期（YYYY-MM）的税前消费合计。

    DescribeInstanceBill 是一行一行明细（实例、云盘、带宽分开），所以这里做累加。
    返回 {"total": float, "site": str}，site 是实际生效的站点（可能被自动纠正过）。
    """
    if settings.DRY_RUN:
        return {
            "total": round(float(_mock(account)["cost"]), 2),
            "site": str(account.get("site") or "china"),
        }

    total = 0.0
    site = str(account.get("site") or "china")
    next_token = ""
    # DescribeInstanceBill 每页最多 300 行明细，费用按行累加；超过一页必须循
    # 环 NextToken 直到取空，否则多产品/多账单行的实例月费会被静默少算。
    for _ in range(100):  # 防御上限：正常远到不了 100 页，避免异常数据死循环
        params = {
            "BillingCycle": cycle,
            "InstanceID": str(account.get("instance_id") or ""),
            "Granularity": "MONTHLY",
            "MaxResults": "300",
        }
        if next_token:
            params["NextToken"] = next_token
        try:
            data, site = _bss_with_site_fallback(account, "DescribeInstanceBill", params)
        except Exception as exc:  # noqa: BLE001
            raise AliyunError(f"实例账单查询失败：{brief_error(exc)}") from exc

        items = (data.get("Data") or {}).get("Items") or []
        # 有的返回把数组包一层 {"Item": [...]}
        if isinstance(items, dict):
            items = items.get("Item") or []
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                total += float(item.get("PretaxAmount") or 0)
            except (TypeError, ValueError):
                continue

        next_token = str((data.get("Data") or {}).get("NextToken") or "")
        if not next_token:
            break
    return {"total": round(total, 2), "site": site}


def _client(
    account: dict, region: str | None = None, *, auto_retry: bool = True, timeout: int | None = None,
) -> "AcsClient":
    if not _SDK_READY:
        raise AliyunError("阿里云 SDK 未安装，无法调用真实接口")
    return AcsClient(
        account["access_key_id"],
        account["access_key_secret"],
        region or account["region_id"],
        auto_retry=auto_retry,
        timeout=int(timeout or settings.HTTP_TIMEOUT),
    )


class InstanceInfo:
    __slots__ = ("status", "stopped_mode", "public_ip", "region_id", "eip_id", "eip_detachable")

    def __init__(
        self, status: str, stopped_mode: str, public_ip: str, region_id: str = "",
        eip_id: str = "", eip_detachable: bool = True,
    ) -> None:
        self.status = status
        self.stopped_mode = stopped_mode
        self.public_ip = public_ip
        self.region_id = region_id
        self.eip_id = eip_id
        self.eip_detachable = eip_detachable

    def to_dict(self) -> dict[str, str]:
        return {
            "status": self.status,
            "stopped_mode": self.stopped_mode,
            "public_ip": self.public_ip,
            "region_id": self.region_id,
        }


def sdk_ready() -> bool:
    return _SDK_READY


# --------------------------------------------------------------------------
# dry-run 桩：内存里模拟实例状态流转，方便本地把换班流程跑完
# --------------------------------------------------------------------------

_MOCK: dict[str, dict[str, Any]] = {}
# 可重入：_mock_set 持锁时会再进 _mock
_MOCK_LOCK = threading.RLock()

# dry-run 下模拟云操作异步到位的延迟（秒）：start/stop 后进入 Starting/Stopping
# 中间态，等这个时长后才在 get_instance 里推进到最终态，便于验证「转圈确认」流程。
# 由 settings.MOCK_OP_DELAY 控制，测试可设 0 关闭延迟。


def _mock_op_delay() -> float:
    return settings.MOCK_OP_DELAY


def _mock_key(account: dict) -> str:
    return str(account.get("instance_id") or account.get("access_key_id") or "mock")


def _mock(account: dict) -> dict[str, Any]:
    key = _mock_key(account)
    with _MOCK_LOCK:
        state = _MOCK.get(key)
        if state is None:
            index = len(_MOCK) + 10
            # 用实例 ID 散列出一个稳定的偏移，演示数据里每台费用不同但不会每轮跳变
            seed = sum(ord(char) for char in key)
            quota = float(account.get("quota_gb") or 200)
            # 币种跟站点走：中国站人民币、国际站美元（真实 BSS 的 QueryAccountBalance
            # 返回的就是站点本币）。金额也按各自量级给 —— 国际站要是照人民币那套数字
            # 报上去，就成了「$1287.43」这种一眼假、截图也扎眼的数。
            if str(account.get("site") or "china") == "international":
                cost = quota * 0.011 + 1.2 + (seed % 90) / 100
                balance = 120 + seed % 480 + ((seed * 7) % 100) / 100
                currency = "USD"
            else:
                cost = quota * 0.072 + 9 + (seed % 420) / 100
                balance = 800 + seed % 1600 + ((seed * 7) % 100) / 100
                currency = "CNY"
            state = {
                "status": "Stopped",
                "stopped_mode": "StopCharging",
                # 47.243.x 是阿里云香港的公网段，看着像真的；
                # 这里只是内存桩，dry-run 下不会真的往 Cloudflare 写解析
                "public_ip": f"47.243.{index}.{20 + index}",
                "traffic": f"{quota * 0.42:.2f}",
                "cost": f"{cost:.2f}",
                "balance": f"{balance:.2f}",
                "currency": currency,
                # 异步流转辅助字段：目标状态 + 到位时刻（0 表示无进行中的操作）
                "pending_until": 0.0,
                "target_status": "",
            }
            _MOCK[key] = state
        return state


def _mock_set(account: dict, **fields: Any) -> None:
    with _MOCK_LOCK:
        state = _mock(account)
        state.update(fields)


def _mock_advance(state: dict[str, Any]) -> None:
    """dry-run 桩内部：若存在进行中的操作且已到延迟点，把状态推进到目标态。"""
    pending_until = float(state.get("pending_until") or 0)
    target = str(state.get("target_status") or "")
    if pending_until and target and time.time() >= pending_until:
        state["pending_until"] = 0.0
        state["target_status"] = ""
        state["status"] = target
        if target == "Stopped":
            # 停机目标态默认按节省停机
            state.setdefault("stopped_mode", "StopCharging")
        else:
            state["stopped_mode"] = ""


def _cdt_traffic_details(client: Any) -> tuple[list[dict[str, Any]], bool]:
    """拉全账号的 TrafficDetails，返回 (明细, 是否取全)。

    两点防御，都是「少算流量」的坑 —— 少算意味着保护失效，机器会一直开着烧钱：

    1. 字段位置：多数返回是顶层 `TrafficDetails`，但也见过包在 `Data` 里的。
       两种都认，找不到就当没有。
    2. 分页：该接口若返回 `NextToken`，只取第一页会漏掉后面的地域；按 token
       续拉（上限 5 页）。最后一页没取完时 `complete=False`，调用方据此拒绝
       把「没有这个地域」解释成「用量为 0」。
    """
    details: list[dict[str, Any]] = []
    token = ""
    for _ in range(5):
        request = CommonRequest()
        request.set_domain(CDT_DOMAIN)
        request.set_version("2021-08-13")
        request.set_action_name("ListCdtInternetTraffic")
        request.set_method("POST")
        if token:
            request.add_query_param("NextToken", token)
        raw = client.do_action_with_exception(request)
        data = json.loads(raw.decode("utf-8"))
        nested = data.get("Data")
        payload = nested if isinstance(nested, dict) else data
        details.extend(payload.get("TrafficDetails") or [])
        token = str(data.get("NextToken") or payload.get("NextToken") or "").strip()
        if not token:
            return details, True
    return details, False


def get_traffic_gb(account: dict) -> float | None:
    """CDT 当月出方向流量（GB），取实例所属流量包在账号内的合计。

    ListCdtInternetTraffic 只有地域维度（BusinessRegionId），没有实例维度；而阿里云
    的免费额度是按账号的两个池计算的：中国内地 20 GB/月、非中国内地 200 GB/月，
    同一池下所有地域的用量合并累计。所以这里把「同池地域」的明细全部相加：
    香港 / 新加坡 / 硅谷的机器读到同一个海外包合计，张家口 / 北京 / 上海的机器读到
    同一个国内包合计，两个池之间不串数。

    不能只取本机地域那一条：同池跨地域时（张家口 16 + 北京 5）单看哪一条都没到
    20 GB，包其实已经超了，保护会滞后。

    返回 None 表示「读数不可用」：明细为空；地域缺失（分不清哪个池，绝不把两个池
    加在一起）；分页没取全且一条同池明细都没看到。不在这里折算成 0.0，因为 0 的
    含义是「这个月没跑流量、不用停机」，会把保护悄悄关掉；交给调用方结合上次读数
    判断（见 shift._resolve_empty_traffic）。判空必须发生在过滤之前：先过滤的话，
    某台机器本月还没跑流量就会被当成接口抖动，月初重置那条路就断了。
    """
    if settings.DRY_RUN:
        return float(_mock(account)["traffic"])
    client = _client(account, CDT_REGION)
    try:
        details, complete = _cdt_traffic_details(client)
    except Exception as exc:
        raise AliyunError(f"CDT 流量查询失败：{brief_error(exc)}") from exc
    if not details:
        return None
    region = str(account.get("region_id") or "").strip()
    if not region:
        # 没有地域就分不清国内 / 海外：全加会把两个池混成一个（国内机拿 200 池的
        # 用量对 20 GB 配额，立刻误停）。宁可当读数不可用。
        return None
    pool = pool_of(region)
    matched = []
    for item in details:
        # 字段名两个版本都认：文档写 BusinessRegionId，少数返回里是 RegionId
        item_region = str(item.get("BusinessRegionId") or item.get("RegionId") or "").strip()
        if not item_region:
            continue
        if pool_of(item_region) == pool:
            matched.append(item)
    # 没匹配到同池明细且分页没取全：可能就在没拉到的那几页里，不能当成 0
    if not matched and not complete:
        return None
    total_bytes = sum(float(item.get("Traffic", 0) or 0) for item in matched)
    return total_bytes / (1024 ** 3)


def get_instance(account: dict) -> InstanceInfo:
    if settings.DRY_RUN:
        with _MOCK_LOCK:
            state = _mock(account)
            _mock_advance(state)
            # 先取 EIP：这一步会把「重启前存到库里的 EIP 状态」恢复回来并校正 public_ip。
            # 顺序反了的话，进程重启后 get_instance 会返回内存里现造的默认 IP。
            eip_id = _mock_instance_eip(account, state)
            return InstanceInfo(
                state["status"],
                state["stopped_mode"],
                state["public_ip"],
                str(account.get("region_id") or ""),
                eip_id,
            )
    client = _client(account)
    request = DescribeInstancesRequest.DescribeInstancesRequest()
    request.set_InstanceIds(json.dumps([account["instance_id"]]))
    try:
        raw = client.do_action_with_exception(request)
        data = json.loads(raw.decode("utf-8"))
        instances = (data.get("Instances") or {}).get("Instance") or []
        if not instances:
            # 实例被释放 / 实例 ID 填错 / 地域填错，返回的就是空列表。不拦住的话
            # 用户看到的是「实例状态查询失败：list index out of range」。
            raise AliyunError(
                "实例状态查询失败：实例不存在或已释放，请检查实例 ID 与地域"
            )
        instance = instances[0]
    except AliyunError:
        raise
    except Exception as exc:
        raise AliyunError(f"实例状态查询失败：{brief_error(exc)}") from exc

    status = str(instance.get("Status") or "")
    mode = str(instance.get("StoppedMode") or "")
    region = str(instance.get("RegionId") or instance.get("ZoneId") or "").strip()
    eip = instance.get("EipAddress") or {}
    if eip.get("IpAddress"):
        public_ip = str(eip["IpAddress"])
    else:
        addresses = (instance.get("PublicIpAddress") or {}).get("IpAddress") or []
        public_ip = str(addresses[0]) if addresses else ""
    return InstanceInfo(
        status, mode, public_ip, region, str(eip.get("AllocationId") or ""),
        str(eip.get("IsSupportUnassociate", True)).lower() != "false",
    )


def _error_code(exc: Exception) -> str:
    get_code = getattr(exc, "get_error_code", None)
    if not callable(get_code):
        return ""
    try:
        return str(get_code() or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def start_instance(account: dict) -> None:
    if settings.DRY_RUN:
        log.info("[dry-run] start %s", account.get("instance_id"))
        with _MOCK_LOCK:
            state = _mock(account)
            delay = _mock_op_delay()
            if delay <= 0:
                state["status"] = "Running"
                state["stopped_mode"] = ""
                state["pending_until"] = 0.0
                state["target_status"] = ""
            else:
                state["status"] = "Starting"
                state["stopped_mode"] = ""
                state["target_status"] = "Running"
                state["pending_until"] = time.time() + delay
        return
    client = _client(account)
    request = StartInstancesRequest.StartInstancesRequest()
    request.set_InstanceIds([account["instance_id"]])
    try:
        client.do_action_with_exception(request)
    except Exception as exc:
        # 网络/超时这类瞬态失败，开机指令可能已到达阿里云：先回查一次真实状态，
        # 已进入目标态就当作成功，避免上层下一轮重复下发开机、重复烧钱。
        if classify_error(exc) == "transient":
            try:
                if get_instance(account).status in ("Running", "Starting", "Pending"):
                    return
            except Exception:  # noqa: BLE001
                pass
        raw = f"{_error_code(exc)} {exc}".lower()
        if any(hint in raw for hint in _NO_STOCK_HINTS):
            # 原来只有 InsufficientInventory 一种，NoStock / OperationDenied.NoStock
            # 都落到「启动实例失败：…」，事件详情里看不出是库存没了还是配置错了。
            code = _error_code(exc) or "InsufficientInventory"
            raise AliyunError(
                f"库存不足（{code}），{account.get('region_id') or '该地域'} 暂无可用实例库存",
                kind="stock",
            ) from exc
        raise AliyunError(f"启动实例失败：{brief_error(exc)}", kind=classify_error(exc)) from exc


def stop_instance(account: dict, mode: str = "StopCharging", fallback: bool = False) -> str:
    """mode=StopCharging 为「节省停机」，不计实例规格费用。

    fallback=True 时，如果实例不支持节省停机（部分规格 / 包年包月按固定价），
    自动退化成普通停机，避免手动关机直接报错没法用。

    返回**实际生效**的停机模式（走了 fallback 就是 "Stop"），调用方据此写文案 ——
    退化成普通停机还报「已节省停机」是在骗人，那台机器照常收规格费。
    """
    if settings.DRY_RUN:
        log.info("[dry-run] stop %s mode=%s", account.get("instance_id"), mode)
        with _MOCK_LOCK:
            state = _mock(account)
            delay = _mock_op_delay()
            if delay <= 0:
                state["status"] = "Stopped"
                state["stopped_mode"] = mode
                state["pending_until"] = 0.0
                state["target_status"] = ""
            else:
                state["status"] = "Stopping"
                state["stopped_mode"] = mode
                state["target_status"] = "Stopped"
                state["pending_until"] = time.time() + delay
        return mode
    client = _client(account)
    request = StopInstancesRequest.StopInstancesRequest()
    request.set_InstanceIds([account["instance_id"]])
    request.set_StoppedMode(mode)
    try:
        client.do_action_with_exception(request)
        return mode
    except Exception as exc:
        # 瞬态失败时停机指令可能已到达：回查一次，已进入停机态就当作成功，
        # 避免对一台已在停机的实例二次下发、还把停机模式无谓降级。
        if classify_error(exc) == "transient":
            try:
                if get_instance(account).status in ("Stopped", "Stopping"):
                    return mode
            except Exception:  # noqa: BLE001
                pass
        if fallback and mode != "Stop":
            log.warning("节省停机失败，退化为普通停机: %s", brief_error(exc))
            request.set_StoppedMode("Stop")
            try:
                client.do_action_with_exception(request)
                return "Stop"
            except Exception as retry_exc:  # noqa: BLE001
                raise AliyunError(
                    f"停止实例失败：{brief_error(retry_exc)}", kind=classify_error(retry_exc)
                ) from retry_exc
        raise AliyunError(f"停止实例失败：{brief_error(exc)}", kind=classify_error(exc)) from exc


# --------------------------------------------------------------------------
# VPC 弹性公网 IP
# --------------------------------------------------------------------------

class EIPRequestError(AliyunError):
    """uncertain 表示无法根据接口返回确认写操作有没有受理。"""

    def __init__(self, message: str, *, uncertain: bool = True) -> None:
        super().__init__(message)
        self.uncertain = uncertain


def _vpc_eip_request(
    account: dict, action: str, *, timeout: int | None = None, **params: Any,
) -> dict[str, Any]:
    region = account["region_id"]
    # 写操作由业务层核对状态后处理，避免 SDK 自行发出新的请求。
    kwargs: dict[str, Any] = {"auto_retry": False}
    if timeout:
        kwargs["timeout"] = timeout
    client = _client(account, **kwargs)
    request = CommonRequest()
    request.set_domain(f"vpc.{region}.aliyuncs.com")
    request.set_protocol_type("https")
    request.set_version("2016-04-28")
    request.set_action_name(action)
    request.set_method("POST")
    request.add_query_param("RegionId", region)
    for key, value in params.items():
        request.add_query_param(key, value)
    try:
        return json.loads(client.do_action_with_exception(request).decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        code = _error_code(exc)
        status = getattr(exc, "get_http_status", lambda: None)()
        # 业务拒绝与传输/服务端中断区别对待。限流和冲突也需要读回实际状态。
        rejected = (
            str(status) in ("400", "401", "403", "404")
            and bool(code) and not any(word in code.lower() for word in (
                "sdk.", "timeout", "throttl", "internal", "busy", "conflict",
            ))
        )
        # 带上 AK 尾号：多账号/多子用户场景里，最常见的坑就是「权限加给了 A，
        # 面板里填的却是 B 的 AK」，不给尾号只能靠猜。
        ak_tail = str(account.get("access_key_id") or "")[-4:] or "----"
        if code == "Forbidden.RAM":
            # 把阿里云原话带上：它偶尔会点明「哪个 action 被策略拒绝」，
            # 比我们自己的固定文案有用得多（截断，避免整段 HTML 错误页塞进弹窗）。
            raw = ""
            get_msg = getattr(exc, "get_error_msg", None)
            if callable(get_msg):
                try:
                    raw = " ".join(str(get_msg() or "").split())
                except Exception:  # noqa: BLE001
                    raw = ""
            detail = f"当前 RAM 凭据（AK 尾号 {ak_tail}）未获准执行 vpc:{action}"
            if raw:
                detail += f"；阿里云：{raw[:140]}"
        else:
            detail = brief_error(exc)
        raise EIPRequestError(detail, uncertain=not rejected) from exc


def describe_eip(account: dict, *, allocation_id: str = "", name: str = "") -> dict[str, Any] | None:
    """按已知资源 ID 或本次操作独有的名称查询，空结果与读失败分开。"""
    if bool(allocation_id) == bool(name):
        raise ValueError("查询 EIP 必须提供 AllocationId 或名称")
    field, value = ("AllocationId", allocation_id) if allocation_id else ("Name", name)
    if settings.DRY_RUN:
        with _MOCK_LOCK:
            resources = _mock_eips(account)
            matches = [dict(row) for row in resources.values() if row.get(field) == value]
    else:
        params = {"AllocationId": allocation_id} if allocation_id else {"EipName": name}
        payload = _vpc_eip_request(account, "DescribeEipAddresses", **params, PageSize=10)
        rows = (payload.get("EipAddresses") or {}).get("EipAddress") or []
        if str(payload.get("TotalCount")) != str(len(rows)) or not isinstance(rows, list):
            raise EIPRequestError("EIP 查询结果不完整")
        matches = [row for row in rows if row.get(field) == value]
        if len(matches) != len(rows):
            raise EIPRequestError("EIP 查询结果与筛选条件不一致")
    if len(matches) > 1:
        raise EIPRequestError("EIP 查询返回多个匹配资源")
    return matches[0] if matches else None


def describe_eip_address(
    account: dict, ip: str, *, timeout: int | None = None,
) -> dict[str, Any] | None:
    """按公网 IP 直接查 EIP，一次调用拿到带宽/计费/带宽包。

    预览路径刻意只打一次阿里云接口：原来串行调「实例 + EIP + 带宽包」三次，
    单次超时 12s 且自动重试，最坏能拖到几十秒，经 Cloudflare 隧道时会被掐成 502。
    EIP 记录本身已带 Bandwidth / InternetChargeType / BandwidthPackageId，
    不需要再查实例和带宽包。
    """
    if not ip:
        return None
    if settings.DRY_RUN:
        with _MOCK_LOCK:
            resources = _mock_eips(account)
            return next((dict(row) for row in resources.values() if row.get("IpAddress") == ip), None)
    payload = _vpc_eip_request(
        account, "DescribeEipAddresses", timeout=timeout, EipAddress=ip, PageSize=50,
    )
    rows = (payload.get("EipAddresses") or {}).get("EipAddress") or []
    if not isinstance(rows, list):
        raise EIPRequestError("EIP 查询结果格式异常")
    matches = [row for row in rows if str(row.get("IpAddress") or "") == ip]
    if len(matches) > 1:
        raise EIPRequestError("同一 IP 返回了多个 EIP 资源")
    return matches[0] if matches else None


def allocate_eip(account: dict, profile: dict[str, str], name: str, token: str) -> str:
    if settings.DRY_RUN:
        with _MOCK_LOCK:
            resources = _mock_eips(account)
            allocation_id = f"eip-mock-{token}"
            octets = int(token[:4], 16) % (254 * 254)
            resources.setdefault(allocation_id, {
                **profile, "ChargeType": profile["InstanceChargeType"],
                "AllocationId": allocation_id, "Name": name,
                "IpAddress": f"47.246.{octets // 254 + 1}.{octets % 254 + 1}",
                "Status": "Available", "InstanceId": "", "InstanceType": "",
            })
            _store_mock_eips(account, resources)
            return allocation_id
    payload = _vpc_eip_request(account, "AllocateEipAddress", **profile, Name=name, ClientToken=token)
    allocation_id = str(payload.get("AllocationId") or "")
    if not allocation_id:
        raise EIPRequestError("申请接口未返回 AllocationId")
    return allocation_id


def associate_eip(account: dict, allocation_id: str, token: str) -> None:
    if settings.DRY_RUN:
        _mock_eip_change(account, allocation_id, "Associating", "InUse")
        return
    _vpc_eip_request(
        account, "AssociateEipAddress", AllocationId=allocation_id, ClientToken=token,
        InstanceType="EcsInstance", InstanceId=account["instance_id"],
    )


def unassociate_eip(account: dict, allocation_id: str, token: str) -> None:
    if settings.DRY_RUN:
        _mock_eip_change(account, allocation_id, "Unassociating", "Available")
        return
    _vpc_eip_request(
        account, "UnassociateEipAddress", AllocationId=allocation_id, ClientToken=token,
        InstanceType="EcsInstance", InstanceId=account["instance_id"],
    )


def release_eip(account: dict, allocation_id: str) -> None:
    if settings.DRY_RUN:
        _mock_eip_change(account, allocation_id, "Releasing", "")
        return
    _vpc_eip_request(account, "ReleaseEipAddress", AllocationId=allocation_id)


def describe_bandwidth_package(account: dict, package_id: str) -> dict[str, Any] | None:
    if settings.DRY_RUN:
        with _MOCK_LOCK:
            return _mock_bandwidth_package(account, package_id)
    payload = _vpc_eip_request(
        account, "DescribeCommonBandwidthPackages", BandwidthPackageId=package_id, PageSize=10,
    )
    rows = (payload.get("CommonBandwidthPackages") or {}).get("CommonBandwidthPackage") or []
    if not isinstance(rows, list) or str(payload.get("TotalCount")) != str(len(rows)):
        raise EIPRequestError("共享带宽包查询结果不完整")
    if len(rows) > 1 or (rows and rows[0].get("BandwidthPackageId") != package_id):
        raise EIPRequestError("共享带宽包查询结果与请求不一致")
    return rows[0] if rows else None


def add_bandwidth_package_ip(account: dict, package_id: str, allocation_id: str, token: str) -> None:
    if settings.DRY_RUN:
        _mock_bandwidth_package_change(account, package_id, allocation_id, joining=True)
        return
    _vpc_eip_request(
        account, "AddCommonBandwidthPackageIp", BandwidthPackageId=package_id,
        IpInstanceId=allocation_id, IpType="EIP", ClientToken=token,
    )


def remove_bandwidth_package_ip(account: dict, package_id: str, allocation_id: str, token: str) -> None:
    if settings.DRY_RUN:
        _mock_bandwidth_package_change(account, package_id, allocation_id, joining=False)
        return
    _vpc_eip_request(
        account, "RemoveCommonBandwidthPackageIp", BandwidthPackageId=package_id,
        IpInstanceId=allocation_id, ClientToken=token,
    )


def _load_mock_eips(account: dict, state: dict[str, Any]) -> None:
    from . import db

    if state.get("eip_store_checked") or not db._initialized:
        return
    state["eip_store_checked"] = True
    row = db.query_one(
        "SELECT resources FROM mock_eip_resources WHERE instance_key=?", (_mock_eip_key(account),),
    )
    if row:
        state["eips"] = json.loads(row["resources"])
        state["public_ip"] = next((
            eip["IpAddress"] for eip in state["eips"].values()
            if eip["Status"] in ("InUse", "Unassociating")
        ), "")


def _mock_instance_eip(account: dict, state: dict[str, Any]) -> str:
    _load_mock_eips(account, state)
    if "eips" in state:
        for row in _mock_eips(account).values():
            if row["Status"] in ("InUse", "Unassociating"):
                return str(row["AllocationId"])
        return ""
    return _mock_initial_eip(account)


def _mock_initial_eip(account: dict) -> str:
    digest = hashlib.sha256(_mock_eip_key(account).encode()).hexdigest()[:16]
    return f"eip-mock-{digest}"


def _mock_eips(account: dict) -> dict[str, dict]:
    state = _mock(account)
    _load_mock_eips(account, state)
    if "eips" not in state:
        allocation_id = _mock_initial_eip(account)
        state["eips"] = {allocation_id: {
            "AllocationId": allocation_id, "IpAddress": state["public_ip"], "Status": "InUse",
            "InstanceId": account["instance_id"], "InstanceType": "EcsInstance",
            "Bandwidth": "200", "ISP": "BGP", "ChargeType": "PostPaid",
            "InternetChargeType": "PayByTraffic", "Netmode": "public",
        }}
    resources = state["eips"]
    changed = False
    now = time.time()
    for allocation_id, row in list(resources.items()):
        if "_package_until" in row and now >= row["_package_until"]:
            changed = True
            del row["_package_until"]
            if row.pop("_package_action") == "join":
                row["Bandwidth"] = row["BandwidthPackageBandwidth"]
            else:
                row["Bandwidth"] = row.pop("EipBandwidth")
                for field in ("BandwidthPackageId", "BandwidthPackageBandwidth", "BandwidthPackageType",
                              "_package_charge_type"):
                    row.pop(field, None)
        if "_until" not in row or now < row["_until"]:
            continue
        changed = True
        del row["_until"]
        target = row.pop("_target")
        if not target:
            del resources[allocation_id]
            continue
        row["Status"] = target
        attached = target == "InUse"
        row["InstanceId"] = account["instance_id"] if attached else ""
        row["InstanceType"] = "EcsInstance" if attached else ""
        state["public_ip"] = row["IpAddress"] if attached else ""
    if changed:
        _store_mock_eips(account, resources)
    return resources


def _mock_eip_key(account: dict) -> str:
    return f"{account.get('region_id') or ''}:{_mock_key(account)}"


def _store_mock_eips(account: dict, resources: dict[str, dict]) -> None:
    from . import db

    db.execute(
        "INSERT INTO mock_eip_resources(instance_key,resources) VALUES (?,?) "
        "ON CONFLICT(instance_key) DO UPDATE SET resources=excluded.resources",
        (_mock_eip_key(account), json.dumps(resources)),
    )


def _mock_eip_change(account: dict, allocation_id: str, status: str, target: str) -> None:
    with _MOCK_LOCK:
        resources = _mock_eips(account)
        row = resources.get(allocation_id)
        expected = "InUse" if status == "Unassociating" else "Available"
        if row is None or row["Status"] != expected:
            raise EIPRequestError("模拟 EIP 状态不允许此操作", uncertain=False)
        if status == "Releasing" and row.get("BandwidthPackageId"):
            raise EIPRequestError("模拟 EIP 必须先移出共享带宽包", uncertain=False)
        if status == "Associating" and any(other["Status"] in (
            "InUse", "Unassociating", "Associating"
        ) for other in resources.values()):
            raise EIPRequestError("模拟实例仍有 EIP 关联", uncertain=False)
        row.update(Status=status, _until=time.time() + _mock_op_delay(), _target=target)
        _store_mock_eips(account, resources)
        _mock_eips(account)


def _mock_bandwidth_package(account: dict, package_id: str) -> dict | None:
    members = [row for row in _mock_eips(account).values() if row.get("BandwidthPackageId") == package_id]
    if not members:
        return None
    first = members[0]
    states = {"join": "BINDING", "leave": "UNBINDING"}
    return {
        "BandwidthPackageId": package_id, "RegionId": account["region_id"],
        "Bandwidth": first["BandwidthPackageBandwidth"], "ISP": first["ISP"],
        "Status": "Available", "BusinessStatus": "Normal", "BizType": "Default",
        "InstanceChargeType": "PostPaid",
        "InternetChargeType": first.get("_package_charge_type", "PayByDominantTraffic"),
        "PublicIpAddresses": {"PublicIpAddresse": [{
            "AllocationId": row["AllocationId"], "IpInstanceId": row["AllocationId"], "IpType": "EIP",
            "BandwidthPackageIpRelationStatus": states.get(row.get("_package_action"), "BINDED"),
            "CommonBandwidthPackageIpBandwidth": row.get("CommonBandwidthPackageIpBandwidth", ""),
        } for row in members]},
    }


def _mock_bandwidth_package_change(account: dict, package_id: str, allocation_id: str, *, joining: bool) -> None:
    with _MOCK_LOCK:
        package = _mock_bandwidth_package(account, package_id)
        resources = _mock_eips(account)
        row = resources.get(allocation_id)
        if package is None or row is None or row["Status"] != "Available" or row.get("_package_action"):
            raise EIPRequestError("模拟 EIP 状态不允许修改共享带宽包", uncertain=False)
        current_package = row.get("BandwidthPackageId")
        if joining:
            if current_package or row["ISP"] != package["ISP"]:
                raise EIPRequestError("模拟 EIP 的包归属或线路不符合加包条件", uncertain=False)
            row.update(
                EipBandwidth=row["Bandwidth"], BandwidthPackageId=package_id,
                BandwidthPackageType="CommonBandwidthPackage", BandwidthPackageBandwidth=package["Bandwidth"],
                _package_charge_type=package["InternetChargeType"], _package_action="join",
            )
        elif current_package == package_id:
            row["_package_action"] = "leave"
        else:
            raise EIPRequestError("模拟 EIP 不在此共享带宽包", uncertain=False)
        row["_package_until"] = time.time() + _mock_op_delay()
        _store_mock_eips(account, resources)
        _mock_eips(account)
