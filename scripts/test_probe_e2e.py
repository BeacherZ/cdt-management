"""探针功能端到端自检（跑在 8081 的测试实例上）。"""

import datetime as dt
import http.cookiejar
import json
import sqlite3
import sys
import urllib.request

BASE = "http://127.0.0.1:8081"
DB = "test-data-probe/cdt-management.db"
USER = "admin"
PASS = "test-password-12345"

jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
CSRF = {"v": ""}

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(("  PASS " if cond else "  FAIL ") + name + (f"  {detail}" if detail else ""))


def call(path, method="GET", body=None, headers=None, raw=False):
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    if method not in ("GET", "HEAD") and CSRF["v"]:
        hdrs["X-CDT-CSRF"] = CSRF["v"]
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=hdrs)
    try:
        with opener.open(req, timeout=15) as resp:
            payload = resp.read()
            return resp.status, (payload if raw else json.loads(payload or b"{}"))
    except urllib.error.HTTPError as exc:
        payload = exc.read()
        try:
            return exc.code, json.loads(payload or b"{}")
        except json.JSONDecodeError:
            return exc.code, {"raw": payload[:200].decode("utf-8", "replace")}


def login():
    for cookie in jar:
        if cookie.name == "cdt_mgmt_csrf":
            CSRF["v"] = cookie.value
    status, data = call("/api/v1/auth/login", "POST", {"username": USER, "password": PASS})
    for cookie in jar:
        if cookie.name == "cdt_mgmt_csrf":
            CSRF["v"] = cookie.value
    check("登录", status == 200, str(data)[:80])
    return status == 200


