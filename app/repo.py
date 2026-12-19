"""数据访问层：settings / servers / keepalives / shift groups / runs / events。"""

from __future__ import annotations

import json
import math
import threading
import time
from typing import Any

from . import aliyun, db, security

# 事件进度是「读-改-写」三段：对账线程与事件确认线程会同时追加同一条事件的进度，
# 无锁会丢更新。这把锁只保护进程内这两条后台线程的互斥（架构是单进程多线程）。
_event_lock = threading.Lock()

SENSITIVE_SETTINGS = {
    "admin_password",
    "totp_secret",
    "totp_recovery_codes",
    "ddns_cf_token",
    "ddns_cf_key",
    "notify_tg_token",
    "notify_mail_password",
    "notify_wh_headers",
    "notify_bark_device_key",
    "notify_bark_basic_password",
}


def is_hhmm(value: str) -> bool:
    """校验 HH:MM 时刻，支持 00:00–23:59。"""
    parts = value.split(":")
    if len(parts) != 2:
        return False
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        return False
    return 0 <= hour <= 23 and 0 <= minute <= 59


# --------------------------------------------------------------------------
# settings
# --------------------------------------------------------------------------

def get_settings() -> dict[str, str]:
    rows = db.query("SELECT key, value FROM settings")
    data = {row["key"]: row["value"] for row in rows}
    for key in SENSITIVE_SETTINGS:
        if data.get(key):
            try:
                data[key] = security.decrypt(data[key])
            except Exception:
                data[key] = ""
    return data


def get_setting(key: str, fallback: str = "") -> str:
    row = db.query_one("SELECT value FROM settings WHERE key=?", (key,))
    if row is None:
        return fallback
    value = row["value"]
    if key in SENSITIVE_SETTINGS and value:
        try:
            return security.decrypt(value)
        except Exception:
            return fallback
    return value


def set_settings(values: dict[str, str]) -> None:
    conn = db.connect()
    conn.execute("BEGIN")
    try:
        for key, value in values.items():
            stored = security.encrypt(value) if key in SENSITIVE_SETTINGS else value
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, stored),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def get_flag(key: str) -> bool:
    return db.query_one("SELECT 1 FROM flags WHERE key=?", (key,)) is not None


def set_flag(key: str) -> None:
    db.execute(
        "INSERT INTO flags(key, created_at) VALUES(?, ?) ON CONFLICT(key) DO NOTHING",
        (key, int(time.time())),
    )


def clear_flag(key: str) -> None:
    db.execute("DELETE FROM flags WHERE key=?", (key,))


def bump_flag(key: str) -> int:
    """把标记的计数 +1 并返回新值；标记不存在就从 1 开始（created_at 同时置为此刻）。

    只服务「同一条事件里累计了多少次」这类场景（目前是单机保活的重试次数）：
    机器躺一整天也只有一个事件，次数得有个地方存，不能靠数进度行 ——
    进度有上限、会被裁掉最旧的。
    """
    db.execute(
        "INSERT INTO flags(key, created_at, value) VALUES(?, ?, 1) "
        "ON CONFLICT(key) DO UPDATE SET value = value + 1",
        (key, int(time.time())),
    )
    row = db.query_one("SELECT value FROM flags WHERE key=?", (key,))
    return int(row["value"]) if row is not None else 1


def flag_age(key: str) -> float:
    """这个标记是多久以前设的（秒）；不存在返回 -1，表示「可以立刻执行」。"""
    row = db.query_one("SELECT created_at FROM flags WHERE key=?", (key,))
    if row is None:
        return -1.0
    return time.time() - float(row["created_at"])


def flag_value(key: str) -> int:
    """标记附带的值（巡检告警用它记「连续失败几次」）；不存在返回 0。"""
    row = db.query_one("SELECT value FROM flags WHERE key=?", (key,))
    return int(row["value"] or 0) if row is not None else 0


def clear_flags_like(prefix: str) -> None:
    """按前缀清一批标记（如 `dns_fail:a.example.com:` 的所有失败类型）。

    用 substr 比较而不是 LIKE：记录名里允许多种字符，`_` 在 LIKE 里是通配符，
    会把不该清的标记一起删掉。
    """
    db.execute(
        "DELETE FROM flags WHERE substr(key, 1, ?) = ?", (len(prefix), prefix)
    )


# --------------------------------------------------------------------------
# 会话注销黑名单
# --------------------------------------------------------------------------

def revoke_session(token_id: str, expires_at: int) -> None:
    """把一张票据拉黑到它自己过期为止。

    顺带清掉已过期条目：这张表只增不减会跟着时间越滚越大，而清理时机
    「正好有人注销」比定时任务简单得多。
    """
    if not token_id:
        return
    now = int(time.time())
    db.execute("DELETE FROM revoked_sessions WHERE expires_at <= ?", (now,))
    if int(expires_at) <= now:
        return  # 已经过期的票据不用记，它自己也进不来
    db.execute(
        "INSERT INTO revoked_sessions(token_id, expires_at) VALUES(?, ?) "
        "ON CONFLICT(token_id) DO UPDATE SET expires_at=excluded.expires_at",
        (token_id, int(expires_at)),
    )


def is_session_revoked(token_id: str) -> bool:
    if not token_id:
        return False
    row = db.query_one(
        "SELECT 1 FROM revoked_sessions WHERE token_id=? AND expires_at > ?",
        (token_id, int(time.time())),
    )
    return row is not None


# --------------------------------------------------------------------------
# servers
# --------------------------------------------------------------------------

SERVER_COLUMNS = (
    "id, label, access_key_id, access_key_secret, region_id, site, instance_id, "
    "quota_gb, threshold_gb, remark, traffic_used, instance_status, stop_mode, stopped_mode, "
    "public_ip, traffic_checked_at, status_checked_at, monthly_cost, balance_amount, "
    "billing_currency, billing_cycle, billing_updated_at, billing_error, created_at, sort_order, "
    "net_mode, probe_token_hash, probe_token, probe_last_at, traffic_api_gb, traffic_probe_gb"
)

# 站点取值只有两个；其余一律归一到中国站，避免脏数据流到 endpoint 解析里
SITE_TYPES = ("china", "international")

# 实例设置里可选的停机模式：StopCharging = 节省停机（不计规格费），Stop = 普通停机。
# 老库 / 脏值一律按节省停机处理：这是加上这个选项之前全项目的固定行为，升级后不变。
STOP_MODES = ("StopCharging", "Stop")
DEFAULT_STOP_MODE = "StopCharging"


def normalize_stop_mode(value: Any) -> str:
    mode = str(value or "").strip()
    return mode if mode in STOP_MODES else DEFAULT_STOP_MODE


def normalize_site(value: Any) -> str:
    site = str(value or "").strip().lower()
    return site if site in SITE_TYPES else "china"


def _server_row(row: Any, decrypt_secret: bool = False) -> dict[str, Any]:
    item = dict(row)
    item["site"] = normalize_site(item.get("site"))
    item["stop_mode"] = normalize_stop_mode(item.get("stop_mode"))
    secret = item.pop("access_key_secret", "") or ""
    item["secret_configured"] = bool(secret)
    # AK ID 本身不是密钥，但也没必要整条回给前端：打码后足够让用户核对「填的是哪一对」。
    # 之前这里漏了，前端只能拿 Secret 的掩码顶到 AccessKey ID 框里，看着像「密码跑到 ID 上」。
    item["access_key_id_masked"] = security.mask(str(item.get("access_key_id") or ""))
    if decrypt_secret:
        # 调用阿里云时必须拿明文，否则签出来的是密文
        if not secret:
            item["access_key_secret"] = ""
        else:
            try:
                item["access_key_secret"] = security.decrypt(secret)
            except Exception as exc:
                raise ValueError(
                    f"{item.get('label') or '该服务器'} 的 AccessKey Secret 解密失败，"
                    "通常是 master.key 被替换或丢失，请重新填写一遍 Secret"
                ) from exc
    else:
        # master.key 丢了 / 换了，解密会抛错：这里不能把整个列表接口带崩
        try:
            item["access_key_masked"] = security.mask(security.decrypt(secret))
        except Exception:
            item["access_key_masked"] = "⚠️ 解密失败"
            item["secret_configured"] = False
    return item


def list_servers(decrypt_secret: bool = False) -> list[dict[str, Any]]:
    # 手动排序优先：sort_order 非 0 的按 sort_order 升序；其余（含 0 默认）按 id。
    # 用一个统一键排序：sort_order 为 0 时退回一个基于 id 的稳定值。
    rows = db.query(
        f"SELECT {SERVER_COLUMNS} FROM servers ORDER BY "
        "CASE WHEN sort_order=0 THEN id + 1000000 ELSE sort_order END, id"
    )
    return [_server_row(row, decrypt_secret) for row in rows]


def get_server(server_id: int, decrypt_secret: bool = False) -> dict[str, Any] | None:
    row = db.query_one(f"SELECT {SERVER_COLUMNS} FROM servers WHERE id=?", (server_id,))
    return _server_row(row, decrypt_secret) if row else None


def _default_threshold(quota: float) -> float:
    """新建实例的默认阈值：设置里的「新建实例默认阈值（% 配额）」，缺省 90%。

    以前这里写死 quota*0.94（200→188），和设置页显示的 90% 不是一回事：
    用户以为新实例按 90% 停机，实际是 94%。国内包只有 20 GB 时差 0.8 GB，
    而阈值一旦超过配额就会被拒，所以默认值必须和设置页同一个口径。
    """
    row = db.query_one("SELECT value FROM settings WHERE key='traffic_threshold_pct'")
    try:
        pct = float(row["value"]) if row else 90.0
    except (TypeError, ValueError):
        pct = 90.0
    if not 0 < pct <= 100:
        pct = 90.0
    return round(quota * pct / 100, 1)


