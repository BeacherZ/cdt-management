#!/usr/bin/env python3
"""一月一轮「换班日换班时刻」的判定测试。

锁死几条规则：
  1. 换班时刻默认 00:00，与老行为逐秒一致；
  2. 填 03:00 时，切点在「换班日 03:00」，当天 00:00–02:59 仍算上一位；
  3. 跨月可靠：12-01 00:30 仍属于 11 月最后一段，用的也是 11 月（30 天）的排班表；
  4. 月末天数不一致：28/29/30/31 天自动伸缩，交班时刻跟着落到次月同一时刻；
  5. 配置在 23:30 这种晚于日界的时刻也成立；
  6. 脏值（空串 / 非 HH:MM / 24 点以上）退回 00:00，不把整组算崩；
  7. 保存时 25:00 这类非法值直接拒绝，一天一轮的组该字段归零。

跑法：python scripts/test_month_switch_time.py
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

# 必须在 import app.* 之前设好
_TMP = tempfile.mkdtemp(prefix="cdt-month-switch-")
os.environ["CDT_DATA_DIR"] = _TMP
os.environ["CDT_DRY_RUN"] = "1"
os.environ["CDT_MOCK_OP_DELAY"] = "0"

from _shift_slots import pair as _pair  # noqa: E402
from app import api, db, repo, shift  # noqa: E402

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


class MonthSwitchTime(unittest.TestCase):
    def setUp(self) -> None:
        db.init_db()
        repo.set_settings({"timezone": "Asia/Shanghai"})
        db.execute("DELETE FROM shift_members")
        db.execute("DELETE FROM shift_groups")
        db.execute("DELETE FROM shift_runs")
        self.a = _make_server("香港-A")
        self.b = _make_server("香港-B")
        self.c = _make_server("香港-C")

    def _group(self, days: list[int], switch_time: str = "03:00") -> dict:
        members = [
            {"server_id": sid, "days": day}
            for sid, day in zip((self.a, self.b, self.c), days, strict=False)
        ]
        group_id = repo.upsert_group(
            {
                "name": "月租组",
                "enabled": True,
                "cycle": "month",
                "switch_time": switch_time,
                "members": members,
            }
        )
        return repo.get_group(group_id) or {}

    def _label_at(self, group: dict, when: float) -> str:
        picked = shift.duty_at(group, when)
        self.assertIsNotNone(picked)
        return str(picked[0].get("label") or "")

    def test_default_is_midnight(self):
        """不填换班时刻 = 0 点交接，和升级前完全一致。"""
        group = self._group([10, 10, 11], switch_time="")
        self.assertEqual(group["switch_time"], "00:00")
        self.assertEqual(self._label_at(group, _ts(2026, 10, 10, 23, 59)), "香港-A")
        self.assertEqual(self._label_at(group, _ts(2026, 10, 11, 0, 0)), "香港-B")
        self.assertEqual(shift.duty_at(group, _ts(2026, 10, 11, 0, 0))[1], int(_ts(2026, 10, 11)))
        self.assertEqual(shift.next_switch_at(group, _ts(2026, 10, 5, 12)), _ts(2026, 10, 11))

    def test_3am_switch_mid_month(self):
        """03:00 交接：02:59 还是上一位，03:00 才换，slot 落在 03:00。"""
        group = self._group([15, 16])
        self.assertEqual(self._label_at(group, _ts(2026, 12, 15, 22)), "香港-A")
        self.assertEqual(self._label_at(group, _ts(2026, 12, 16, 0)), "香港-A")
        self.assertEqual(self._label_at(group, _ts(2026, 12, 16, 2, 59)), "香港-A")
        self.assertEqual(self._label_at(group, _ts(2026, 12, 16, 3, 0)), "香港-B")
        self.assertEqual(shift.duty_at(group, _ts(2026, 12, 16, 3, 0))[1], int(_ts(2026, 12, 16, 3)))
        self.assertEqual(shift.next_switch_at(group, _ts(2026, 12, 16, 2, 59)), _ts(2026, 12, 16, 3))
        # 段首也是 03:00：1 号 02:59 还没轮到本月这一段
        self.assertEqual(shift.duty_at(group, _ts(2026, 12, 16, 15))[1], int(_ts(2026, 12, 16, 3)))

    def test_cross_month_uses_previous_month_layout(self):
        """12-01 00:30 仍属 11 月最后一段，且按 11 月（30 天）的排班表算。"""
        group = self._group([10, 10, 11])  # 11 月：1-10 / 11-20 / 21-30
        self.assertEqual(self._label_at(group, _ts(2026, 11, 30, 2, 59)), "香港-C")
        self.assertEqual(shift.next_switch_at(group, _ts(2026, 11, 30, 2, 59)), _ts(2026, 12, 1, 3))
        # 0 点到 3 点之间还是 11 月那位，slot 也还是 11-21 03:00
        picked = shift.duty_at(group, _ts(2026, 12, 1, 0, 30))
        self.assertEqual(str(picked[0]["label"]), "香港-C")
        self.assertEqual(picked[1], int(_ts(2026, 11, 21, 3)))
        # 3 点整才换成 12 月第 1 位
        self.assertEqual(self._label_at(group, _ts(2026, 12, 1, 3, 0)), "香港-A")
        self.assertEqual(shift.duty_at(group, _ts(2026, 12, 1, 3, 0))[1], int(_ts(2026, 12, 1, 3)))

    def test_february_end_shifts_to_march_3am(self):
        """2 月 28 天：段排到 28 号，下次换班是 3-01 03:00，不是 3-01 00:00。"""
        group = self._group([15, 15])
        self.assertEqual(self._label_at(group, _ts(2026, 2, 28, 2, 59)), "香港-B")
        self.assertEqual(shift.next_switch_at(group, _ts(2026, 2, 28, 2, 59)), _ts(2026, 3, 1, 3))
        self.assertEqual(self._label_at(group, _ts(2026, 3, 1, 2, 0)), "香港-B")
        self.assertEqual(self._label_at(group, _ts(2026, 3, 1, 3, 0)), "香港-A")

    def test_31_day_month_with_three_members(self):
        """31 天月：末尾那段到 31 号 03:00 才交给下月第 1 位。"""
        group = self._group([10, 10, 11])
        self.assertEqual(self._label_at(group, _ts(2026, 12, 30, 23, 59)), "香港-C")
        self.assertEqual(self._label_at(group, _ts(2026, 12, 31, 3, 0)), "香港-C")
        self.assertEqual(shift.next_switch_at(group, _ts(2026, 12, 31, 3, 0)), _ts(2027, 1, 1, 3))
        self.assertEqual(self._label_at(group, _ts(2027, 1, 1, 2, 59)), "香港-C")
        self.assertEqual(self._label_at(group, _ts(2027, 1, 1, 3, 0)), "香港-A")

    def test_late_switch_after_midnight_boundary(self):
        """23:30 交接：段边界在换班日 23:30，不跨到次日 0 点去算。"""
        group = self._group([15, 16], switch_time="23:30")
        self.assertEqual(self._label_at(group, _ts(2026, 12, 15, 23, 0)), "香港-A")
        self.assertEqual(self._label_at(group, _ts(2026, 12, 16, 0, 10)), "香港-A")
        self.assertEqual(self._label_at(group, _ts(2026, 12, 16, 23, 29)), "香港-A")
        self.assertEqual(self._label_at(group, _ts(2026, 12, 16, 23, 30)), "香港-B")
        self.assertEqual(shift.next_switch_at(group, _ts(2026, 12, 15, 23, 29)), _ts(2026, 12, 16, 23, 30))

    def test_dirty_value_falls_back_to_midnight(self):
        """库里存了脏值也不能把排班算崩，一律退回 0 点。"""
        for value in ("", "3点", "25:00", "12:60", None):
            self.assertEqual(shift._switch_minutes({"switch_time": value}), 0, value)  # noqa: SLF001
        self.assertEqual(shift._switch_minutes({"switch_time": "03:00"}), 180)  # noqa: SLF001

    def test_save_validates_and_resets(self):
        """25:00 拒绝；不带这个字段时保留原值；切回一天一轮归零。"""
        group_id = repo.upsert_group(
            {
                "name": "月租组",
                "enabled": True,
                "cycle": "month",
                "switch_time": "03:00",
                "members": [{"server_id": self.a, "days": 15}, {"server_id": self.b, "days": 16}],
            }
        )
        with self.assertRaises(ValueError):
            repo.upsert_group(
                {
                    "id": group_id,
                    "name": "月租组",
                    "enabled": True,
                    "cycle": "month",
                    "switch_time": "25:00",
                    "members": [
                        {"server_id": self.a, "days": 15},
                        {"server_id": self.b, "days": 16},
                    ],
                }
            )
        # 不带 switch_time：沿用库里的 03:00，别被整表提交清空
        repo.upsert_group(
            {
                "id": group_id,
                "name": "月租组",
                "enabled": True,
                "cycle": "month",
                "members": [{"server_id": self.a, "days": 15}, {"server_id": self.b, "days": 16}],
            }
        )
        self.assertEqual((repo.get_group(group_id) or {})["switch_time"], "03:00")
        # 切回一天一轮：字段归零，免得以后切回月模式时带着一个想不到的时刻
        repo.upsert_group(
            {
                "id": group_id,
                "name": "月租组",
                "enabled": True,
                "cycle": "day",
                "members": [*_pair(self.a, self.b)],
            }
        )
        group = repo.get_group(group_id) or {}
        self.assertEqual(group["cycle"], "day")
        self.assertEqual(group["switch_time"], "00:00")

    def test_payload_carries_switch_time(self):
        """界面要能回填这个值，否则一保存就把它覆盖成 00:00。"""
        group = self._group([15, 16])
        payload = api._group_payload(group, repo.get_settings(), _ts(2026, 12, 5))  # noqa: SLF001
        self.assertEqual(payload["switch_time"], "03:00")

    def test_leap_year_february(self):
        """闰年 2 月 29 天：段排到 29 号，下次换班 3-01 03:00。"""
        group = self._group([15, 15])
        self.assertEqual(self._label_at(group, _ts(2028, 2, 28, 12)), "香港-B")
        self.assertEqual(shift.next_switch_at(group, _ts(2028, 2, 29, 3)), _ts(2028, 3, 1, 3))
        self.assertEqual(self._label_at(group, _ts(2028, 3, 1, 2, 59)), "香港-B")
        self.assertEqual(self._label_at(group, _ts(2028, 3, 1, 3, 0)), "香港-A")

    def test_short_hhmm_is_normalized(self):
        """「3:00」也算合法输入，但库里统一存两位，界面回填不会出现两种写法。"""
        group_id = repo.upsert_group(
            {
                "name": "月租组",
                "enabled": True,
                "cycle": "month",
                "switch_time": "3:00",
                "members": [{"server_id": self.a, "days": 15}, {"server_id": self.b, "days": 16}],
            }
        )
        self.assertEqual((repo.get_group(group_id) or {})["switch_time"], "03:00")

    def test_switch_time_change_closes_events_and_runs(self):
        """换班时刻一改，旧班次（slot）就作废：进行中的事件必须收尾，旧 run 清掉。

        不收尾的话那条事件会永远停在「进行中」转圈（自动换班只开新事件，
        不会回头收拾同组的旧事件），旧 run 也会在库里躺 30 天没人读。
        """
        group = self._group([15, 16])
        group_id = int(group["id"])
        old_slot = str(shift.duty_at(group, _ts(2026, 12, 16, 10))[1])
        event_id = repo.add_event(
            "shift_done",
            "换班进行中",
            group_id=group_id,
            status="running",
        )
        repo.upsert_run(
            group_id,
            old_slot,
            phase=shift.PHASE_SWITCHING,
            event_id=event_id,
            failover=1,
            failover_reason="stall",
            duty_day="2026-12-16",
        )
        # 改时刻（03:00 → 04:00）后旧 slot 的起点整体后移一小时
        repo.upsert_group(
            {
                "id": group_id,
                "name": "月租组",
                "enabled": True,
                "cycle": "month",
                "switch_time": "04:00",
                "members": [{"server_id": self.a, "days": 15}, {"server_id": self.b, "days": 16}],
            }
        )
        self.assertEqual((repo.get_event(event_id) or {}).get("status"), "done")
        self.assertIsNone(repo.get_run(group_id, old_slot))
        fresh = repo.get_group(group_id) or {}
        new_slot = str(shift.duty_at(fresh, _ts(2026, 12, 16, 10))[1])
        self.assertEqual(int(new_slot) - int(old_slot), 3600)
        self.assertIsNone(repo.get_run(group_id, new_slot))

    def test_reset_failover_follows_switch_time(self):
        """代班复位也跟着换班时刻走：02:59 不复位，03:00 才复位。"""
        group = self._group([15, 16])
        group_id = int(group["id"])
        slot = str(shift.duty_at(group, _ts(2026, 12, 16, 10))[1])
        repo.upsert_run(
            group_id,
            slot,
            phase=shift.PHASE_SWITCHING,
            failover=1,
            failover_from=self.b,
            failover_reason="stall",
            duty_server_id=self.b,
            duty_day="2026-12-15",
        )
        # 14 号 23:30 与 15 号 02:59 的排班日都还是 15 号 → 不复位
        self.assertIsNone(
            shift._reset_month_day_failover(group, group_id, _ts(2026, 12, 15, 2, 59))  # noqa: SLF001
        )
        self.assertIsNone(
            shift._reset_month_day_failover(group, group_id, _ts(2026, 12, 16, 2, 59))  # noqa: SLF001
        )
        # 03:00 整，排班日跳到 16 号 → 复位成排班表当班
        result = shift._reset_month_day_failover(group, group_id, _ts(2026, 12, 16, 3, 0))  # noqa: SLF001
        self.assertIsNotNone(result)
        self.assertEqual(int(result["failover"]), 0)
        self.assertEqual(str(result["duty_day"]), "")

    def test_span_text_follows_schedule_day(self):
        """跨月那三小时里，报告/界面写的段必须是「上一位在跑的那段」。"""
        group = self._group([10, 10, 11])  # 11 月 1-10 / 11-20 / 21-30
        duty_c = repo.get_server(self.c, decrypt_secret=True) or {}
        duty_c = {**duty_c, "_timezone": "Asia/Shanghai"}
        # 12-01 00:30 仍属 11 月 21–30 段
        text = shift._shift_span(group, duty_c, {}, _ts(2026, 12, 1, 0, 30))  # noqa: SLF001
        self.assertIn("11 月 21–30 日", text)
        # 03:00 之后才切到 12 月第 1 段
        text = shift._shift_span(group, duty_c, {}, _ts(2026, 12, 1, 3, 0))  # noqa: SLF001
        self.assertIn("12 月 1–10 日", text)
        # 界面成员行的段同理
        member_c = next(m for m in group["members"] if int(m["server_id"]) == self.c)
        self.assertEqual(
            shift.member_span_label(group, member_c, _ts(2026, 12, 1, 0, 30)), "21–30 日"
        )
        self.assertEqual(
            shift.member_span_label(group, member_c, _ts(2026, 12, 1, 3, 0)), "21–31 日"
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
