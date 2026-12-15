#!/usr/bin/env python3
"""一月一轮「组级运行窗口」的停机/恢复行为测试（dry-run，不碰真实阿里云）。

窗口化后，当班日子里每天只在窗口内开机、窗口外全组停机。锁死两条：
  1. 窗口外停机是排班表预期内的 → 次日窗口开启「按时恢复」，**不记恢复事件**、
     不发通知（把每天的开关机藏进后台，只留一次「换班完成」）；
  2. 但同一天内真被抢占 / 手动停掉（没走计划停机）→ 仍然记一条「当班自动拉起中」
     恢复事件，不能被上面的静默逻辑误吞。

跑法：python scripts/test_month_window_resume.py
"""

from __future__ import annotations

import datetime as dt
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="cdt-month-win-resume-")
os.environ["CDT_DATA_DIR"] = _TMP
os.environ["CDT_DRY_RUN"] = "1"
os.environ["CDT_MOCK_OP_DELAY"] = "0"

from app import aliyun, db, notify, repo, shift  # noqa: E402

TZ = dt.timezone(dt.timedelta(hours=8))


def _ts(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
    return dt.datetime(year, month, day, hour, minute, tzinfo=TZ).timestamp()


def _make_server(label: str, status: str) -> int:
    sid = repo.upsert_server(
        {
            "label": label,
            "access_key_id": "LTAI5tFakeKeyForTest",
            "access_key_secret": "fake-secret-for-test",
            "region_id": "cn-hongkong",
            "site": "international",
            "instance_id": f"i-{label}",
            "quota_gb": 200,
            "threshold_gb": 188,
        }
    )
    repo.update_server_runtime(
        sid, status=status, stopped_mode="StopCharging" if status == "Stopped" else "",
        public_ip="47.0.0.1" if status == "Running" else "",
    )
    return sid


class MonthWindowResume(unittest.TestCase):
    def setUp(self) -> None:
        db.init_db()
        for table in ("events", "flags", "shift_runs", "shift_members", "shift_groups",
                      "dns_records", "keepalives", "servers"):
            db.execute(f"DELETE FROM {table}")
        repo.set_settings({"ddns_enabled": "0", "notify_on_shift": "1", "notify_on_error": "0"})
        self.sent: list = []
        self._orig_send = notify.send_all
        notify.send_all = lambda config, message: self.sent.append(message) or {}
        self._orig_refresh = shift._refresh  # noqa: SLF001
        self._orig_start = aliyun.start_instance
        self._orig_stop = aliyun.stop_instance
        self.status: dict[int, str] = {}
        self.started: list[int] = []
        self.stopped: list[int] = []

    def tearDown(self) -> None:
        notify.send_all = self._orig_send
        shift._refresh = self._orig_refresh  # noqa: SLF001
        aliyun.start_instance = self._orig_start
        aliyun.stop_instance = self._orig_stop

    def _wire(self) -> None:
        def _fake_refresh(server: dict, with_traffic: bool = True) -> None:  # noqa: ANN001, ARG001
            state = self.status[int(server["id"])]
            server["instance_status"] = state
            server["stopped_mode"] = "StopCharging" if state == "Stopped" else ""
            server["public_ip"] = "47.0.0.1" if state == "Running" else ""
            server["traffic_used"] = 0.0
            repo.update_server_runtime(
                int(server["id"]), status=state, stopped_mode=server["stopped_mode"],
                public_ip=server["public_ip"], traffic=0.0,
            )

        def _fake_start(server: dict) -> None:  # noqa: ANN001
            self.started.append(int(server["id"]))
            self.status[int(server["id"])] = "Running"

        def _fake_stop(server: dict, mode: str = "StopCharging", fallback: bool = False) -> None:  # noqa: ANN001, ARG001
            self.stopped.append(int(server["id"]))
            self.status[int(server["id"])] = "Stopped"

        shift._refresh = _fake_refresh  # noqa: SLF001
        aliyun.start_instance = _fake_start
        aliyun.stop_instance = _fake_stop

    def _setup_settled(self) -> None:
        """组：窗口 08:00–20:00，A 1–15、B 16–31；B 已当班且结算过。"""
        self.a = _make_server("组员1", "Running")
        self.b = _make_server("组员2", "Running")
        self.status = {self.a: "Running", self.b: "Running"}
        self._wire()
        self._gid = repo.upsert_group(
            {
                "name": "月组",
                "enabled": True,
                "cycle": "month",
                "window_start": "08:00",
                "window_end": "20:00",
                "members": [
                    {"server_id": self.a, "start_day": 1, "end_day": 15},
                    {"server_id": self.b, "start_day": 16, "end_day": 31},
                ],
            }
        )
        # 16 号在窗口内：B（16–31 段）当班，slot = 16 号 08:00，已结算
        slot = str(shift.duty_at(repo.get_group(self._gid) or {}, _ts(2026, 12, 16, 10))[1])
        repo.upsert_run(self._gid, slot, phase=shift.PHASE_SETTLED, duty_server_id=self.b)

    def _reconcile(self, ts: float) -> None:
        shift.engine.reconcile_group(
            repo.get_group(self._gid) or {}, repo.get_settings(),
            dt.datetime.fromtimestamp(ts, TZ), ts, True,
        )

    def _kinds(self) -> list[str]:
        return [str(e["kind"]) for e in repo.list_events(limit=200)]

    def test_window_resume_is_silent(self):
        """计划停机后的按时恢复不记恢复事件、不发通知。"""
        self._setup_settled()
        # 16 号 20:30 窗口外 → 全组计划停机（静默），并打「计划停机」标记
        shift.engine._run_gap(  # noqa: SLF001
            repo.get_group(self._gid) or {}, repo.get_settings(), _ts(2026, 12, 16, 20, 30)
        )
        self.assertIn(self.b, self.stopped, "窗口外应停掉当班")
        self.assertIn(self.a, self.stopped, "窗口外应停掉待机")
        self.started.clear()

        # 17 号 08:00 窗口开启 → 按时恢复，不记恢复事件
        self._reconcile(_ts(2026, 12, 17, 8, 0))
        self.assertIn(self.b, self.started, "窗口开启应按时拉起当班")
        self.assertNotIn("recovery", self._kinds(), "计划停机后的恢复不该记恢复事件")
        self.assertEqual(self.sent, [], "计划停机后的恢复不该发通知")

    def test_true_preemption_still_logs_recovery(self):
        """没走计划停机的「当班掉了」仍要记恢复事件，不能被静默逻辑吞掉。"""
        self._setup_settled()
        # 同一段窗口内，当班被抢占（没经过 _run_gap 计划停机）：状态直接掉成 Stopped
        self.status[self.b] = "Stopped"
        self.started.clear()
        self._reconcile(_ts(2026, 12, 16, 11, 0))
        self.assertIn(self.b, self.started, "被抢占后应重新拉起当班")
        self.assertIn("recovery", self._kinds(), "真抢占必须记恢复事件")


if __name__ == "__main__":
    unittest.main(verbosity=2)