def _gb_value(raw: Any, default: float, label: str) -> float:
    """把配额 / 阈值转成有限浮点数。

    float("inf") 能绕过 quota>0、threshold<=quota 两个判断直接落库，之后所有
    返回服务器的接口都会因为 JSON 不接受 Infinity 变成 400，整页打不开；
    nan 则触发 SQLite 的 NOT NULL 约束变成 500。所以这里先挡在写入之前。
    """
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{label}必须是数字") from None
    if not math.isfinite(value):
        raise ValueError(f"{label}必须是有限数字")
    return value


def upsert_server(payload: dict[str, Any]) -> int:
    server_id = int(payload.get("id") or 0)
    label = str(payload.get("label") or "").strip()
    ak = str(payload.get("access_key_id") or "").strip()
    sk = str(payload.get("access_key_secret") or "").strip()
    region = str(payload.get("region_id") or "").strip()
    site = normalize_site(payload.get("site"))
    instance = str(payload.get("instance_id") or "").strip()
    # 编辑时先把原记录读出来：配额和阈值都只在真的传了的时候才改。老前端 / 只改
    # 别处的接口不带这两个字段，以前会被 `or 默认值` 静默重算（海外机 184 变 188、
    # 国内机被写成 20），现在一律沿用原值。
    existing = (
        db.query_one(
            "SELECT access_key_id, access_key_secret, site, instance_id, stop_mode, "
            "region_id, quota_gb, threshold_gb FROM servers WHERE id=?",
            (server_id,),
        )
        if server_id
        else None
    )
    if server_id and existing is None:
        raise ValueError("服务器不存在")
    # 配额默认为地域所属流量包的额度（中国内地 20 GB、非中国内地 200 GB），但不再是
    # 死值：阿里以后调免费额度、或者账号单独谈过配额，用户自己改就行。
    default_quota = aliyun.pool_quota_gb(region)
    raw_quota = payload.get("quota_gb")
    if raw_quota is None and existing is not None:
        kept_quota = float(existing["quota_gb"] or 0)
        old_region = str(existing["region_id"] or "")
        # 用户手改过的配额一概保留；只有「还是老地域的默认值」时才跟着新地域走。
        # 否则老前端（或 curl）只改地域、不带配额，会把一台中国内地机器留在
        # 200 GB 配额上，阈值 180 也照样合法，流量保护等于失效。
        follows_default = kept_quota <= 0 or (
            region != old_region
            and abs(kept_quota - aliyun.pool_quota_gb(old_region)) < 1e-6
        )
        raw_quota = default_quota if follows_default else kept_quota
    quota = _gb_value(raw_quota, default_quota, "配额")
    if quota <= 0:
        raise ValueError("配额必须是大于 0 的数字")
    raw_threshold = payload.get("threshold_gb")
    if raw_threshold is None and existing is not None:
        kept = float(existing["threshold_gb"] or 0)
        raw_threshold = kept if 0 < kept <= quota else None
    threshold = _gb_value(raw_threshold, _default_threshold(quota), "阈值")
    remark = str(payload.get("remark") or "").strip()
    stop_mode_raw = payload.get("stop_mode")
    # 没传（老前端 / 只改别处的接口）就保持原值；新建时落到默认的节省停机
    stop_mode = (
        normalize_stop_mode(stop_mode_raw) if stop_mode_raw is not None else ""
    )

    if not region:
        raise ValueError("地域不能为空")
    if threshold <= 0 or threshold > quota:
        raise ValueError(f"阈值必须大于 0 且不超过配额 {quota:g} GB")

    if server_id:
        if not ak:
            ak = existing["access_key_id"]
        if payload.get("site") is None:
            # 老前端不传这个字段时保持原值，别把已有配置默默重置成中国站
            site = normalize_site(existing["site"])
        if stop_mode_raw is None:
            # 同理：只调用其它字段的接口不能把停机模式重置回默认
            stop_mode = normalize_stop_mode(existing["stop_mode"])
        encrypted = security.encrypt(sk) if sk else existing["access_key_secret"]
        # 换了账号 / 实例 / 站点，旧账单就不是这台机器的了，必须清掉重查
        billing_changed = (
            ak != existing["access_key_id"]
            or instance != (existing["instance_id"] or "")
            or site != normalize_site(existing["site"])
        )
        reset_billing = (
            ", monthly_cost=NULL, balance_amount=NULL, billing_currency='', "
            "billing_cycle='', billing_updated_at=0, billing_error=''"
            if billing_changed
            else ""
        )
        db.execute(
            "UPDATE servers SET label=?, access_key_id=?, access_key_secret=?, region_id=?, "
            "site=?, instance_id=?, quota_gb=?, threshold_gb=?, remark=?, stop_mode=?"
            + reset_billing
            + " WHERE id=?",
            (
                label or ak[-6:],
                ak,
                encrypted,
                region,
                site,
                instance,
                quota,
                threshold,
                remark,
                stop_mode,
                server_id,
            ),
        )
        return server_id

    if not ak:
        raise ValueError("AccessKey ID 不能为空")
    if not sk:
        raise ValueError("新建服务器必须填写 AccessKey Secret")
    return db.insert(
        "INSERT INTO servers(label, access_key_id, access_key_secret, region_id, site, instance_id, "
        "quota_gb, threshold_gb, remark, stop_mode, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            label or ak[-6:],
            ak,
            security.encrypt(sk),
            region,
            site,
            instance,
            quota,
            threshold,
            remark,
            stop_mode or DEFAULT_STOP_MODE,
            int(time.time()),
        ),
    )


