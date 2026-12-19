"""配置一键加密备份与原子恢复。

设计原则：
- 备份文件使用用户提供的口令（PBKDF2-HMAC-SHA256 + AES-256-GCM）加密，不绑定源机器 master.key，
  可直接跨服务器 / 跨容器导入恢复；
- 恢复时自动用目标机器自己的 master.key 重新加密所有敏感字段（AK/SK、DNS Token、通知密钥）；
- 刻意不覆盖目标机器的管理员登录凭据与 2FA 配置，防止迁移到新环境后把自己锁在门外；
- 运行态瞬时表（shift_runs / balance_state / flags / eip_replacements / events）恢复时清空，
  避免带入旧宿主机残留锁，下一轮巡检自动对齐真实状态。
"""

from __future__ import annotations

import json
import time
from typing import Any

from . import db, repo, security, settings

# 这些键属于目标宿主机的登录/会话/内部状态，导出和恢复都跳过
_SKIP_SETTINGS = {
    "admin_username",
    "admin_password",
    "initialized",
    "session_epoch",
    "totp_enabled",
    "totp_secret",
    "totp_recovery_codes",
    "last_login_ip",
}


def _collect_payload() -> dict[str, Any]:
    all_settings = repo.get_settings()
    export_settings = {
        k: v for k, v in all_settings.items() if k not in _SKIP_SETTINGS
    }

    servers: list[dict[str, Any]] = []
    for row in db.query("SELECT * FROM servers ORDER BY sort_order ASC, id ASC"):
        item = dict(row)
        secret_plain = ""
        if item.get("access_key_secret"):
            try:
                secret_plain = security.decrypt(str(item["access_key_secret"]))
            except Exception:
                secret_plain = ""
        servers.append(
            {
                "id": int(item["id"]),
                "label": str(item.get("label") or ""),
                "access_key_id": str(item.get("access_key_id") or ""),
                "access_key_secret": secret_plain,
                "region_id": str(item.get("region_id") or ""),
                "site": str(item.get("site") or "china"),
                "instance_id": str(item.get("instance_id") or ""),
                "quota_gb": float(item.get("quota_gb") or 200),
                "threshold_gb": float(item.get("threshold_gb") or 188),
                "remark": str(item.get("remark") or ""),
                "sort_order": int(item.get("sort_order") or 0),
                "stop_mode": str(item.get("stop_mode") or "StopCharging"),
                "net_mode": str(item.get("net_mode") or "eip"),
                "probe_token_hash": str(item.get("probe_token_hash") or ""),
                "probe_token": str(item.get("probe_token") or ""),
                "probe_last_at": int(item.get("probe_last_at") or 0),
                "traffic_used": item.get("traffic_used"),
                "traffic_api_gb": item.get("traffic_api_gb"),
                "traffic_probe_gb": item.get("traffic_probe_gb"),
                "traffic_checked_at": int(item.get("traffic_checked_at") or 0),
                "monthly_cost": item.get("monthly_cost"),
                "balance_amount": item.get("balance_amount"),
                "billing_currency": str(item.get("billing_currency") or ""),
                "billing_cycle": str(item.get("billing_cycle") or ""),
                "billing_updated_at": int(item.get("billing_updated_at") or 0),
            }
        )

    keepalives = [
        {
            "id": int(r["id"]),
            "server_id": int(r["server_id"]),
            "enabled": int(r["enabled"] or 0),
            "start_time": str(r["start_time"] or ""),
            "end_time": str(r["end_time"] or ""),
            "start_day": int(r["start_day"] or 0),
            "end_day": int(r["end_day"] or 0),
            "created_at": int(r["created_at"] or 0),
        }
        for r in db.query("SELECT * FROM keepalives ORDER BY id ASC")
    ]

    shift_groups = [
        {
            "id": int(r["id"]),
            "name": str(r["name"] or ""),
            "enabled": int(r["enabled"] or 0),
            "failover_enabled": int(r["failover_enabled"] or 0),
            "ddns_record": str(r["ddns_record"] or ""),
            "anchor_at": int(r["anchor_at"] or 0),
            "created_at": int(r["created_at"] or 0),
            "cycle": str(r["cycle"] or "day"),
            "switch_time": str(r["switch_time"] or "00:00"),
            "window_start": str(r["window_start"] or "00:00"),
            "window_end": str(r["window_end"] or "00:00"),
        }
        for r in db.query("SELECT * FROM shift_groups ORDER BY id ASC")
    ]

    shift_members = [
        {
            "group_id": int(r["group_id"]),
            "server_id": int(r["server_id"]),
            "position": int(r["position"] or 0),
            "hours": float(r["hours"] or 12),
            "enabled": int(r["enabled"] or 0),
            "slot_name": str(r["slot_name"] or ""),
            "start_time": str(r["start_time"] or ""),
            "end_time": str(r["end_time"] or ""),
            "days": int(r["days"] or 0),
        }
        for r in db.query("SELECT * FROM shift_members ORDER BY group_id ASC, position ASC")
    ]

    balance_groups = [
        {
            "id": int(r["id"]),
            "name": str(r["name"] or ""),
            "enabled": int(r["enabled"] or 0),
            "failover_enabled": int(r["failover_enabled"] or 0),
            "interval_minutes": int(r["interval_minutes"] or 60),
            "diff_gb": float(r["diff_gb"] or 10),
            "min_duty_minutes": int(r["min_duty_minutes"] or 30),
            "created_at": int(r["created_at"] or 0),
        }
        for r in db.query("SELECT * FROM balance_groups ORDER BY id ASC")
    ]

    balance_members = [
        {
            "group_id": int(r["group_id"]),
            "server_id": int(r["server_id"]),
            "position": int(r["position"] or 0),
            "off_action": str(r["off_action"] or "keep"),
            "enabled": int(r["enabled"] or 0),
        }
        for r in db.query("SELECT * FROM balance_members ORDER BY group_id ASC, position ASC")
    ]

    dns_records = [
        {
            "record": str(r["record"] or ""),
            "target_kind": str(r["target_kind"] or ""),
            "target_id": int(r["target_id"] or 0),
            "sort_order": int(r["sort_order"] or 0),
        }
        for r in db.query("SELECT * FROM dns_records ORDER BY sort_order ASC, record ASC")
    ]

    cutoff_30d = int(time.time()) - 30 * 86400
    traffic_samples = [
        {
            "server_id": int(r["server_id"]),
            "ts": int(r["ts"] or 0),
            "used": float(r["used"] or 0),
            "status": str(r["status"] or ""),
            "source": str(r["source"] or "api"),
        }
        for r in db.query(
            "SELECT server_id, ts, used, status, source FROM traffic_samples "
            "WHERE ts >= ? ORDER BY ts DESC LIMIT 5000",
            (cutoff_30d,),
        )
    ]

    return {
        "schema_version": 1,
        "app_version": settings.VERSION,
        "exported_at": int(time.time()),
        "settings": export_settings,
        "servers": servers,
        "keepalives": keepalives,
        "shift_groups": shift_groups,
        "shift_members": shift_members,
        "balance_groups": balance_groups,
        "balance_members": balance_members,
        "dns_records": dns_records,
        "traffic_samples": traffic_samples,
    }


