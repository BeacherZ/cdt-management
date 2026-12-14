#!/usr/bin/env python3
"""一月一轮的「月中空档」测试。

锁死几条规则：
  1. 每段的起止日由用户填，位置不再从 1 号顺序累加 —— 段与段之间可以留空；
  2. 空档期 `duty_at` 返回 None（全组停机），`gap_summary` 按没排到的天数求和，
     不能再用「最后一段结束日」推算（1–8 + 15–24 的实际空档是 13 天，不是 7 天）；
  3. 重叠、倒日、越界、混填（有的给起止日、有的只给天数）一律拒绝保存；
  4. 止日超过当月天数自动截断；整段落在月末之外的当月不生效；
  5. 老写法只给 days 的仍然按顺序铺，升级前后行为一致；
  6. 老库（没有 start_day/end_day）启动时被迁移函数按原顺序回填。

跑法：python scripts/test_month_gap.py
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

_TMP = tempfile.mkdtemp(prefix="cdt-month-gap-")
os.environ["CDT_DATA_DIR"] = _TMP
os.environ["CDT_DRY_RUN"] = "1"
os.environ["CDT_MOCK_OP_DELAY"] = "0"

from app import db, repo, shift  # noqa: E402

TZ = dt.timezone(dt.timedelta(hours=8))


def _ts(year: int, month: int, day: int, hour: int = 12) -> float:
    return dt.datetime(year, month, day, hour, tzinfo=TZ).timestamp()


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


class MonthGap(unittest.TestCase):
    def setUp(self) -> None:
        db.init_db()
        repo.set_settings({"timezone": "Asia/Shanghai"})
        db.execute("DELETE FROM shift_members")
        db.execute("DELETE FROM shift_groups")
        db.execute("DELETE FROM shift_runs")
        self.a = _make_server("香港-A")
        self.b = _make_server("香港-B")

    def _group(self, spans: list[tuple[int, int]], servers: list[int] | None = None) -> dict:
        ids = servers or [self.a, self.b]
        members = [
            {"server_id": sid, "start_day": start, "end_day": end}
            for sid, (start, end) in zip(ids, spans, strict=False)
        ]
        group_id = repo.upsert_group(
            {"name": "月租组", "enabled": True, "cycle": "month", "members": members}
        )
        return repo.get_group(group_id) or {}

    def _duty_label(self, group: dict, when: float) -> str | None:
        picked = shift.duty_at(group, when)
        return str(picked[0].get("label")) if picked else None

    # ---------------------------------------------------------------- 位置与空档

    def test_mid_month_gap_leaves_duty_empty(self):
        """1–8 当班 A、9–14 空档、15–24 当班 B、25–31 空档。"""
        group = self._group([(1, 8), (15, 24)])
        self.assertEqual(self._duty_label(group, _ts(2026, 12, 1)), "香港-A")
        self.assertEqual(self._duty_label(group, _ts(2026, 12, 8, 23)), "香港-A")
        # 月中空档：没人当班，引擎按空档处理（全组停机）
        self.assertIsNone(self._duty_label(group, _ts(2026, 12, 9)))
        self.assertIsNone(self._duty_label(group, _ts(2026, 12, 14)))
        self.assertEqual(self._duty_label(group, _ts(2026, 12, 15)), "香港-B")
        self.assertEqual(self._duty_label(group, _ts(2026, 12, 24, 23)), "香港-B")
        self.assertIsNone(self._duty_label(group, _ts(2026, 12, 25)))
        self.assertIsNone(self._duty_label(group, _ts(2026, 12, 31)))

    def test_gap_days_sum_all_segments(self):
        """空档天数 = 当月天数 - 各段之和：18 天有人 vs 31 天 → 13 天空档。

        以前用「最后一段结束日」算，会得出 31-24=7 天，把 9–14 那 6 天漏掉。
        """
        group = self._group([(1, 8), (15, 24)])
        gap_hours, gap_days = shift.gap_summary(group, _ts(2026, 12, 20))
        self.assertEqual(gap_hours, 0.0)
        self.assertEqual(gap_days, 13)

    def test_gap_at_month_start(self):
        """月初也能空：5–10 当班、15–20 当班，1–4 与 11–14、21–31 都是空档。"""
        group = self._group([(5, 10), (15, 20)])
        self.assertIsNone(self._duty_label(group, _ts(2026, 12, 1)))
        self.assertEqual(self._duty_label(group, _ts(2026, 12, 5)), "香港-A")
        self.assertIsNone(self._duty_label(group, _ts(2026, 12, 11)))
        self.assertEqual(self._duty_label(group, _ts(2026, 12, 15)), "香港-B")
        _, gap_days = shift.gap_summary(group, _ts(2026, 12, 18))
        self.assertEqual(gap_days, 31 - 12)

    def test_full_month_has_no_gap(self):
        group = self._group([(1, 15), (16, 31)])
        self.assertEqual(shift.gap_summary(group, _ts(2026, 12, 10))[1], 0)

    def test_layout_sorted_by_start_day(self):
        """行顺序和日期顺序不一致时，按起日排序输出，不能按 position。"""
        group = self._group([(15, 24), (1, 8)])
        layout = shift._month_layout(group, 2026, 12)  # noqa: SLF001
        self.assertEqual([(m["label"], s, e) for m, s, e in layout],
                         [("香港-B", 1, 8), ("香港-A", 15, 24)])

    def test_next_switch_after_gap(self):
        """空档期间「下次换班」指向后面最近那一段的起点，不是月末。"""
        group = self._group([(1, 8), (15, 24)])
        # 12/9 在空档里，下一班是 12/15 0 点
        self.assertEqual(shift.next_switch_at(group, _ts(2026, 12, 9)), int(_ts(2026, 12, 15, 0)))

    def test_span_label_uses_filled_range(self):
        group = self._group([(1, 8), (15, 24)])
        member = next(m for m in group["members"] if int(m["server_id"]) == self.a)
        self.assertEqual(shift.member_span_label(group, member, _ts(2026, 12, 5)), "1–8 日")

    # ---------------------------------------------------------------- 校验

    def test_overlap_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            self._group([(1, 15), (10, 20)])
        self.assertIn("有重叠", str(ctx.exception))

    def test_reversed_days_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            self._group([(20, 10), (25, 31)])
        self.assertIn("止日不能早于起日", str(ctx.exception))

    def test_out_of_range_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            self._group([(0, 5), (10, 20)])
        self.assertIn("超出 1–31", str(ctx.exception))
        with self.assertRaises(ValueError) as ctx:
            self._group([(1, 5), (10, 32)])
        self.assertIn("超出 1–31", str(ctx.exception))

    def test_mixed_style_rejected(self):
        """一台给起止日、一台只给天数：不猜用户要哪种，直接拒绝。"""
        with self.assertRaises(ValueError) as ctx:
            repo.upsert_group(
                {
                    "name": "月租组",
                    "enabled": True,
                    "cycle": "month",
                    "members": [
                        {"server_id": self.a, "start_day": 1, "end_day": 8},
                        {"server_id": self.b, "days": 10},
                    ],
                }
            )
        self.assertIn("每台启用的成员都要填起止日", str(ctx.exception))

    # ---------------------------------------------------------------- 月末截断

    def test_february_truncates_end_day(self):
        """2 月填 25–31 → 截到 28；整月只有 25–28 有人，29–31 不存在。"""
        group = self._group([(1, 10), (25, 31)])
        self.assertEqual(self._duty_label(group, _ts(2026, 2, 28, 23)), "香港-B")
        self.assertEqual(shift.gap_summary(group, _ts(2026, 2, 26))[1], 14)  # 11–24 空档

    def test_segment_beyond_month_end_is_dropped(self):
        """2 月填 30–31：整段落在月末之外，当月不生效（不会报错，也不会排进去）。"""
        group = self._group([(1, 10), (30, 31)])
        layout = shift._month_layout(group, 2026, 2)  # noqa: SLF001
        self.assertEqual([(m["label"], s, e) for m, s, e in layout], [("香港-A", 1, 10)])
        self.assertIsNone(self._duty_label(group, _ts(2026, 2, 28)))

    # ---------------------------------------------------------------- 兼容与迁移

    def test_legacy_days_still_sequential(self):
        """老写法（只给 days）继续按顺序从 1 号铺，行为不变。"""
        group_id = repo.upsert_group(
            {
                "name": "月租组",
                "enabled": True,
                "cycle": "month",
                "members": [
                    {"server_id": self.a, "days": 10},
                    {"server_id": self.b, "days": 10},
                ],
            }
        )
        group = repo.get_group(group_id) or {}
        layout = shift._month_layout(group, 2026, 12)  # noqa: SLF001
        self.assertEqual([(m["label"], s, e) for m, s, e in layout],
                         [("香港-A", 1, 10), ("香港-B", 11, 20)])
        # 21–31 没人排 → 空档
        self.assertIsNone(self._duty_label(group, _ts(2026, 12, 25)))

    def test_migration_fills_days_from_order(self):
        """老库只有 days：迁移后 start_day/end_day 被回填，排班结果和升级前逐日一致。"""
        group_id = repo.upsert_group(
            {"name": "老组", "enabled": True, "cycle": "month",
             "members": [{"server_id": self.a, "days": 8}, {"server_id": self.b, "days": 6}]}
        )
        # 模拟升级前的数据：把起止日抹掉，只留 days
        db.execute("UPDATE shift_members SET start_day=0, end_day=0 WHERE group_id=?", (group_id,))
        db._migrate_month_days(db.connect())  # noqa: SLF001
        rows = db.query(
            "SELECT server_id, start_day, end_day, days FROM shift_members "
            "WHERE group_id=? ORDER BY position",
            (group_id,),
        )
        self.assertEqual([(int(r["start_day"]), int(r["end_day"])) for r in rows], [(1, 8), (9, 14)])
        self.assertEqual([int(r["days"]) for r in rows], [8, 6])
        group = repo.get_group(group_id) or {}
        self.assertEqual(self._duty_label(group, _ts(2026, 12, 8, 23)), "香港-A")
        self.assertIsNone(self._duty_label(group, _ts(2026, 12, 15)))

    def test_migration_keeps_existing_ranges(self):
        """已经有起止日的组，迁移一个字节都不动。"""
        group = self._group([(1, 8), (15, 24)])
        before = db.query(
            "SELECT server_id, start_day, end_day FROM shift_members ORDER BY position"
        )
        db._migrate_month_days(db.connect())  # noqa: SLF001
        after = db.query(
            "SELECT server_id, start_day, end_day FROM shift_members ORDER BY position"
        )
        self.assertEqual([tuple(r) for r in before], [tuple(r) for r in after])

    def test_migration_does_not_overwrite_partial_rows(self):
        """只有部分行缺起止日时，已有段原样保留，缺的那台接在后面。

        以前是「只要有一行缺就整组按 days 重铺」：1–8 / 15–24 会被改成 1–8 / 9–18，
        用户特意留的月中空档就这么没了，还每天跑错机器。
        """
        group_id = repo.upsert_group(
            {
                "name": "月租组",
                "enabled": True,
                "cycle": "month",
                "members": [
                    {"server_id": self.a, "start_day": 1, "end_day": 8},
                    {"server_id": self.b, "start_day": 15, "end_day": 24},
                ],
            }
        )
        # 模拟「新增一台成员没填起止日」的脏数据
        third = _make_server("香港-C")
        db.execute(
            "INSERT INTO shift_members "
            "(group_id, server_id, position, hours, days, enabled, slot_name, "
            " start_time, end_time, start_day, end_day) "
            "VALUES (?, ?, ?, ?, ?, 1, '', '', '', 0, 0)",
            (group_id, third, 2, 5.0, 5),
        )
        db._migrate_month_days(db.connect())  # noqa: SLF001
        rows = db.query(
            "SELECT server_id, start_day, end_day FROM shift_members "
            "WHERE group_id=? ORDER BY position",
            (group_id,),
        )
        self.assertEqual(
            [(int(r["start_day"]), int(r["end_day"])) for r in rows],
            [(1, 8), (15, 24), (25, 29)],
        )
        # 空档还在：9–14 与 30–31
        group = repo.get_group(group_id) or {}
        self.assertIsNone(self._duty_label(group, _ts(2026, 12, 12)))
        self.assertEqual(self._duty_label(group, _ts(2026, 12, 26)), "香港-C")

    def test_legacy_segment_does_not_overlap_explicit(self):
        """半新半旧的数据：兜底段接在显式段之后，不能从 1 号起铺出重叠。

        「A 只有 days=20」+「B 显式 15–24」以前会算出 1–20 与 15–24 两段重叠，
        引擎按起日取第一个命中，B 那 6 天被静默吃掉，空档天数还把重叠算两遍。
        """
        group_id = repo.upsert_group(
            {
                "name": "月租组",
                "enabled": True,
                "cycle": "month",
                "members": [
                    {"server_id": self.a, "start_day": 1, "end_day": 10},
                    {"server_id": self.b, "start_day": 15, "end_day": 24},
                ],
            }
        )
        db.execute(
            "UPDATE shift_members SET start_day=0, end_day=0, days=20 WHERE server_id=?",
            (self.a,),
        )
        group = repo.get_group(group_id) or {}
        layout = shift._month_layout(group, 2026, 12)  # noqa: SLF001
        spans = [(s, e) for _m, s, e in layout]
        for (s1, e1), (s2, _e2) in zip(spans, spans[1:]):
            self.assertLess(e1, s2, f"段 {s1}–{e1} 与 {s2} 起重叠")
        self.assertEqual(self._duty_label(group, _ts(2026, 12, 18)), "香港-B")
        # 覆盖 15–24（10 天）+ 25–31（7 天）= 17 天，空档 1–14 共 14 天
        self.assertEqual(shift.gap_summary(group, _ts(2026, 12, 18))[1], 14)


if __name__ == "__main__":
    unittest.main(verbosity=2)