def reorder_servers(ordered_ids: list[int]) -> None:
    """按给定顺序持久化服务器排序：sort_order 从 1 开始递增。

    传进来的 ordered_ids 必须是「完整的有序 id 列表」，未列出的服务器
    sort_order 会被清零、回退到按 id 的自然顺序排在后面。
    """
    if not ordered_ids:
        return
    conn = db.connect()
    conn.execute("BEGIN")
    try:
        # 先把全部清零，避免「拖到前面后，原位置残留旧序号」
        conn.execute("UPDATE servers SET sort_order=0")
        for index, server_id in enumerate(ordered_ids, start=1):
            conn.execute(
                "UPDATE servers SET sort_order=? WHERE id=?",
                (index, int(server_id)),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def delete_server(server_id: int) -> None:
    used = db.query_one("SELECT 1 FROM shift_members WHERE server_id=?", (server_id,))
    if used is not None:
        raise ValueError("该服务器仍在某个换班组里，请先移出")
    # 多步删除包进一个事务：中途任何一条失败都整体回滚，别留半截状态。
    conn = db.connect()
    conn.execute("BEGIN")
    try:
        conn.execute("DELETE FROM servers WHERE id=?", (server_id,))
        conn.execute("DELETE FROM keepalives WHERE server_id=?", (server_id,))
        conn.execute("DELETE FROM traffic_samples WHERE server_id=?", (server_id,))
        # 这台机器专属的一次性标记一并清掉。SQLite 的 AUTOINCREMENT 不复用 id，
        # 留着不会被新机器撞上，但也没人再去清 —— 只能等 90 天的兜底清理，白占表。
        conn.execute(
            "DELETE FROM flags WHERE key IN (?,?,?,?,?,?,?)",
            (
                f"read_err:{server_id}",
                f"keepalive_err:{server_id}",
                f"keepalive_fail:{server_id}",
                f"keepalive_tries:{server_id}",
                # 休止时段标记：机器删了还留着，重新加一台同 id 永远进不了运行窗口
                f"keepalive_rest:{server_id}",
                f"keepalive_rest_fail:{server_id}",
                # 1.2.36 及以前用过的等待标记，已不再写入，顺手把残留扫掉
                f"keepalive_wait:{server_id}",
            ),
        )
        # 目标没了，DNS 绑定必须一并松掉，否则记录还挂在已经不存在的机器上
        conn.execute(
            "UPDATE dns_records SET target_kind='', target_id=0, last_ip='', "
            "last_status='', last_at=0, updated_at=? "
            "WHERE target_kind='server' AND target_id=?",
            (int(time.time()), server_id),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def update_server_site(server_id: int, site: str) -> None:
    """只改站点。费用接口自己探出来后调用，不动其它字段。"""
    db.execute("UPDATE servers SET site=? WHERE id=?", (normalize_site(site), server_id))


def update_server_billing(    server_id: int,
    *,
    monthly_cost: float | None = None,
    balance: float | None = None,
    currency: str = "",
    cycle: str = "",
    error: str = "",
    touch: bool = True,
) -> None:
    """写入费用快照。

    `monthly_cost` / `balance` 传 None 表示「这次没查到，保留旧值」，
    区别于「查到了但为 0」—— 后者要正常落 0，不能当成没有。
    """
    sets: list[str] = []
    params: list[Any] = []
    if monthly_cost is not None:
        sets.append("monthly_cost=?")
        params.append(float(monthly_cost))
    if balance is not None:
        sets.append("balance_amount=?")
        params.append(float(balance))
    if currency:
        sets.append("billing_currency=?")
        params.append(str(currency))
    if cycle:
        sets.append("billing_cycle=?")
        params.append(str(cycle))
    sets.append("billing_error=?")
    params.append(str(error or ""))
    if touch:
        sets.append("billing_updated_at=?")
        params.append(int(time.time()))
    params.append(server_id)
    db.execute(f"UPDATE servers SET {', '.join(sets)} WHERE id=?", params)


def update_server_runtime(
    server_id: int,
    *,
    traffic: float | None = None,
    traffic_api: float | None = None,
    traffic_probe: float | None = None,
    status: str | None = None,
    stopped_mode: str | None = None,
    public_ip: str | None = None,
    region_id: str | None = None,
) -> None:
    now = int(time.time())
    if traffic is not None:
        db.execute(
            "UPDATE servers SET traffic_used=?, traffic_checked_at=? WHERE id=?",
            (traffic, now, server_id),
        )
    # 两个原始读数分开存，只给界面展示用，不参与判定。
    # traffic_api 只在真的读到值时写：CDT 接口偶尔返回空，写 NULL 会让卡片
    # 那一行从「175.2」变成「未读取」，看起来像退步，其实只是这一轮没读上。
    if traffic_api is not None:
        db.execute(
            "UPDATE servers SET traffic_api_gb=? WHERE id=?", (traffic_api, server_id)
        )
    if traffic_probe is not None:
        db.execute(
            "UPDATE servers SET traffic_probe_gb=? WHERE id=?",
            (traffic_probe, server_id),
        )
    if status is not None:
        if public_ip:
            db.execute(
                "UPDATE servers SET instance_status=?, stopped_mode=?, public_ip=?, "
                "status_checked_at=? WHERE id=?",
                (status, stopped_mode or "", public_ip, now, server_id),
            )
        elif status.startswith("Stop") or "Releas" in status:
            # 停机/释放后公网 IP 确实没了，清掉才对
            db.execute(
                "UPDATE servers SET instance_status=?, stopped_mode=?, public_ip='', "
                "status_checked_at=? WHERE id=?",
                (status, stopped_mode or "", now, server_id),
            )
        else:
            # 运行中/启动中却拿不到公网 IP：多半是 DescribeInstances 瞬时缺字段。
            # 这时候把库里已经存着的 IP 抹成空，会让 DNS 目标判定、通知里的 IP 行
            # 集体变成空值，宁可先留着上一轮的读数。
            db.execute(
                "UPDATE servers SET instance_status=?, stopped_mode=?, "
                "status_checked_at=? WHERE id=?",
                (status, stopped_mode or "", now, server_id),
            )
    if region_id:
        # 从 ECS DescribeInstances 返回值动态回填真实地域，避免手工填错/漏填。
        # 配额只在「还是老地域的默认额度」或缺失时才跟着新地域走：用户按账号实际
        # 额度手改过的值不能被巡检覆盖，否则每次回填都还原一次。
        # 阈值超过配额（含改小配额的情况）时按百分比重算，合法值保留。
        row = db.query_one(
            "SELECT region_id, quota_gb, threshold_gb FROM servers WHERE id=?", (server_id,)
        )
        if row is not None and str(row["region_id"] or "") != region_id:
            old_region = str(row["region_id"] or "")
            quota = float(row["quota_gb"] or 0)
            if quota <= 0 or abs(quota - aliyun.pool_quota_gb(old_region)) < 1e-6:
                quota = aliyun.pool_quota_gb(region_id)
            threshold = float(row["threshold_gb"] or 0)
            if threshold <= 0 or threshold > quota:
                threshold = _default_threshold(quota)
            db.execute(
                "UPDATE servers SET region_id=?, quota_gb=?, threshold_gb=? WHERE id=?",
                (region_id, quota, threshold, server_id),
            )


def add_sample(server_id: int, used: float, status: str, source: str = "api") -> None:
    now = int(time.time())
    last = db.query_one(
        "SELECT used, ts FROM traffic_samples WHERE server_id=? ORDER BY ts DESC LIMIT 1",
        (server_id,),
    )
    if last is not None and now - last["ts"] < 600 and abs(last["used"] - used) < 0.001:
        return
    db.insert(
        "INSERT INTO traffic_samples(server_id, ts, used, status, source) VALUES(?,?,?,?,?)",
        (server_id, now, used, status, source),
    )


def last_sample_ts(server_id: int) -> int:
    """这台机器最近一次流量采样的时间戳；从没采过返回 0。

    用来区分「本月还没见过读数」（月初归零）和「本月读过又突然变空」（接口抖动）：
    同月内累计流量只会涨，空读数只能是丢了数据。
    """
    row = db.query_one(
        "SELECT MAX(ts) AS ts FROM traffic_samples WHERE server_id=?", (server_id,)
    )
    if row is None or row["ts"] is None:
        return 0
    return int(row["ts"])


def list_samples(server_id: int, hours: int = 72) -> list[dict[str, Any]]:
    since = int(time.time()) - hours * 3600
    rows = db.query(
        "SELECT ts, used, status, source FROM traffic_samples "
        "WHERE server_id=? AND ts>=? ORDER BY ts",
        (server_id, since),
    )
    return [dict(row) for row in rows]


# --------------------------------------------------------------------------
# 流量探针（vnstat）
# --------------------------------------------------------------------------

def set_probe_token(server_id: int, token_hash: str, token: str = "") -> None:
    """写入新令牌。换令牌不影响已生效的读数，只是旧脚本立刻失效。

    明文一起存：用户重装系统 / 换机器后要能在界面上再复制一次安装命令，
    每次重置令牌才能拿到命令太折腾。这个令牌只能给这一台实例上报读数。
    """
    db.execute(
        "UPDATE servers SET probe_token_hash=?, probe_token=? WHERE id=?",
        (token_hash, token, server_id),
    )


def set_net_mode(server_id: int, mode: str) -> None:
    """改公网计费口径。只影响下一次上报的折算方式，历史读数不回算。"""
    db.execute("UPDATE servers SET net_mode=? WHERE id=?", (mode, server_id))


def clear_probe(server_id: int) -> None:
    """停用探针：令牌、读数、时间戳一起清。

    必须把 traffic_probe_gb 也清成 NULL —— 只清令牌的话，下一轮巡检还会
    把那条旧读数当成「新鲜数据」取大，停用等于没停。
    """
    # traffic_used 顺手回落到最近一次的 API 值：不清的话，停用之后要等下一轮
    # 巡检（最长一个同步间隔）卡片才降下来，用户会以为「停用没生效」。
    db.execute(
        "UPDATE servers SET probe_token_hash='', probe_token='', probe_last_at=0, "
        "traffic_probe_gb=NULL, "
        "traffic_used = COALESCE(traffic_api_gb, traffic_used) WHERE id=?",
        (server_id,),
    )
    # 面板侧的探针账本一并清掉：曲线里 source='probe' 的点是探针读出来的，
    # 卸载之后既不再更新、也不会被 API 校准，留着就是一条永远挂在最后一根
    # 探针读数上的尾巴。api 样本不动，历史曲线照旧。
    db.execute(
        "DELETE FROM traffic_samples WHERE server_id=? AND source='probe'",
        (server_id,),
    )


def server_by_probe_token(token_hash: str) -> dict[str, Any] | None:
    """按令牌反查实例。空哈希一律不匹配，避免「没启用探针」被空串命中。"""
    if not token_hash:
        return None
    row = db.query_one(
        f"SELECT {SERVER_COLUMNS} FROM servers WHERE probe_token_hash=? LIMIT 1",
        (token_hash,),
    )
    return dict(row) if row else None


def record_probe(
    server_id: int, probe_gb: float, now: int, used: float | None = None
) -> None:
    """落一次探针读数。只写探针那一列、时间戳，以及（可选的）判定值。

    `traffic_checked_at` 故意不动：那个字段的意思是「API 什么时候读的」，
    被上报线程刷成现在，会让「流量多久没更新」的判断失真。

    `traffic_used` 由调用方算好传进来（`max(API, 探针)`）。这里不自己取大，
    是为了让「判定值怎么来的」只有一处定义 —— 巡检和上报走同一个 merge()。
    """
    if used is None:
        db.execute(
            "UPDATE servers SET traffic_probe_gb=?, probe_last_at=? WHERE id=?",
            (probe_gb, now, server_id),
        )
        return
    db.execute(
        "UPDATE servers SET traffic_probe_gb=?, probe_last_at=?, traffic_used=? "
        "WHERE id=?",
        (probe_gb, now, used, server_id),
    )


def latest_samples(server_id: int) -> dict[str, Any] | None:
    row = db.query_one(
        "SELECT used, ts FROM traffic_samples WHERE server_id=? ORDER BY ts DESC LIMIT 1",
        (server_id,),
    )
    return dict(row) if row else None


# --------------------------------------------------------------------------
# keepalives（单机保活）
# --------------------------------------------------------------------------

def list_keepalives() -> list[dict[str, Any]]:
    rows = db.query(
        "SELECT k.id, k.server_id, k.enabled, k.created_at, k.start_time, k.end_time, "
        "k.start_day, k.end_day, s.label, s.instance_status, s.stop_mode, "
        "s.stopped_mode, s.public_ip, s.traffic_used, s.quota_gb, s.threshold_gb, "
        "s.instance_id, s.region_id, s.site, s.status_checked_at "
        "FROM keepalives k JOIN servers s ON s.id=k.server_id ORDER BY k.id"
    )
    return [dict(row) for row in rows]


def get_keepalive(keepalive_id: int) -> dict[str, Any] | None:
    row = db.query_one("SELECT * FROM keepalives WHERE id=?", (keepalive_id,))
    return dict(row) if row else None


def keepalive_server_ids() -> set[int]:
    return {int(row["server_id"]) for row in db.query("SELECT server_id FROM keepalives WHERE enabled=1")}


def keepalive_schedules() -> dict[int, dict[str, Any]]:
    """server_id → 运行窗口。确认器每 5 秒一轮，别为每条事件单独查一次库。"""
    return {
        int(row["server_id"]): dict(row)
        for row in db.query(
            "SELECT server_id, enabled, start_time, end_time, start_day, end_day FROM keepalives"
        )
    }


def add_keepalive(
    server_id: int,
    enabled: bool = True,
    *,
    start_time: str = "",
    end_time: str = "",
    start_day: int = 0,
    end_day: int = 0,
) -> int:
    if db.query_one("SELECT 1 FROM servers WHERE id=?", (server_id,)) is None:
        raise ValueError("服务器不存在")
    enabled_val = 1 if enabled else 0
    # 原子 upsert：以前是「先查再插」，并发两个请求会同时撞上 server_id 的
    # UNIQUE 约束报 500。ON CONFLICT 覆盖开关与时间窗，不动 created_at。
    db.execute(
        "INSERT INTO keepalives(server_id, enabled, start_time, end_time, start_day, end_day, created_at) "
        "VALUES(?,?,?,?,?,?,?) "
        "ON CONFLICT(server_id) DO UPDATE SET enabled=excluded.enabled, "
        "start_time=excluded.start_time, end_time=excluded.end_time, "
        "start_day=excluded.start_day, end_day=excluded.end_day",
        (server_id, enabled_val, start_time, end_time, int(start_day), int(end_day), int(time.time())),
    )
    # 重新加入 / 改了窗口，旧的休止标记就作废
    _clear_keepalive_flags(server_id)
    row = db.query_one("SELECT id FROM keepalives WHERE server_id=?", (server_id,))
    return int(row["id"]) if row else 0


def _clear_keepalive_flags(server_id: int) -> None:
    """清掉这台机器的保活临时标记。暂停 / 移出 / 改窗口后必须清：

    keepalive_rest 留着，下一轮巡检会以为「还在休止时段」而不发「窗口恢复」；
    keepalive_resume_pending 留着，下次中断会被当成「窗口到点的延续」而不推通知。
    """
    db.execute(
        "DELETE FROM flags WHERE key IN (?,?,?)",
        (
            f"keepalive_rest:{server_id}",
            f"keepalive_rest_fail:{server_id}",
            f"keepalive_resume_pending:{server_id}",
        ),
    )


def set_keepalive_enabled(keepalive_id: int, enabled: bool) -> None:
    db.execute("UPDATE keepalives SET enabled=? WHERE id=?", (1 if enabled else 0, keepalive_id))
    if not enabled:
        row = db.query_one("SELECT server_id FROM keepalives WHERE id=?", (keepalive_id,))
        if row is not None:
            _clear_keepalive_flags(int(row["server_id"]))


def update_keepalive(
    keepalive_id: int,
    *,
    enabled: bool = True,
    start_time: str = "",
    end_time: str = "",
    start_day: int = 0,
    end_day: int = 0,
) -> None:
    """改开关与运行窗口。server_id 不可改 —— 换机器就是删一条再加一条。"""
    db.execute(
        "UPDATE keepalives SET enabled=?, start_time=?, end_time=?, start_day=?, end_day=? "
        "WHERE id=?",
        (
            1 if enabled else 0,
            start_time,
            end_time,
            int(start_day),
            int(end_day),
            keepalive_id,
        ),
    )


def delete_keepalive(keepalive_id: int) -> None:
    # 只删保活任务本身。DNS 绑定是用户在 DNS 页显式建立的，不跟着一起清 ——
    # 一台机器可能同时挂着别的用途的域名，删个保活就把人家的解析抹了太粗暴。
    row = db.query_one("SELECT server_id FROM keepalives WHERE id=?", (keepalive_id,))
    db.execute("DELETE FROM keepalives WHERE id=?", (keepalive_id,))
    if row is not None:
        _clear_keepalive_flags(int(row["server_id"]))


# --------------------------------------------------------------------------
# DNS 记录 + 绑定
# --------------------------------------------------------------------------

def list_dns_records() -> list[dict[str, Any]]:
    # 手动排序优先：拖过的按 sort_order 升序，没拖过的（0）按登记顺序跟在后面。
    return [
        dict(row)
        for row in db.query(
            "SELECT * FROM dns_records "
            "ORDER BY CASE WHEN sort_order=0 THEN rowid + 1000000 ELSE sort_order END, rowid"
        )
    ]


def reorder_dns_records(ordered: list[str]) -> None:
    """按给定顺序持久化记录排序：sort_order 从 1 开始递增。

    ordered 必须是「完整的有序记录名列表」；没列出来的记录 sort_order 清零，
    回退到登记顺序排在后面。不存在的记录名直接忽略，不会写脏数据。
    """
    if not ordered:
        return
    known = {str(row["record"]) for row in db.query("SELECT record FROM dns_records")}
    # 一个都不认识就直接返回：别把整张表的排序清零了当副作用
    if not any(str(record) in known for record in ordered):
        return
    conn = db.connect()
    conn.execute("BEGIN")
    try:
        conn.execute("UPDATE dns_records SET sort_order=0")
        for index, record in enumerate(ordered, start=1):
            name = str(record)
            if name not in known:
                continue
            conn.execute(
                "UPDATE dns_records SET sort_order=? WHERE record=?",
                (index, name),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def get_dns_record(record: str) -> dict[str, Any] | None:
    row = db.query_one("SELECT * FROM dns_records WHERE record=?", (record,))
    return dict(row) if row else None


def ensure_dns_record(record: str) -> None:
    """登记一条记录名。已存在时什么都不改，绑定与状态都保留。"""
    now = int(time.time())
    db.execute(
        "INSERT INTO dns_records(record, updated_at) VALUES(?, ?) "
        "ON CONFLICT(record) DO NOTHING",
        (record, now),
    )


def delete_dns_record(record: str) -> None:
    db.execute("DELETE FROM dns_records WHERE record=?", (record,))


def bind_dns_record(record: str, kind: str, target: int) -> None:
    """把记录绑到某个目标上。

    一条记录同时只能属于一个目标；反过来一个目标可以挂多条记录 ——
    一台机器用几个域名（www、api…）就绑几条，彼此互不影响。
    """
    db.execute(
        "UPDATE dns_records SET target_kind=?, target_id=?, updated_at=? WHERE record=?",
        (kind, target if kind else 0, int(time.time()), record),
    )


def unbind_dns_record(record: str) -> None:
    """解除绑定，记录本身留在 DNS 页（状态也保留，等下次被别的目标接手）。"""
    db.execute(
        "UPDATE dns_records SET target_kind='', target_id=0, last_ip='', last_status='', "
        "last_at=0, updated_at=? WHERE record=?",
        (int(time.time()), record),
    )


def dns_records_of(kind: str, target: int) -> list[str]:
    """这个目标当前占着哪些记录（按界面上的显示顺序）；没绑返回空列表。"""
    if not kind or not target:
        return []
    rows = db.query(
        "SELECT record FROM dns_records WHERE target_kind=? AND target_id=? "
        "ORDER BY CASE WHEN sort_order=0 THEN rowid + 1000000 ELSE sort_order END, rowid",
        (kind, target),
    )
    return [str(row["record"]) for row in rows]


def dns_record_of(kind: str, target: int) -> str:
    """这个目标当前占着的第一条记录；没绑返回空串。

    只用于「有没有绑」这种是非判断和界面展示，同步走 dns_records_of() 拿全量。
    """
    names = dns_records_of(kind, target)
    return names[0] if names else ""


def set_dns_state(record: str, ip: str, status: str, at: int | None = None) -> None:
    db.execute(
        "UPDATE dns_records SET last_ip=?, last_status=?, last_at=? WHERE record=?",
        (ip, status, int(at if at is not None else time.time()), record),
    )


# --------------------------------------------------------------------------
# 换班组 + 成员
# --------------------------------------------------------------------------

def list_groups() -> list[dict[str, Any]]:
    groups = [dict(row) for row in db.query("SELECT * FROM shift_groups ORDER BY id")]
    for group in groups:
        group["members"] = list_members(int(group["id"]))
    return groups


def get_group(group_id: int) -> dict[str, Any] | None:
    row = db.query_one("SELECT * FROM shift_groups WHERE id=?", (group_id,))
    if row is None:
        return None
    group = dict(row)
    group["members"] = list_members(group_id)
    return group


def list_members(group_id: int) -> list[dict[str, Any]]:
    rows = db.query(
        "SELECT m.id, m.group_id, m.server_id, m.position, m.hours, m.enabled, "
        "m.slot_name, m.start_time, m.end_time, m.days, m.start_day, m.end_day, "
        "s.label, s.instance_id, s.region_id, s.site, s.instance_status, s.stop_mode, s.stopped_mode, "
        "s.public_ip, s.traffic_used, s.quota_gb, s.threshold_gb, s.status_checked_at "
        "FROM shift_members m LEFT JOIN servers s ON s.id=m.server_id "
        "WHERE m.group_id=? ORDER BY m.position",
        (group_id,),
    )
    return [dict(row) for row in rows]


def _minutes_to_hhmm(minutes: int) -> str:
    """0–1440 分钟转 HH:MM。1440（午夜）写成 00:00，和库里「到午夜」的写法一致。"""
    minutes = max(0, min(1440, int(minutes))) % 1440
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _hhmm_to_minutes(value: str) -> int:
    """HH:MM 转当天分钟数，非法返回 -1（和 shift.py 的同名函数同口径）。"""
    if not is_hhmm(value or ""):
        return -1
    hour_text, minute_text = value.split(":")
    return int(hour_text) * 60 + int(minute_text)


def _slot_hours(start: str, end: str) -> float:
    """一段时刻覆盖多少小时；结束填 00:00 表示到午夜（= 1440 分钟）。"""
    start_minutes = _hhmm_to_minutes(start)
    end_minutes = _hhmm_to_minutes(end)
    if start_minutes < 0 or end_minutes < 0:
        return 0.0
    span = end_minutes - start_minutes if end_minutes > start_minutes else 1440 - start_minutes + end_minutes
    return round(span / 60, 2)


def _fill_day_slots(members: list[dict[str, Any]]) -> None:
    """一天一轮：工时由起止时刻反算；只发小时数的老写法从 0 点起顺序排。

    一天一轮只有「当天 0–24 点的一张排班表」这一种形态，工时只是给界面看的
    派生值。升级前的老组、外部脚本的老写法只发 hours，这里按各自小时数的比例
    铺满一整天（5 小时 + 2 小时 → 17:09 + 06:51）：照字面从 0 点排只剩 7 小时
    有人当班，等于把用户的运行时长砍掉一大半。要留空档就直接填起止时刻。
    """
    live = [m for m in members if m["enabled"]]
    if not live:
        return
    timed = [m for m in live if m["start_time"] and m["end_time"]]
    if timed and len(timed) != len(live):
        raise ValueError("一天一轮的组，每台启用的成员都要填起止时刻")
    if timed:
        for member in live:
            member["hours"] = _slot_hours(member["start_time"], member["end_time"])
        return

    weights = [float(m["hours"] or 0) for m in live]
    if sum(weights) <= 0:
        weights = [1.0] * len(live)
    total = sum(weights)
    cursor = 0
    for index, (member, weight) in enumerate(zip(live, weights)):
        end = 1440 if index == len(live) - 1 else cursor + max(1, round(weight / total * 1440))
        member["start_time"] = _minutes_to_hhmm(cursor)
        member["end_time"] = _minutes_to_hhmm(end)
        member["hours"] = round((end - cursor) / 60, 2)
        cursor = end


def _group_conflict(members: list[dict[str, Any]], group_id: int) -> str:
    """同一台服务器不能同时编进两个**启用**的换班组。

    两个启用组会把对方成员当成「非当班 → 该停机」，每轮对账互相启停，谁也静不
    下来，卡片状态来回跳。停用的组不参与，那是「先配好、暂不启用」的正常状态。
    """
    ids = {int(m["server_id"]) for m in members if m.get("enabled")}
    if not ids:
        return ""
    rows = db.query(
        "SELECT g.name, m.server_id FROM shift_groups g "
        "JOIN shift_members m ON m.group_id = g.id "
        "WHERE g.enabled=1 AND g.id<>? AND m.enabled=1",
        (group_id,),
    )
    for row in rows:
        server_id = int(row["server_id"])
        if server_id not in ids:
            continue
        server = get_server(server_id)
        label = str((server or {}).get("label") or f"#{server_id}")
        return (
            f"「{label}」已在换班组「{row['name']}」里，"
            "同一台服务器不能同时编进两个启用的换班组"
        )
    return ""


def upsert_group(payload: dict[str, Any]) -> int:
    group_id = int(payload.get("id") or 0)
    name = str(payload.get("name") or "").strip() or "换班组"
    enabled = 1 if payload.get("enabled", True) else 0
    failover = 1 if payload.get("failover_enabled", True) else 0
    # 排班周期：day = 一天一轮（按小时 / 固定时刻表），month = 一月一轮（按天）。
    # 没传就沿用库里的旧值，别把一月一轮的组顺手改回一天一轮。
    if "cycle" in payload:
        cycle = "month" if str(payload.get("cycle") or "").strip() == "month" else "day"
    else:
        row = db.query_one("SELECT cycle FROM shift_groups WHERE id=?", (group_id,))
        cycle = str((row["cycle"] if row else "") or "day")
    month_cycle = cycle == "month"
    # 一月一轮的换班时刻（组时区 HH:MM）：每段在那一天的这个点交接。
    # 老组 / 没传时按 0 点存，等价于升级前「换班日 0 点交接」的行为。
    if "switch_time" in payload:
        raw_switch = str(payload.get("switch_time") or "").strip()
    else:
        row = db.query_one("SELECT switch_time FROM shift_groups WHERE id=?", (group_id,))
        raw_switch = str((row["switch_time"] if row else "") or "")
    switch_time = raw_switch or "00:00"
    if month_cycle:
        if not is_hhmm(switch_time):
            raise ValueError(f"换班时刻「{switch_time}」格式应为 HH:MM")
        # 统一存成两位（"3:00" 也是合法输入），库里只留一种写法
        hour_text, minute_text = switch_time.split(":")
        switch_time = f"{int(hour_text):02d}:{int(minute_text):02d}"
    if not month_cycle:
        # 一天一轮的换班点由时刻表或小时数决定，这个字段留着只会误导
        switch_time = "00:00"
    # 组级运行窗口（一月一轮）：每天 window_start 开机到 window_end 停机。
    # 00:00/00:00 表示全天；终点早于起点表示跨午夜（20:00–次日 02:00）。没传沿用库里的旧值。
    if "window_start" in payload or "window_end" in payload:
        raw_ws = str(payload.get("window_start") or "").strip()
        raw_we = str(payload.get("window_end") or "").strip()
    else:
        row = db.query_one("SELECT window_start, window_end FROM shift_groups WHERE id=?", (group_id,))
        raw_ws = str((row["window_start"] if row else "") or "")
        raw_we = str((row["window_end"] if row else "") or "")
    window_start = raw_ws or "00:00"
    window_end = raw_we or "00:00"
    if month_cycle:
        if not is_hhmm(window_start):
            raise ValueError(f"运行窗口起点「{window_start}」格式应为 HH:MM")
        if not is_hhmm(window_end):
            raise ValueError(f"运行窗口终点「{window_end}」格式应为 HH:MM")
        hour_text, minute_text = window_start.split(":")
        window_start = f"{int(hour_text):02d}:{int(minute_text):02d}"
        hour_text, minute_text = window_end.split(":")
        window_end = f"{int(hour_text):02d}:{int(minute_text):02d}"
        # 起止相同只允许 00:00/00:00（全天），其余相等 = 零长度窗口
        if window_start == window_end and window_start != "00:00":
            raise ValueError("运行窗口的起点和终点不能相同（全天请用 00:00–00:00）")
    else:
        # 一天一轮没有组级运行窗口，这两个字段留着只会误导
        window_start = "00:00"
        window_end = "00:00"
    # 域名绑定已经挪到 DNS 页，这里只管老字段：没传就保持原值，别被整表提交清空
    if "ddns_record" in payload:
        ddns_record = str(payload.get("ddns_record") or "").strip()
    else:
        row = db.query_one("SELECT ddns_record FROM shift_groups WHERE id=?", (group_id,))
        ddns_record = str(row["ddns_record"] or "") if row else ""

    raw_members = payload.get("members") or []
    members: list[dict[str, Any]] = []
    seen: set[int] = set()
    for index, item in enumerate(raw_members):
        server_id = int(item.get("server_id") or 0)
        if not server_id:
            continue
        if server_id in seen:
            raise ValueError("同一台服务器不能在组里出现两次")
        seen.add(server_id)
        hours = float(item.get("hours") or 0)
        days = int(item.get("days") or 0)
        start_day = int(item.get("start_day") or 0)
        end_day = int(item.get("end_day") or 0)
        # 一天一轮的工时由起止时刻算出来（见下面的 _fill_day_slots），
        # 客户端传什么都不作数；一月一轮按起止日排，工时只是给界面看的估计值。
        if month_cycle and days < 0:
            raise ValueError("每台的天数不能是负数")
        slot_name = str(item.get("slot_name") or "").strip()
        start_time = str(item.get("start_time") or "").strip()
        end_time = str(item.get("end_time") or "").strip()
        if month_cycle:
            # 按月轮换没有小时边界，起止时刻没有意义，直接清空免得存脏数据
            start_time = ""
            end_time = ""
        # 时刻要么都空（老写法，下面按小时数比例铺满 0–24 点），要么都填且格式合法
        if (start_time and not end_time) or (end_time and not start_time):
            raise ValueError("班次起止时刻要成对填写")
        if start_time and not is_hhmm(start_time):
            raise ValueError(f"起始时刻「{start_time}」格式应为 HH:MM")
        if end_time and not is_hhmm(end_time):
            raise ValueError(f"结束时刻「{end_time}」格式应为 HH:MM")
        members.append(
            {
                "server_id": server_id,
                "position": index,
                "hours": hours,
                "days": days,
                "start_day": start_day,
                "end_day": end_day,
                "enabled": 1 if item.get("enabled", True) else 0,
                "slot_name": slot_name,
                "start_time": start_time,
                "end_time": end_time,
            }
        )

    if len(members) < 2:
        raise ValueError("换班组至少需要两台服务器")
    if month_cycle:
        # 一月一轮：位置由起止日决定，所以月中也能留空档（1–8 当班、9–14 停机、
        # 15–24 再当班）。两种写法都收：
        #   - 新写法：每台给 start_day / end_day
        #   - 老写法：只给 days，按 position 顺序从 1 号铺（脚本、老客户端）
        # 混填（有的给起止日、有的只给天数）直接报错，不猜用户想要哪一种。
        #
        # 只算启用的成员：停用的成员引擎根本不会给他排日子（active_members 会过滤），
        # 让他的天数参与校验，就会出现「界面上算出来 1–10 / 11–20 / 21–31，实际只排了
        # 1–10 / 11–31」这种表里不一。
        for member in members:
            if not member["enabled"]:
                member["days"] = 0
                member["start_day"] = 0
                member["end_day"] = 0
        live = [m for m in members if m["enabled"]]
        if not live:
            raise ValueError("至少需要一台启用的成员")
        explicit = [m for m in live if m["start_day"] > 0 or m["end_day"] > 0]
        if explicit and len(explicit) != len(live):
            raise ValueError("每台启用的成员都要填起止日，不能有的填、有的空")
        if explicit:
            for member in live:
                start, end = member["start_day"], member["end_day"]
                if not (1 <= start <= 31 and 1 <= end <= 31):
                    raise ValueError(f"「{start}–{end}」超出 1–31 的范围")
                if end < start:
                    raise ValueError(f"「{start}–{end}」止日不能早于起日")
                # 天数退化成派生值，库和引擎只认起止日
                member["days"] = end - start + 1
            # 按起日排序后逐段查重叠：同一天排两台，引擎只能随机挑一台，
            # 用户却以为两台都在跑，这种表必须保存前就拦住。
            ordered = sorted(live, key=lambda m: (m["start_day"], m["end_day"]))
            for prev, cur in zip(ordered, ordered[1:]):
                if cur["start_day"] <= prev["end_day"]:
                    raise ValueError(
                        f"「{prev['start_day']}–{prev['end_day']} 日」和 "
                        f"「{cur['start_day']}–{cur['end_day']} 日」有重叠，同一天只能排一台"
                    )
        else:
            # 老写法：按顺序从 1 号铺。天数全空时按 31 天平摊（除不尽的余数给最后一位）。
            if any(m["days"] > 0 for m in live) and any(m["days"] <= 0 for m in live):
                raise ValueError("一月一轮的组，每台启用的成员都要填天数")
            if all(m["days"] <= 0 for m in live):
                base = max(1, 31 // len(live))
                for index, member in enumerate(live):
                    member["days"] = (
                        base if index < len(live) - 1 else max(1, 31 - base * (len(live) - 1))
                    )
            total_days = sum(m["days"] for m in live)
            if total_days > 31:
                raise ValueError(f"合计 {total_days} 天，超过一个月最多 31 天")
            cursor = 1
            for member in live:
                start = cursor
                end = max(start, min(start + max(1, member["days"]) - 1, 31))
                member["start_day"], member["end_day"] = start, end
                member["days"] = end - start + 1
                cursor = end + 1
    else:
        # 一天一轮只有「当天 0–24 点的一张排班表」这一种形态：工时是时刻算出来的，
        # 不再有跨天累加的周期。老写法只发 hours 不发时刻的，按比例铺满 24 小时补上。
        _fill_day_slots(members)
        if not any(m["start_time"] and m["end_time"] for m in members if m["enabled"]):
            raise ValueError("至少需要一台启用的成员，并填好起止时刻")
    if enabled:
        conflict = _group_conflict(members, group_id)
        if conflict:
            raise ValueError(conflict)

    conn = db.connect()
    conn.execute("BEGIN")
    try:
        if group_id:
            if conn.execute("SELECT 1 FROM shift_groups WHERE id=?", (group_id,)).fetchone() is None:
                raise ValueError("换班组不存在")
            # 成员构成变了就重置轮换起点，避免时序错乱
            old = conn.execute(
                "SELECT server_id, hours, days, slot_name, start_time, end_time, "
                "start_day, end_day "
                "FROM shift_members WHERE group_id=? ORDER BY position",
                (group_id,),
            ).fetchall()
            old_row = conn.execute(
                "SELECT cycle, window_start, window_end FROM shift_groups WHERE id=?", (group_id,)
            ).fetchone() or {"cycle": "day", "window_start": "00:00", "window_end": "00:00"}
            old_cycle = str(old_row["cycle"] or "day")
            old_window = (str(old_row["window_start"] or "00:00"), str(old_row["window_end"] or "00:00"))
            old_signature = [
                (
                    row["server_id"],
                    row["hours"],
                    row["days"],
                    row["slot_name"],
                    row["start_time"],
                    row["end_time"],
                    row["start_day"],
                    row["end_day"],
                )
                for row in old
            ]
            new_signature = [
                (
                    m["server_id"],
                    m["hours"],
                    m["days"],
                    m["slot_name"],
                    m["start_time"],
                    m["end_time"],
                    m["start_day"],
                    m["end_day"],
                )
                for m in members
            ]
            conn.execute(
                "UPDATE shift_groups SET name=?, enabled=?, failover_enabled=?, ddns_record=?, "
                "cycle=?, switch_time=?, window_start=?, window_end=? WHERE id=?",
                (name, enabled, failover, ddns_record, cycle, switch_time, window_start, window_end, group_id),
            )
            # 成员构成、周期或运行窗口变了就重置轮换起点，避免时序错乱
            new_window = (window_start, window_end)
            if old_signature != new_signature or old_cycle != cycle or old_window != new_window:
                conn.execute(
                    "UPDATE shift_groups SET anchor_at=? WHERE id=?", (int(time.time()), group_id)
                )
            if old_window != new_window:
                # 运行窗口一变，一月一轮的班次起点（slot = 段首日 + 开机时刻）就全变了：
                # 旧 run 再也读不到，旧事件也会永远停在「进行中」（自动换班只开新事件，
                # 不收尾同组的旧事件）。这里就地收尾 + 清掉旧 run，让下一轮从干净的
                # 新班次重排一遍，用户看到的是一次「按新窗口重来」，而不是一堆死记录。
                now = int(time.time())
                for stale in conn.execute(
                    "SELECT id FROM events WHERE group_id=? AND status='running'",
                    (group_id,),
                ).fetchall():
                    conn.execute(
                        "UPDATE events SET status='done', finished_at=?, "
                        "detail='运行窗口已修改，本节中止' WHERE id=?",
                        (now, int(stale["id"])),
                    )
                conn.execute("DELETE FROM shift_runs WHERE group_id=?", (group_id,))
            conn.execute("DELETE FROM shift_members WHERE group_id=?", (group_id,))
        else:
            cur = conn.execute(
                "INSERT INTO shift_groups(name, enabled, failover_enabled, ddns_record, cycle, "
                "switch_time, window_start, window_end, anchor_at, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    name,
                    enabled,
                    failover,
                    ddns_record,
                    cycle,
                    switch_time,
                    window_start,
                    window_end,
                    int(time.time()),
                    int(time.time()),
                ),
            )
            group_id = int(cur.lastrowid or 0)

        for member in members:
            conn.execute(
                "INSERT INTO shift_members(group_id, server_id, position, hours, enabled, "
                "slot_name, start_time, end_time, days, start_day, end_day) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    group_id,
                    member["server_id"],
                    member["position"],
                    member["hours"],
                    member["enabled"],
                    member["slot_name"],
                    member["start_time"],
                    member["end_time"],
                    member["days"],
                    member["start_day"],
                    member["end_day"],
                ),
            )
        conn.execute("COMMIT")
        return group_id
    except Exception:
        conn.execute("ROLLBACK")
        raise


def delete_group(group_id: int) -> None:
    conn = db.connect()
    conn.execute("BEGIN")
    try:
        conn.execute("DELETE FROM shift_members WHERE group_id=?", (group_id,))
        conn.execute("DELETE FROM shift_runs WHERE group_id=?", (group_id,))
        conn.execute("DELETE FROM shift_groups WHERE id=?", (group_id,))
        conn.execute(
            "UPDATE dns_records SET target_kind='', target_id=0, last_ip='', "
            "last_status='', last_at=0, updated_at=? "
            "WHERE target_kind='group' AND target_id=?",
            (int(time.time()), group_id),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def reset_group_anchor(group_id: int) -> None:
    db.execute("UPDATE shift_groups SET anchor_at=? WHERE id=?", (int(time.time()), group_id))


# --------------------------------------------------------------------------
# 流量均衡组
# --------------------------------------------------------------------------

BALANCE_INTERVALS = (60, 180, 360, 720, 1440)
BALANCE_OFF_ACTIONS = ("keep", "stop")


def list_balance_groups() -> list[dict[str, Any]]:
    groups = [dict(row) for row in db.query("SELECT * FROM balance_groups ORDER BY id")]
    for group in groups:
        group["members"] = list_balance_members(int(group["id"]))
    return groups


def get_balance_group(group_id: int) -> dict[str, Any] | None:
    row = db.query_one("SELECT * FROM balance_groups WHERE id=?", (group_id,))
    if row is None:
        return None
    group = dict(row)
    group["members"] = list_balance_members(group_id)
    return group


def list_balance_members(group_id: int) -> list[dict[str, Any]]:
    rows = db.query(
        "SELECT m.id, m.group_id, m.server_id, m.position, m.off_action, m.enabled, "
        "s.label, s.instance_id, s.region_id, s.site, s.instance_status, s.stop_mode, "
        "s.stopped_mode, s.public_ip, s.traffic_used, s.quota_gb, s.threshold_gb, "
        "s.status_checked_at, s.traffic_checked_at "
        "FROM balance_members m LEFT JOIN servers s ON s.id=m.server_id "
        "WHERE m.group_id=? ORDER BY m.position",
        (group_id,),
    )
    return [dict(row) for row in rows]


def upsert_balance_group(payload: dict[str, Any]) -> int:
    group_id = int(payload.get("id") or 0)
    name = str(payload.get("name") or "").strip() or "均衡组"
    enabled = 1 if payload.get("enabled", True) else 0
    failover = 1 if payload.get("failover_enabled", True) else 0
    try:
        interval = int(payload.get("interval_minutes") or 60)
    except (TypeError, ValueError):
        raise ValueError("评估周期必须是一个整数分钟") from None
    if interval not in BALANCE_INTERVALS:
        raise ValueError("评估周期只能选 1、3、6、12、24 小时")
    try:
        diff_gb = float(payload.get("diff_gb") or 10)
    except (TypeError, ValueError):
        raise ValueError("差值阈值必须是数字") from None
    if not math.isfinite(diff_gb) or diff_gb < 1 or diff_gb > 200:
        raise ValueError("差值阈值应在 1–200 GB 之间")
    try:
        min_duty = int(payload.get("min_duty_minutes") or 30)
    except (TypeError, ValueError):
        raise ValueError("最短当班必须是整数分钟") from None
    if min_duty < 5 or min_duty > 1440:
        raise ValueError("最短当班应在 5–1440 分钟之间")

    raw_members = payload.get("members") or []
    members: list[dict[str, Any]] = []
    seen: set[int] = set()
    for index, item in enumerate(raw_members):
        server_id = int(item.get("server_id") or 0)
        if not server_id:
            continue
        if server_id in seen:
            raise ValueError("同一台服务器不能在组里出现两次")
        seen.add(server_id)
        action = str(item.get("off_action") or "keep").strip()
        if action not in BALANCE_OFF_ACTIONS:
            raise ValueError("下班动作只能是「保持运行」或「停机」")
        members.append(
            {
                "server_id": server_id,
                "position": index,
                "off_action": action,
                "enabled": 1 if item.get("enabled", True) else 0,
            }
        )
    if len(members) < 2:
        raise ValueError("流量均衡组至少要有 2 台实例")

    conn = db.connect()
    conn.execute("BEGIN")
    try:
        if group_id:
            conn.execute(
                "UPDATE balance_groups SET name=?, enabled=?, failover_enabled=?, "
                "interval_minutes=?, diff_gb=?, min_duty_minutes=? WHERE id=?",
                (name, enabled, failover, interval, diff_gb, min_duty, group_id),
            )
        else:
            cur = conn.execute(
                "INSERT INTO balance_groups(name, enabled, failover_enabled, interval_minutes, "
                "diff_gb, min_duty_minutes, created_at) VALUES(?,?,?,?,?,?,?)",
                (name, enabled, failover, interval, diff_gb, min_duty, int(time.time())),
            )
            group_id = int(cur.lastrowid)
        conn.execute("DELETE FROM balance_members WHERE group_id=?", (group_id,))
        for member in members:
            conn.execute(
                "INSERT INTO balance_members(group_id, server_id, position, off_action, enabled) "
                "VALUES(?,?,?,?,?)",
                (group_id, member["server_id"], member["position"], member["off_action"],
                 member["enabled"]),
            )
        conn.execute("COMMIT")
        return group_id
    except Exception:
        conn.execute("ROLLBACK")
        raise


def delete_balance_group(group_id: int) -> None:
    conn = db.connect()
    conn.execute("BEGIN")
    try:
        conn.execute("DELETE FROM balance_members WHERE group_id=?", (group_id,))
        conn.execute("DELETE FROM balance_state WHERE group_id=?", (group_id,))
        conn.execute("DELETE FROM balance_groups WHERE id=?", (group_id,))
        conn.execute(
            "UPDATE dns_records SET target_kind='', target_id=0, last_ip='', "
            "last_status='', last_at=0, updated_at=? "
            "WHERE target_kind='balance' AND target_id=?",
            (int(time.time()), group_id),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def get_balance_state(group_id: int) -> dict[str, Any] | None:
    row = db.query_one("SELECT * FROM balance_state WHERE group_id=?", (group_id,))
    return dict(row) if row else None


def balance_awaiting_ids() -> list[int]:
    """正处于「开机 / 切换 / 等成员到位」的均衡组。

    加速通道每 10 秒问一次，只靠这条查询判断要不要动 —— 不把整张组表连成员
    一起读出来，空闲时开销就是一个主键索引上的小查询。

    settling 也要算：域名已经切完、正在等成员停机到位，报告还没发。漏了它，
    「等待 N 台到位」就只能等下一轮日常巡检（默认 60 秒）才推进。
    清单要和 balance.AWAITING_PHASES 保持一致（那边反过来不能 import 本模块）。
    """
    rows = db.query(
        "SELECT group_id FROM balance_state "
        "WHERE phase IN ('starting','switching','settling')"
    )
    return [int(row["group_id"]) for row in rows]


def upsert_balance_state(group_id: int, **fields: Any) -> dict[str, Any]:
    current = get_balance_state(group_id) or {
        "group_id": group_id,
        "duty_server_id": 0,
        "prev_duty_id": 0,
        "phase": "idle",
        "stage": "",
        "slot_base_gb": 0.0,
        "cycle_key": "",
        "event_id": 0,
        "last_switch_at": 0,
        "next_eval_at": 0,
        "attempts": 0,
        "note": "",
        "settle": "",
        "updated_at": 0,
    }
    current.update({key: value for key, value in fields.items() if value is not None})
    current["updated_at"] = int(time.time())
    db.execute(
        "INSERT INTO balance_state(group_id, duty_server_id, prev_duty_id, phase, stage, "
        "slot_base_gb, cycle_key, event_id, last_switch_at, next_eval_at, attempts, note, "
        "settle, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(group_id) DO UPDATE SET duty_server_id=excluded.duty_server_id, "
        "prev_duty_id=excluded.prev_duty_id, phase=excluded.phase, stage=excluded.stage, "
        "slot_base_gb=excluded.slot_base_gb, cycle_key=excluded.cycle_key, "
        "event_id=excluded.event_id, last_switch_at=excluded.last_switch_at, "
        "next_eval_at=excluded.next_eval_at, attempts=excluded.attempts, "
        "note=excluded.note, settle=excluded.settle, updated_at=excluded.updated_at",
        (
            group_id,
            int(current.get("duty_server_id") or 0),
            int(current.get("prev_duty_id") or 0),
            str(current.get("phase") or "idle"),
            str(current.get("stage") or ""),
            float(current.get("slot_base_gb") or 0),
            str(current.get("cycle_key") or ""),
            int(current.get("event_id") or 0),
            int(current.get("last_switch_at") or 0),
            int(current.get("next_eval_at") or 0),
            int(current.get("attempts") or 0),
            str(current.get("note") or ""),
            str(current.get("settle") or ""),
            int(current.get("updated_at") or 0),
        ),
    )
    return current


# --------------------------------------------------------------------------
# shift runs
# --------------------------------------------------------------------------

def get_run(group_id: int, slot: str) -> dict[str, Any] | None:
    row = db.query_one("SELECT * FROM shift_runs WHERE group_id=? AND slot=?", (group_id, slot))
    return dict(row) if row else None


# 换班「正常」阶段：note 是异常原因（熔断 / 超限停机），回到这些阶段就该清掉，
# 否则界面上会一直挂着「全部成员流量超限」，而同一张卡片写着「已就绪、当班运行中」。
_HEALTHY_PHASES = ("pending", "switching", "settled", "failover", "manual")


def upsert_run(group_id: int, slot: str, **fields: Any) -> dict[str, Any]:
    now = int(time.time())
    if str(fields.get("phase") or "") in _HEALTHY_PHASES and "note" not in fields:
        fields["note"] = ""
    # started_at 是本班次「从什么时候开始处理」的锚点（换班超时按它算）。
    # 默认只在建行时写一次；抢占恢复那一处会显式传值，表示重新计时。
    reset_started = "started_at" in fields
    started_at = int(fields.pop("started_at")) if reset_started else now

    columns = ["group_id", "slot", "started_at", "updated_at", *fields.keys()]
    values: list[Any] = [group_id, slot, started_at, now, *fields.values()]
    # 以前是「先 INSERT 再 UPDATE」两条语句，中间崩掉会留一条只有 group_id/slot
    # 的空 run。合成一条原子 upsert：冲突时只覆盖本次带的字段 + updated_at，
    # 不动 started_at（每次对账都刷它，换班超时就永远等不到了）。
    update_keys = [*fields.keys(), "updated_at"]
    if reset_started:
        update_keys.insert(0, "started_at")
    updates = ", ".join(f"{key}=excluded.{key}" for key in update_keys)
    db.execute(
        f"INSERT INTO shift_runs({', '.join(columns)}) "
        f"VALUES({', '.join('?' * len(columns))}) "
        f"ON CONFLICT(group_id, slot) DO UPDATE SET {updates}",
        values,
    )
    return get_run(group_id, slot) or {}


def recent_runs(limit: int = 30) -> list[dict[str, Any]]:
    rows = db.query(
        "SELECT r.*, g.name AS group_name FROM shift_runs r "
        "LEFT JOIN shift_groups g ON g.id=r.group_id "
        "ORDER BY r.updated_at DESC LIMIT ?",
        (limit,),
    )
    return [dict(row) for row in rows]


def standby_ids(run: dict[str, Any]) -> list[int]:
    try:
        return [int(value) for value in json.loads(run.get("standby_server_ids") or "[]")]
    except Exception:
        return []


# --------------------------------------------------------------------------
# events
# --------------------------------------------------------------------------

def add_event(
    kind: str,
    title: str,
    detail: str = "",
    level: str = "info",
    group_id: int = 0,
    server_id: int = 0,
    status: str = "done",
    pending_status: str = "",
    pending_kind: str = "",
) -> int:
    """写入一条事件。返回事件 ID，供后续 add_event_progress 追加过程。

    status 取值：done（一次成型，历史事件）/ running（进行中）/ error（失败）。
    pending_status：异步事件待确认的目标状态（如 Stopped/Running），空串表示无需轮询。
    pending_kind：异步事件类型（manual/keepalive），确认器据此决定到位后是否补发通知。

    一次性事件（done / error）没有后续轮次往里追加进度，这里把 detail 按行拆成
    过程条目补上，保证**任何**事件点开都能看到「它做了什么」，不只是标题加一句摘要。
    """
    now = int(time.time())
    event_id = db.insert(
        "INSERT INTO events(ts, level, kind, group_id, server_id, title, detail, "
        "status, finished_at, pending_status, pending_kind, pending_ts) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            now,
            level,
            kind,
            group_id,
            server_id,
            title,
            detail,
            status,
            now if status != "running" else 0,
            pending_status if status == "running" else "",
            pending_kind if status == "running" else "",
            # 等待从这个时刻开始算（与 ts 相同）；retarget_event 改挂目标时会刷新
            now if status == "running" else 0,
        ),
    )
    if status != "running" and detail:
        for line in detail.splitlines():
            text = line.strip().lstrip("·-").strip()
            if text:
                add_event_progress(event_id, text)
    return event_id


def list_pending_events() -> list[dict[str, Any]]:
    """所有「进行中且需要轮询确认」的事件：确认器线程据此查状态、打完成标志。"""
    rows = db.query(
        "SELECT * FROM events WHERE status='running' AND pending_status<>'' "
        "ORDER BY id"
    )
    events = [dict(row) for row in rows]
    for event in events:
        event["progress"] = _parse_progress(event.get("progress"))
    return events


def pending_manual_exists(server_id: int, target_status: str) -> bool:
    """这台机器是否已有一条进行中、待确认到同一目标状态的手动开关机事件。

    用于幂等：手动开关机是异步的（下发指令后由确认器轮询到位），快速连点会
    重复下发启停指令并产生多条转圈事件，这里在下发前拦一道。
    """
    row = db.query_one(
        "SELECT 1 FROM events WHERE server_id=? AND status='running' "
        "AND pending_kind='manual' AND pending_status=?",
        (server_id, target_status),
    )
    return row is not None


def pending_event(server_id: int, pending_kind: str) -> dict[str, Any] | None:
    """这台机器还在等确认的那条事件（按类型取最新一条），没有返回 None。

    单机保活重试开机时用它复用同一条事件追加进度：一台机器一直起不来，
    不该每次重试都新开一条「保活拉起」。
    """
    row = db.query_one(
        "SELECT * FROM events WHERE server_id=? AND status='running' "
        "AND pending_kind=? ORDER BY id DESC LIMIT 1",
        (server_id, pending_kind),
    )
    return dict(row) if row else None


def running_pending_events(pending_kind: str) -> list[dict[str, Any]]:
    """所有「进行中」且带指定 pending_kind 的事件（巡检告警的收尾清理用）。"""
    rows = db.query(
        "SELECT * FROM events WHERE status='running' AND pending_kind=? ORDER BY id",
        (pending_kind,),
    )
    return [dict(row) for row in rows]


# 单个事件最多保留的进度条数，超出丢弃最旧的，防止长期卡住的事件把进度撑爆
PROGRESS_MAX_STEPS = 50


def add_event_progress(event_id: int, text: str, *, once: bool = False) -> None:
    """往事件的过程日志追加一条，并刷新 updated 时间戳（用 ts 近似当 updated_at）。

    相邻两条 text 相同就跳过，避免换班每轮 reconcile 反复追加同一条进度刷屏。
    once=True 时整条事件内出现过就不再追加（换班跨多轮，中间插了别的步骤后
    同一条进度还会再冒出来一次，用这个开关彻底去重）。
    单事件进度条数封顶 PROGRESS_MAX_STEPS，超出丢最旧的。
    """
    if not event_id:
        return
    # 读-改-写放进锁内：确认线程与对账线程会同时追加同一条事件的进度，无锁时
    # 两个线程都读到旧进度、各自 append 后覆盖写，后写者把先写者的进度挤掉。
    with _event_lock:
        now = int(time.time())
        row = db.query_one("SELECT progress FROM events WHERE id=?", (event_id,))
        if row is None:
            return
        try:
            progress = json.loads(row["progress"] or "[]")
        except Exception:
            progress = []
        if progress and progress[-1].get("text") == text:
            return
        if once and any(step.get("text") == text for step in progress):
            return
        progress.append({"ts": now, "text": text})
        if len(progress) > PROGRESS_MAX_STEPS:
            progress = progress[-PROGRESS_MAX_STEPS:]
        db.execute(
            "UPDATE events SET progress=? WHERE id=?",
            (json.dumps(progress, ensure_ascii=False), event_id),
        )


def get_event(event_id: int) -> dict[str, Any] | None:
    """取单条事件（含 progress）。查不到返回 None。"""
    if not event_id:
        return None
    row = db.query_one("SELECT * FROM events WHERE id=?", (int(event_id),))
    if row is None:
        return None
    event = dict(row)
    event["progress"] = _parse_progress(event.get("progress"))
    return event


def finish_event(event_id: int, status: str = "done", detail: str = "") -> None:
    """标记事件结束。status：done / error。"""
    if not event_id:
        return
    sets = ["status=?", "finished_at=?"]
    params: list[Any] = [status, int(time.time())]
    if detail:
        sets.append("detail=?")
        params.append(detail)
    params.append(event_id)
    # 只收尾「进行中」的事件：确认线程与对账线程可能同时 finish 同一条事件，
    # 加条件避免后到者把已收尾事件的状态/详情再覆盖一次（如 done 被改回 error）。
    db.execute(
        f"UPDATE events SET {', '.join(sets)} WHERE id=? AND status='running'",
        params,
    )


def update_event(
    event_id: int, *, title: str = "", detail: str = "", kind: str = "", level: str = ""
) -> None:
    """改写一条事件的标题 / 摘要 / 类型 / 级别（如「换班进行中」→「换班完成」），保留原 ts 与进度。"""
    if not event_id:
        return
    sets: list[str] = []
    params: list[Any] = []
    if title:
        sets.append("title=?")
        params.append(title)
    if detail:
        sets.append("detail=?")
        params.append(detail)
    if kind:
        sets.append("kind=?")
        params.append(kind)
    if level:
        sets.append("level=?")
        params.append(level)
    if not sets:
        return
    params.append(event_id)
    db.execute(f"UPDATE events SET {', '.join(sets)} WHERE id=?", params)


def retarget_event(event_id: int, pending_status: str, pending_kind: str) -> None:
    """把一条还在转的事件改成「等另一个目标状态」。

    典型场景：保活拉起事件转到一半，运行窗口关了 —— 它等的 Running 已经没意义，
    应当改等 Stopped（停机到位再收尾），而不是就地写一句「已暂停」了事。

    pending_ts 一起刷新：超时按「开始等这个目标」的时刻算。这条事件可能已经转了
    几小时（机器一直起不来），沿用原来的 ts 会让确认器下一轮直接把新目标判成
    「超时未确认」—— 停机指令刚下发就报失败，过程和结果全丢了。
    """
    if not event_id:
        return
    db.execute(
        "UPDATE events SET pending_status=?, pending_kind=?, pending_ts=? WHERE id=?",
        (pending_status, pending_kind, int(time.time()), event_id),
    )


def running_events(group_id: int, kinds: tuple[str, ...]) -> list[dict[str, Any]]:
    """这个组里还挂着「进行中」的事件（按类型筛）。

    用于防止流程被覆盖后留下一条永远转圈的旧事件。
    """
    if not kinds:
        return []
    placeholders = ",".join("?" * len(kinds))
    rows = db.query(
        f"SELECT * FROM events WHERE group_id=? AND status='running' "
        f"AND kind IN ({placeholders}) ORDER BY id DESC",
        (int(group_id), *kinds),
    )
    return [dict(row) for row in rows]


def list_events(
    limit: int = 200, kind: str = "", level: str = "", group_id: int = 0
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM events WHERE 1=1"
    params: list[Any] = []
    if kind:
        sql += " AND kind=?"
        params.append(kind)
    if level:
        sql += " AND level=?"
        params.append(level)
    if group_id:
        sql += " AND group_id=?"
        params.append(group_id)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    events = [dict(row) for row in db.query(sql, params)]
    for event in events:
        event["progress"] = _parse_progress(event.get("progress"))
    return events


def latest_event_id(kind: str, group_id: int = 0, max_age: int = 3600) -> int:
    """最近一条某类事件的 ID，用来给「已经记过的事件」补一条收尾进度。

    超限停机是两轮完成的：先记「已强制节省停机」，等实例真停稳了下一轮才发报告。
    报告那一步要追加到前一轮那条事件上，这里按类型 + 换班组取最近一条；
    加个时间窗，免得停用很久之后重新超限时写到一条陈年事件上。
    """
    sql = "SELECT id FROM events WHERE kind=? AND ts>=?"
    params: list[Any] = [kind, int(time.time()) - max_age]
    if group_id:
        sql += " AND group_id=?"
        params.append(group_id)
    sql += " ORDER BY id DESC LIMIT 1"
    row = db.query_one(sql, params)
    return int(row["id"]) if row else 0


def latest_server_event(
    server_id: int, kinds: tuple[str, ...], max_age: int = 600
) -> dict[str, Any] | None:
    """某台机器最近一条指定类型的事件，用来把后到的结果补回已收尾的事件。

    单机保活出窗口是两轮完成的：确认器先收尾「单机保活暂停」，巡检下一轮才真正
    下发停机。要更新的是那条已经 done 的事件，`pending_event()` 只找 running 的，
    所以单独给一个按 server + kind 取的查询。max_age 同样防写到陈年事件上。
    """
    if not kinds:
        return None
    placeholders = ",".join("?" for _ in kinds)
    params: list[Any] = [server_id, *kinds, int(time.time()) - max_age]
    row = db.query_one(
        f"SELECT * FROM events WHERE server_id=? AND kind IN ({placeholders}) AND ts>=? "
        "ORDER BY id DESC LIMIT 1",
        tuple(params),
    )
    return dict(row) if row else None


def _parse_progress(raw: str) -> list[dict[str, Any]]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def prune_events(days: int) -> None:
    now = int(time.time())
    cutoff = now - days * 86400
    # 还在 running 的事件不删：保活 / 换班事件本来就允许跨天，一台机器持续起不来
    # （长期欠费 / 长期无库存）时，事件可以合法地挂上十几天；按 ts 一刀切会把它
    # 在界面上凭空删掉，「已尝试 N 次」也从 1 重新数。
    db.execute("DELETE FROM events WHERE ts<? AND status<>'running'", (cutoff,))
    # flags 里既有 per-slot 的一次性去重键，也有「已让位」「已熔断」这类长期状态，
    # 统一按 90 天兜底清理，别跟着事件保留期一起删
    db.execute("DELETE FROM flags WHERE created_at<?", (now - max(days, 90) * 86400,))
    # shift_runs 必须留得比「最长班次」久：抢占恢复要靠上一轮 phase 判断，
    # 提前删掉会让重启后的当班被当成新班次，重复推一条换班完成
    db.execute("DELETE FROM shift_runs WHERE updated_at<?", (now - 30 * 86400,))
    db.execute("DELETE FROM traffic_samples WHERE ts<?", (now - 7 * 86400,))