def _summarize(payload: dict[str, Any], envelope: dict[str, Any]) -> dict[str, Any]:
    return {
        "app_version": str(payload.get("app_version") or envelope.get("app_version") or ""),
        "exported_at": int(payload.get("exported_at") or envelope.get("created_at") or 0),
        "counts": {
            "servers": len(payload.get("servers") or []),
            "keepalives": len(payload.get("keepalives") or []),
            "shift_groups": len(payload.get("shift_groups") or []),
            "balance_groups": len(payload.get("balance_groups") or []),
            "dns_records": len(payload.get("dns_records") or []),
            "settings": len(payload.get("settings") or {}),
        },
    }


def _parse_envelope(content: str | dict[str, Any]) -> dict[str, Any]:
    if isinstance(content, dict):
        return content
    text = str(content or "").strip()
    if not text:
        raise ValueError("请选择备份文件")
    try:
        parsed = json.loads(text)
    except Exception as exc:
        raise ValueError("备份文件不是合法的 JSON 格式") from exc
    if not isinstance(parsed, dict):
        raise ValueError("备份文件格式无效")
    return parsed


def export_encrypted(passphrase: str) -> tuple[dict[str, Any], dict[str, Any]]:
    payload = _collect_payload()
    envelope = security.encrypt_backup_blob(payload, passphrase)
    return envelope, _summarize(payload, envelope)