def main():
    if not login():
        return 1

    status, data = call("/api/v1/servers")
    servers = data.get("items") or []
    check("实例列表", status == 200 and servers, f"{len(servers)} 台")
    if not servers:
        return 1
    target = servers[0]
    sid = target["id"]
    quota = float(target["quota_gb"] or 0)
    check(
        "新字段齐全",
        "traffic_api_gb" in target and "traffic_probe_gb" in target and "probe" in target,
        json.dumps(target.get("probe"), ensure_ascii=False),
    )
    check("默认未启用", target["probe"]["state"] == "disabled" and target["traffic_probe_gb"] is None)

    # 未启用时：判定值必须还是原来的 API 值（这里 API 读不到，就是 None）
    before_used = target["traffic_used"]

    status, data = call(f"/api/v1/servers/{sid}/probe-token", "POST", {})
    token = data.get("token", "")
    command = data.get("command", "")
    check("生成令牌", status == 200 and token.startswith("cdt_probe_"), token[:16] + "…")
    check("命令含面板地址", "/api/v1/probe/install.sh" in command, command[:70] + "…")

    status, cfg = call("/api/v1/probe/config", headers={"Authorization": "Bearer " + token})
    check(
        "探针配置",
        status == 200 and cfg.get("quota_gb") and cfg.get("net_mode") and cfg.get("month"),
        json.dumps({k: cfg.get(k) for k in ("pool", "quota_gb", "net_mode", "month")}, ensure_ascii=False),
    )
    month = cfg.get("month", "")

    status, data = call("/api/v1/probe/report", "POST", {"rx": 0, "tx": 0}, headers={"Authorization": "Bearer bad"})
    check("坏令牌 401", status == 401, str(status))

    # 正常上报：10 GiB 出方向
    ten_gib = 10 * 1024 ** 3
    status, data = call(
        "/api/v1/probe/report", "POST",
        {"iface": "eth0", "rx": ten_gib, "tx": ten_gib, "offset_gb": 0, "peak_gb": 0,
         "month": month, "vnstat_ok": True},
        headers={"Authorization": "Bearer " + token},
    )
    check("上报成功", status == 200 and data.get("ok") is True, json.dumps(data, ensure_ascii=False))
    check("折算 10 GB", abs(float(data.get("probe_gb") or 0) - 10.0) < 0.01, str(data.get("probe_gb")))

    # 修正值
    status, data = call(
        "/api/v1/probe/report", "POST",
        {"iface": "eth0", "rx": ten_gib, "tx": ten_gib, "offset_gb": 5, "peak_gb": 0,
         "month": month, "vnstat_ok": True},
        headers={"Authorization": "Bearer " + token},
    )
    check("修正值生效", abs(float(data.get("probe_gb") or 0) - 15.0) < 0.01, str(data.get("probe_gb")))
    check("base_gb 不含修正", abs(float(data.get("base_gb") or 0) - 10.0) < 0.01, str(data.get("base_gb")))

    # 账本兜底：vnstat 归零，但 peak 记着 10 → 仍报 10
    status, data = call(
        "/api/v1/probe/report", "POST",
        {"iface": "eth0", "rx": 0, "tx": 0, "offset_gb": 0, "peak_gb": 10,
         "month": month, "vnstat_ok": True},
        headers={"Authorization": "Bearer " + token},
    )
    check("账本兜底不归零", abs(float(data.get("probe_gb") or 0) - 10.0) < 0.01, str(data.get("probe_gb")))

    # 账期不符
    status, data = call(
        "/api/v1/probe/report", "POST",
        {"iface": "eth0", "rx": ten_gib, "tx": ten_gib, "month": "2020-01", "vnstat_ok": True},
        headers={"Authorization": "Bearer " + token},
    )
    check("账期不符被拒", status == 200 and data.get("ok") is False, str(data.get("reason")))

    # vnstat 未就绪
    status, data = call(
        "/api/v1/probe/report", "POST",
        {"iface": "eth0", "rx": ten_gib, "tx": ten_gib, "month": month, "vnstat_ok": False},
        headers={"Authorization": "Bearer " + token},
    )
    check("vnstat 未就绪被拒", data.get("ok") is False, str(data.get("reason")))

    # 护栏：超过配额 1.5 倍
    huge = int((quota * 2 + 10) * 1024 ** 3)
    status, data = call(
        "/api/v1/probe/report", "POST",
        {"iface": "eth0", "rx": huge, "tx": huge, "month": month, "vnstat_ok": True},
        headers={"Authorization": "Bearer " + token},
    )
    check("护栏拦截超大值", data.get("ok") is False, str(data.get("reason")))

    # 单位错（KiB 当字节又乘 1024 的那种）
    status, data = call(
        "/api/v1/probe/report", "POST",
        {"iface": "eth0", "rx": 10 ** 16, "tx": 10 ** 16, "month": month, "vnstat_ok": True},
        headers={"Authorization": "Bearer " + token},
    )
    check("拒绝荒谬字节数", status == 400, str(status))

    # 共享带宽：rx 大于 tx 时取 rx
    status, _ = call(f"/api/v1/servers/{sid}/net-mode", "POST", {"net_mode": "shared_bw"})
    check("切换共享带宽", status == 200)
    status, data = call(
        "/api/v1/probe/report", "POST",
        {"iface": "eth0", "rx": 20 * 1024 ** 3, "tx": 5 * 1024 ** 3,
         "offset_gb": 0, "peak_gb": 0, "month": month, "vnstat_ok": True},
        headers={"Authorization": "Bearer " + token},
    )
    check("共享带宽取 max", abs(float(data.get("probe_gb") or 0) - 20.0) < 0.01, str(data.get("probe_gb")))

    status, _ = call(f"/api/v1/servers/{sid}/net-mode", "POST", {"net_mode": "eip"})
    status, data = call(
        "/api/v1/probe/report", "POST",
        {"iface": "eth0", "rx": 20 * 1024 ** 3, "tx": 5 * 1024 ** 3,
         "offset_gb": 0, "peak_gb": 0, "month": month, "vnstat_ok": True},
        headers={"Authorization": "Bearer " + token},
    )
    check("弹性 IP 取出方向", abs(float(data.get("probe_gb") or 0) - 5.0) < 0.01, str(data.get("probe_gb")))

    # 卡片字段回读
    status, data = call("/api/v1/servers")
    row = next(s for s in data["items"] if s["id"] == sid)
    check("卡片读到两个读数",
          row["traffic_probe_gb"] is not None and row["probe"]["state"] == "active",
          f"probe={row['traffic_probe_gb']} state={row['probe']['state']} used={row['traffic_used']}")

    # 过期：把 last_at 往前拨 20 分钟
    conn = sqlite3.connect(DB)
    conn.execute("UPDATE servers SET probe_last_at = probe_last_at - 1200 WHERE id=?", (sid,))
    conn.commit()
    conn.close()
    status, data = call("/api/v1/servers")
    row = next(s for s in data["items"] if s["id"] == sid)
    check("过期标记", row["probe"]["state"] == "stale", row["probe"]["state"])

    # 跨月：上月最后一次上报的读数不能参与本月判定。
    # 月初到脚本下一次上报之间，probe_last_at 只是「几十秒前」、看着很新鲜，
    # 但那条读数是上个月的；取大会把一台刚过 0 点的机器直接判成超限。
    from zoneinfo import ZoneInfo

    sh = ZoneInfo("Asia/Shanghai")
    month_start = dt.datetime.now(sh).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_month = int((month_start - dt.timedelta(seconds=30)).timestamp())
    conn = sqlite3.connect(DB)
    conn.execute(
        "UPDATE servers SET probe_last_at=?, traffic_probe_gb=190 WHERE id=?",
        (last_month, sid),
    )
    conn.commit()
    conn.close()
    status, data = call("/api/v1/servers")
    row = next(s for s in data["items"] if s["id"] == sid)
    check(
        "跨月读数不参与判定",
        row["probe"]["state"] == "stale",
        f"state={row['probe']['state']} probe={row['traffic_probe_gb']}",
    )

    # 停用：先放一条 api 来源的样本当哨兵，验证清理只针对 probe
    conn = sqlite3.connect(DB)
    conn.execute(
        "INSERT INTO traffic_samples(server_id, ts, used, status, source) VALUES(?,?,?,?,?)",
        (sid, 1, 0.5, "ok", "api"),
    )
    conn.commit()
    conn.close()
    status, _ = call(f"/api/v1/servers/{sid}/probe-token", "DELETE")
    status, data = call("/api/v1/servers")
    row = next(s for s in data["items"] if s["id"] == sid)
    check("停用后回到纯 API",
          row["probe"]["state"] == "disabled" and row["traffic_probe_gb"] is None,
          f"state={row['probe']['state']} probe={row['traffic_probe_gb']}")
    check("未启用时判定值不变", row["traffic_used"] == before_used, f"{before_used} → {row['traffic_used']}")
    # 停用 = 卸载：面板侧那条「探针账本」也要清，否则曲线尾巴永远挂在最后一根
    # 探针读数上。api 样本要留着，历史曲线不能因为停用探针就断掉。
    conn = sqlite3.connect(DB)
    left_probe = conn.execute(
        "SELECT COUNT(*) FROM traffic_samples WHERE server_id=? AND source='probe'", (sid,)
    ).fetchone()[0]
    left_api = conn.execute(
        "SELECT COUNT(*) FROM traffic_samples WHERE server_id=? AND source='api'", (sid,)
    ).fetchone()[0]
    conn.close()
    check("停用清掉面板探针账本", left_probe == 0, f"probe 剩余 {left_probe} 条")
    check("停用保留 API 样本", left_api >= 1, f"api 剩余 {left_api} 条")

    # 安装脚本
    status, _ = call(f"/api/v1/servers/{sid}/probe-token", "POST", {})
    status, data = call("/api/v1/servers")
    row = next(s for s in data["items"] if s["id"] == sid)
    status, body = call("/api/v1/servers", "GET")
    status, script = call("/api/v1/servers", "GET")
    # 重新拿一个令牌走 install.sh
    _, tok = call(f"/api/v1/servers/{sid}/probe-token", "POST", {})
    token2 = tok.get("token", "")
    status, script = call(
        "/api/v1/probe/install.sh", headers={"Authorization": "Bearer " + token2}, raw=True
    )
    text = script.decode("utf-8", "replace") if isinstance(script, bytes) else str(script)
    check("脚本下发", status == 200 and "CDT_TOKEN=" in text and "__CDT_" not in text,
          f"{len(text)} 字节")
    check("脚本支持 Alpine", "openrc" in text and "apk" in text, "")
    check("脚本按 crond 实现选位置", "/etc/crontabs" in text and "/etc/cron.d/cdt-probe" in text, "")
    check("脚本记录 vnstat 归属", "own_vnstat" in text, "")
    check("脚本按总量折算补差", "OFFSET_IS_TOTAL" in text and "offset_kind" in text, "")
    check("脚本用 sh 不用 bash", text.splitlines()[0].strip() == "#!/bin/sh")

    # 收尾：把令牌删掉，这套自检才能反复跑 —— 否则下次开头的「默认未启用」必挂
    call(f"/api/v1/servers/{sid}/probe-token", "DELETE")

    failed = [n for n, ok, _ in results if not ok]
    print()
    print(f"共 {len(results)} 项，通过 {len(results) - len(failed)}，失败 {len(failed)}")
    if failed:
        print("失败：" + "、".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
