#!/usr/bin/env python3
"""换班组「空档期」的判定与处理测试（dry-run 内存桩，不碰真实阿里云）。

锁死几条规则：
  1. 时刻表允许不排满 24 小时，没排到的时段就是空档，duty_at 返回 None；
  2. 一月一轮按每台填的天数排，排不满整月的部分是空档日，不再让最后一位补满；
  3. 空档期全组停机（按实例自己的停机模式），正常进入空档完全静默（不记事件、
     不发通知）；只有停机失败记一条 error 事件，同一段空档只记一次；
  4. 空档结束后，下一班在空档终点准时开始；
  5. 「平摊」出来的组永远不会空档（铺满 24 小时 / 整月）。

跑法：python scripts/test_shift_gap.py
"""

from __future__ import annotations

import datetime as dt
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 必须在 import app.* 之前设好
_TMP = tempfile.mkdtemp(prefix="cdt-shift-gap-")
os.environ["CDT_DATA_DIR"] = _TMP
os.environ["CDT_DRY_RUN"] = "1"
os.environ["CDT_MOCK_OP_DELAY"] = "0"

from app import aliyun, api, db, repo, shift  # noqa: E402

TZ = dt.timezone(dt.timedelta(hours=8))


def _ts(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> float:
    return dt.datetime(year, month, day, hour, minute, tzinfo=TZ).timestamp()


def _make_server(label: str) -> int:
    return repo.upsert_server(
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


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        db.init_db()
        repo.set_settings({"timezone": "Asia/Shanghai"})
        db.execute("DELETE FROM shift_members")
        db.execute("DELETE FROM shift_groups")
        db.execute("DELETE FROM shift_runs")
        db.execute("DELETE FROM events")
        db.execute("DELETE FROM flags")
        self.a = _make_server("小机-A")
        self.b = _make_server("小机-B")

    def _clear_groups(self) -> None:
        """同一台服务器不能同时编进两个启用的组，换场景前先把上一个组拆掉。"""
        db.execute("DELETE FROM shift_members")
        db.execute("DELETE FROM shift_groups")
        db.execute("DELETE FROM shift_runs")
        db.execute("DELETE FROM flags")

    def _day_group(self, slots: list[tuple[int, str, str]]) -> dict:
        members = [
            {"server_id": sid, "hours": 8, "start_time": start, "end_time": end}
            for sid, start, end in slots
        ]
        group_id = repo.upsert_group({"name": "换班组", "enabled": True, "members": members})
        return repo.get_group(group_id) or {}

    def _month_group(self, days: list[int]) -> dict:
        members = [
            {"server_id": sid, "days": day} for sid, day in zip((self.a, self.b), days, strict=False)
        ]
        group_id = repo.upsert_group(
            {"name": "月租组", "enabled": True, "cycle": "month", "members": members}
        )
        return repo.get_group(group_id) or {}


class DayGap(_Base):
    """一天一轮：时刻表留空档。"""

    def test_gap_returns_none(self):
        # 两台各 8 小时，16:00–24:00 空档
        group = self._day_group([(self.a, "00:00", "08:00"), (self.b, "08:00", "16:00")])
        self.assertIsNone(shift.duty_at(group, _ts(2026, 10, 5, 20)))
        self.assertIsNotNone(shift.duty_at(group, _ts(2026, 10, 5, 10)))

    def test_duty_inside_slots(self):
        group = self._day_group([(self.a, "00:00", "08:00"), (self.b, "08:00", "16:00")])
        picked = shift.duty_at(group, _ts(2026, 10, 5, 7, 59))
        self.assertEqual(str(picked[0]["label"]), "小机-A")
        picked = shift.duty_at(group, _ts(2026, 10, 5, 8, 0))
        self.assertEqual(str(picked[0]["label"]), "小机-B")

    def test_next_switch_from_gap_is_next_start(self):
        """空档中：下一班 = 今天还没到的最近一个起始时刻。"""
        group = self._day_group([(self.a, "00:00", "08:00"), (self.b, "08:00", "16:00")])
        # 20:00 空档中，今天没有更晚的起始时刻了 → 明天 00:00
        self.assertEqual(shift.next_switch_at(group, _ts(2026, 10, 5, 20)), int(_ts(2026, 10, 6)))

    def test_gap_slot_key_stable_within_gap(self):
        group = self._day_group([(self.a, "00:00", "08:00"), (self.b, "08:00", "16:00")])
        key_a = shift._gap_slot_key(group, _ts(2026, 10, 5, 16, 5))  # noqa: SLF001
        key_b = shift._gap_slot_key(group, _ts(2026, 10, 5, 23, 55))  # noqa: SLF001
        self.assertEqual(key_a, key_b, "同一段空档内去重键必须相同")
        self.assertEqual(int(key_a), int(_ts(2026, 10, 5, 16)))

    def test_full_coverage_never_gap(self):
        group = self._day_group([(self.a, "00:00", "12:00"), (self.b, "12:00", "00:00")])
        for hour in range(0, 24):
            self.assertIsNotNone(shift.duty_at(group, _ts(2026, 10, 5, hour)), hour)

    def test_is_gap_group(self):
        gap_group = self._day_group([(self.a, "00:00", "08:00"), (self.b, "08:00", "16:00")])
        self.assertTrue(shift.is_gap_group(gap_group))
        # 小时累加模式是首尾相接循环，没有空档概念（直接构造，不再建第二个启用的组）
        hours_group = {
            "cycle": "day",
            "members": [
                {"server_id": self.a, "enabled": 1, "hours": 8, "start_time": "", "end_time": ""},
                {"server_id": self.b, "enabled": 1, "hours": 8, "start_time": "", "end_time": ""},
            ],
        }
        self.assertFalse(shift.is_gap_group(hours_group))
        # 只剩一台启用：属于配置不足，不是空档
        single = {
            "cycle": "day",
            "members": [
                {"server_id": self.a, "enabled": 1, "hours": 8, "start_time": "00:00", "end_time": "08:00"},
                {"server_id": self.b, "enabled": 0, "hours": 8, "start_time": "08:00", "end_time": "16:00"},
            ],
        }
        self.assertFalse(shift.is_gap_group(single))


class MonthGap(_Base):
    """一月一轮：天数排不满整月。"""

    def test_last_member_not_padded(self):
        """10 + 5 天：11–15 号 B 当班，16 号之后是空档。"""
        group = self._month_group([10, 5])
        layout = shift._month_layout(group, 2026, 10)  # noqa: SLF001
        self.assertEqual([(m["label"], s, e) for m, s, e in layout], [("小机-A", 1, 10), ("小机-B", 11, 15)])
        self.assertIsNone(shift.duty_at(group, _ts(2026, 10, 20, 12)))
        self.assertIsNotNone(shift.duty_at(group, _ts(2026, 10, 12, 12)))

    def test_february_truncates_long_span(self):
        """2 月 28 天：10+21 天（合计 31）在 2 月被截到 28，不留空档。"""
        group = self._month_group([10, 21])
        layout = shift._month_layout(group, 2026, 2)  # noqa: SLF001
        self.assertEqual([(m["label"], s, e) for m, s, e in layout], [("小机-A", 1, 10), ("小机-B", 11, 28)])
        self.assertIsNotNone(shift.duty_at(group, _ts(2026, 2, 28, 12)))

    def test_next_switch_from_gap_day(self):
        """空档日：下一班 = 本月后面最近那一段的起点。"""
        group = self._month_group([10, 5])
        # 20 号在空档里，本月后面没有段了 → 下月 1 号 0 点
        self.assertEqual(shift.next_switch_at(group, _ts(2026, 10, 20, 12)), int(_ts(2026, 11, 1)))

    def test_gap_slot_key_for_gap_days(self):
        group = self._month_group([10, 5])
        key_a = shift._gap_slot_key(group, _ts(2026, 10, 16, 1))  # noqa: SLF001
        key_b = shift._gap_slot_key(group, _ts(2026, 10, 28, 23))  # noqa: SLF001
        self.assertEqual(key_a, key_b)
        # 去重键 = 空档结束时刻（下一个有当班的窗口起点）。16–31 号整段空档，
        # 后面最近的一段是下月 1 号 0 点。
        self.assertEqual(int(key_a), int(_ts(2026, 11, 1)))

    def test_month_state_label_is_gap(self):
        group = self._month_group([10, 5])
        state = api.group_state(
            group,
            {},
            shift.actual_duty(group, _ts(2026, 10, 20, 12)),
            shift.active_members(group),
            {},
        )
        self.assertEqual(state, "gap")
        self.assertEqual(api.GROUP_STATES["gap"], "空档中")


class GapRun(_Base):
    """空档期对账：全组停机，正常情况静默，只有停机失败留痕。"""

    def test_run_gap_is_silent(self):
        """正常进入空档不记事件：报告留给空档结束后的第一班。"""
        group = self._day_group([(self.a, "00:00", "08:00"), (self.b, "08:00", "16:00")])
        now_ts = _ts(2026, 10, 5, 20)
        config = repo.get_settings()
        group["_timezone"] = "Asia/Shanghai"

        first = shift.engine._run_gap(group, config, now_ts)  # noqa: SLF001
        self.assertTrue(first.get("gap"))
        # 同一段空档再跑一轮，也不该冒出事件
        shift.engine._run_gap(group, config, now_ts + 60)  # noqa: SLF001
        events = db.query("SELECT * FROM events WHERE group_id=?", (group["id"],))
        self.assertEqual(len(events), 0, "正常空档期应当完全静默")

    def test_gap_stop_failure_logs_once(self):
        """停机失败是唯一留痕的情况：格式跟换班事件同构，同一段空档只记一次。"""
        group = self._day_group([(self.a, "00:00", "08:00"), (self.b, "08:00", "16:00")])
        now_ts = _ts(2026, 10, 5, 20)
        config = repo.get_settings()
        group["_timezone"] = "Asia/Shanghai"

        # 桩里的实例默认是 Stopped，先摆成 Running，才会走到「下发停机」这一步
        aliyun._mock_set({"instance_id": "i-小机-A"}, status="Running")  # noqa: SLF001
        aliyun._mock_set({"instance_id": "i-小机-B"}, status="Running")  # noqa: SLF001

        with mock.patch.object(shift, "stop_server_by_pref", side_effect=RuntimeError("mock boom")):
            shift.engine._run_gap(group, config, now_ts)  # noqa: SLF001
            # 同一段空档第二轮再失败，不重复记
            shift.engine._run_gap(group, config, now_ts + 60)  # noqa: SLF001

        events = db.query("SELECT * FROM events WHERE group_id=? AND kind='shift_gap'", (group["id"],))
        self.assertEqual(len(events), 1, "一个空档段只记一条失败事件")
        event = dict(events[0])
        self.assertEqual(event["level"], "error")
        self.assertIn("空档期停机失败", event["title"])
        self.assertIn("换班组：换班组", event["title"])
        # 概览与换班事件同一套写法：状态 + 台数 + 结论
        self.assertIn("空档中", event["detail"])
        self.assertIn("待机 2 台", event["detail"])
        self.assertIn("停机失败 2 台", event["detail"])
        # 失败项要能点名到实例，事后知道是哪台没停掉
        self.assertIn("小机-A", event["progress"])

    def test_gap_closes_leftover_switch_event(self):
        """进空档时上一班次还没收尾的「换班进行中」要收掉，不能永远转圈。"""
        group = self._day_group([(self.a, "00:00", "08:00"), (self.b, "08:00", "16:00")])
        now_ts = _ts(2026, 10, 5, 20)
        config = repo.get_settings()
        group["_timezone"] = "Asia/Shanghai"

        # 造一条上一班次遗留的 running 事件 + 对应的 switching 班次
        event_id = repo.add_event(
            "shift_done", "换班进行中（换班组：换班组）", "等待当班到位", status="running",
            group_id=group["id"],
        )
        repo.upsert_run(group["id"], "1780000000", phase="switching", event_id=event_id)

        shift.engine._run_gap(group, config, now_ts)  # noqa: SLF001
        self.assertEqual(
            [dict(row)["title"] for row in repo.running_events(group["id"], shift._GROUP_EVENT_KINDS)], []
        )
        event = dict(repo.get_event(event_id) or {})
        self.assertEqual(event["status"], "error")
        self.assertIn("已进入空档", event["detail"])

        # 已经在空档里再进来一次：没有 running 事件，等于空操作（幂等）
        shift.engine._run_gap(group, config, now_ts + 60)  # noqa: SLF001
        self.assertEqual(len(db.query("SELECT * FROM events WHERE group_id=?", (group["id"],))), 1)

    def test_gap_summary_hours(self):
        """时刻表模式：前端时间轴按这个小时数画那截灰色段。"""
        group = self._day_group([(self.a, "00:00", "08:00"), (self.b, "08:00", "16:00")])
        self.assertEqual(shift.gap_summary(group, _ts(2026, 10, 5, 20)), (8.0, 0))
        self._clear_groups()
        full = self._day_group([(self.a, "00:00", "12:00"), (self.b, "12:00", "00:00")])
        self.assertEqual(shift.gap_summary(full, _ts(2026, 10, 5, 20)), (0.0, 0))

    def test_gap_summary_days(self):
        """一月一轮：按当月实际天数算，2 月自动跟着缩。"""
        group = self._month_group([10, 5])
        self.assertEqual(shift.gap_summary(group, _ts(2026, 10, 5, 12)), (0.0, 16))
        self.assertEqual(shift.gap_summary(group, _ts(2026, 2, 5, 12)), (0.0, 13))
        # 铺满整月（10 + 21）没有空档；2 月截到 28 后也没有
        self._clear_groups()
        full = self._month_group([10, 21])
        self.assertEqual(shift.gap_summary(full, _ts(2026, 10, 5, 12)), (0.0, 0))
        self.assertEqual(shift.gap_summary(full, _ts(2026, 2, 5, 12)), (0.0, 0))

    def test_gap_payload_flag(self):
        group = self._day_group([(self.a, "00:00", "08:00"), (self.b, "08:00", "16:00")])
        payload = api._group_payload(  # noqa: SLF001
            group, repo.get_settings(), _ts(2026, 10, 5, 20), None, None
        )
        self.assertTrue(payload.get("gap"))
        self.assertEqual(payload.get("state"), "gap")
        self.assertEqual(payload.get("duty_server_id"), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