def preview_encrypted(content: str | dict[str, Any], passphrase: str) -> dict[str, Any]:
    envelope = _parse_envelope(content)
    payload = security.decrypt_backup_blob(envelope, passphrase)
    return _summarize(payload, envelope)


def restore_encrypted(content: str | dict[str, Any], passphrase: str) -> dict[str, Any]:
    envelope = _parse_envelope(content)
    payload = security.decrypt_backup_blob(envelope, passphrase)

    servers = payload.get("servers") or []
    keepalives = payload.get("keepalives") or []
    shift_groups = payload.get("shift_groups") or []
    shift_members = payload.get("shift_members") or []
    balance_groups = payload.get("balance_groups") or []
    balance_members = payload.get("balance_members") or []
    dns_records = payload.get("dns_records") or []
    traffic_samples = payload.get("traffic_samples") or []
    in_settings = payload.get("settings") or {}
    if not isinstance(in_settings, dict):
        raise ValueError("备份中的设置项格式异常")

    now = int(time.time())
    conn = db.connect()
    conn.execute("BEGIN IMMEDIATE")
    try:
        # 清理业务配置表与运行态瞬时表
        for table in (
            "shift_members",
            "shift_groups",
            "shift_runs",
            "balance_members",
            "balance_groups",
            "balance_state",
            "keepalives",
            "dns_records",
            "servers",
            "flags",
            "eip_replacements",
            "traffic_samples",
        ):
            conn.execute(f"DELETE FROM {table}")

        # 恢复 settings（跳过管理员凭据与 2FA，保护当前登录会话）
        for key, raw_val in in_settings.items():
            k = str(key or "").strip()
            if not k or k in _SKIP_SETTINGS:
                continue
            v = "" if raw_val is None else str(raw_val)
            stored = security.encrypt(v) if k in repo.SENSITIVE_SETTINGS else v
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (k, stored),
            )

        # 恢复 servers（保留原 ID，保证外键关系完整；用目标主密钥重新加密 AK Secret）
        for item in servers:
            sk_plain = str(item.get("access_key_secret") or "")
            sk_enc = security.encrypt(sk_plain) if sk_plain else ""
            conn.execute(
                "INSERT INTO servers("
                "  id, label, access_key_id, access_key_secret, region_id, site, "
                "  instance_id, quota_gb, threshold_gb, remark, sort_order, stop_mode, "
                "  net_mode, probe_token_hash, probe_token, probe_last_at, "
                "  traffic_used, traffic_api_gb, traffic_probe_gb, traffic_checked_at, "
                "  monthly_cost, balance_amount, billing_currency, billing_cycle, billing_updated_at, "
                "  created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(item["id"]),
                    str(item.get("label") or ""),
                    str(item.get("access_key_id") or ""),
                    sk_enc,
                    str(item.get("region_id") or ""),
                    repo.normalize_site(item.get("site")),
                    str(item.get("instance_id") or ""),
                    float(item.get("quota_gb") or 200),
                    float(item.get("threshold_gb") or 188),
                    str(item.get("remark") or ""),
                    int(item.get("sort_order") or 0),
                    str(item.get("stop_mode") or "StopCharging"),
                    str(item.get("net_mode") or "eip"),
                    str(item.get("probe_token_hash") or ""),
                    str(item.get("probe_token") or ""),
                    int(item.get("probe_last_at") or 0),
                    item.get("traffic_used"),
                    item.get("traffic_api_gb"),
                    item.get("traffic_probe_gb"),
                    int(item.get("traffic_checked_at") or 0),
                    item.get("monthly_cost"),
                    item.get("balance_amount"),
                    str(item.get("billing_currency") or ""),
                    str(item.get("billing_cycle") or ""),
                    int(item.get("billing_updated_at") or 0),
                    now,
                ),
            )

        for item in keepalives:
            conn.execute(
                "INSERT INTO keepalives("
                "  id, server_id, enabled, start_time, end_time, start_day, end_day, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(item["id"]),
                    int(item["server_id"]),
                    int(item.get("enabled") or 0),
                    str(item.get("start_time") or ""),
                    str(item.get("end_time") or ""),
                    int(item.get("start_day") or 0),
                    int(item.get("end_day") or 0),
                    int(item.get("created_at") or now),
                ),
            )

        for item in shift_groups:
            conn.execute(
                "INSERT INTO shift_groups("
                "  id, name, enabled, failover_enabled, ddns_record, anchor_at, "
                "  created_at, cycle, switch_time, window_start, window_end"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(item["id"]),
                    str(item.get("name") or ""),
                    int(item.get("enabled") or 0),
                    int(item.get("failover_enabled") or 0),
                    str(item.get("ddns_record") or ""),
                    int(item.get("anchor_at") or 0),
                    int(item.get("created_at") or now),
                    str(item.get("cycle") or "day"),
                    str(item.get("switch_time") or "00:00"),
                    str(item.get("window_start") or "00:00"),
                    str(item.get("window_end") or "00:00"),
                ),
            )

        for item in shift_members:
            conn.execute(
                "INSERT INTO shift_members("
                "  group_id, server_id, position, hours, enabled, slot_name, start_time, end_time, days"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(item["group_id"]),
                    int(item["server_id"]),
                    int(item.get("position") or 0),
                    float(item.get("hours") or 12),
                    int(item.get("enabled") or 0),
                    str(item.get("slot_name") or ""),
                    str(item.get("start_time") or ""),
                    str(item.get("end_time") or ""),
                    int(item.get("days") or 0),
                ),
            )

        for item in balance_groups:
            conn.execute(
                "INSERT INTO balance_groups("
                "  id, name, enabled, failover_enabled, interval_minutes, diff_gb, min_duty_minutes, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(item["id"]),
                    str(item.get("name") or ""),
                    int(item.get("enabled") or 0),
                    int(item.get("failover_enabled") or 0),
                    int(item.get("interval_minutes") or 60),
                    float(item.get("diff_gb") or 10),
                    int(item.get("min_duty_minutes") or 30),
                    int(item.get("created_at") or now),
                ),
            )

        for item in balance_members:
            conn.execute(
                "INSERT INTO balance_members("
                "  group_id, server_id, position, off_action, enabled"
                ") VALUES (?, ?, ?, ?, ?)",
                (
                    int(item["group_id"]),
                    int(item["server_id"]),
                    int(item.get("position") or 0),
                    str(item.get("off_action") or "keep"),
                    int(item.get("enabled") or 0),
                ),
            )

        for item in dns_records:
            rec = str(item.get("record") or "").strip().lower()
            if not rec:
                continue
            conn.execute(
                "INSERT INTO dns_records("
                "  record, target_kind, target_id, last_ip, last_status, last_at, updated_at, sort_order"
                ") VALUES (?, ?, ?, '', '', 0, ?, ?)",
                (
                    rec,
                    str(item.get("target_kind") or ""),
                    int(item.get("target_id") or 0),
                    now,
                    int(item.get("sort_order") or 0),
                ),
            )

        for item in traffic_samples:
            conn.execute(
                "INSERT INTO traffic_samples(server_id, ts, used, status, source) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    int(item["server_id"]),
                    int(item.get("ts") or 0),
                    float(item.get("used") or 0),
                    str(item.get("status") or ""),
                    str(item.get("source") or "api"),
                ),
            )

        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    return _summarize(payload, envelope)
