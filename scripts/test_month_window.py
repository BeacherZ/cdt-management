#!/usr/bin/env python3
"""一月一轮「组级运行窗口」的判定测试。

锁死几条规则：
  1. 默认窗口 00:00–00:00 = 全天，和升级前「0 点交接、全天当班」逐秒一致；
  2. 白天窗口（08:00–20:00）：只在窗口内开机，窗口外全组停机（空档）；
  3. 跨午夜窗口（20:00–次日 02:00）：终点早于起点，00:00–02:00 仍归前一天那位；
  4. 月末溢出：跨午夜窗口在月末最后一天自然溢到次月凌晨，班次仍归上月最后一段；
  5. 排班日以窗口起点为界（不是自然日 0 点），代班复位、通知去重都跟着它走；
  6. 脏值（空串 / 非 HH:MM / 24 点以上）退回全天，不把整组算崩；
  7. 保存时 25:00、起止相同这类非法窗口直接拒绝，一天一轮的组该字段归零。

跑法：python scripts/test_month_window.py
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
_TMP = tempfile.mkdtemp(prefix="cdt-month-window-")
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


class MonthWindow(unittest.TestCase):
    def setUp(self) -> None:
        db.init_db()
        repo.set_settings({"timezone": "Asia/Shanghai"})
        db.execute("DELETE FROM shift_members")
        db.execute("DELETE FROM shift_groups")
        db.execute("DELETE FROM shift_runs")
        self.a = _make_server("香港-A")
        self.b = _make_server("香港-B")
        self.c = _make_server("香港-C")

    def _group(
        self, spans: list[tuple[int, int]], window_start: str = "00:00", window_end: str = "00:00"
    ) -> dict:
        members = [
            {"server_id": sid, "start_day": s, "end_day": e}
            for sid, (s, e) in zip((self.a, self.b, self.c), spans, strict=False)
        ]
        group_id = repo.upsert_group(
            {
                "name": "月租组",
                "enabled": True,
                "cycle": "month",
                "window_start": window_start,
                "window_end": window_end,
                "members": members,
            }
        )
        return repo.get_group(group_id) or {}

    def _label_at(self, group: dict, when: float) -> str:
        picked = shift.duty_at(group, when)
        self.assertIsNotNone(picked)
        return str(picked[0].get("label") or "")

    # ------------------------------------------------------------------
    # 默认全天
    # ------------------------------------------------------------------
    def test_default_window_is_full_day(self):
        """不填运行窗口 = 全天当班，和升级前「换班日 0 点交接」完全一致。"""
        group = self._group([(1, 10), (11, 20), (21, 31)])
        self.assertEqual(group["window_start"], "00:00")
        self.assertEqual(group["window_end"], "00:00")
        self.assertEqual(self._label_at(group, _ts(2026, 10, 10, 23, 59)), "香港-A")
        self.assertEqual(self._label_at(group, _ts(2026, 10, 11, 0, 0)), "香港-B")
        self.assertEqual(shift.duty_at(group, _ts(2026, 10, 11, 0, 0))[1], int(_ts(2026, 10, 11)))
        self.assertEqual(shift.next_switch_at(group, _ts(2026, 10, 5, 12)), _ts(2026, 10, 11))

    # ------------------------------------------------------------------
    # 白天窗口
    # ------------------------------------------------------------------
    def test_day_window_restricts_duty(self):
        """08:00–20:00：窗口外全组停机（None），窗口内才轮到当班那位。"""
        group = self._group([(1, 15), (16, 31)], window_start="08:00", window_end="20:00")
        # 窗口外
        self.assertIsNone(shift.duty_at(group, _ts(2026, 12, 15, 7, 59)))
        self.assertIsNone(shift.duty_at(group, _ts(2026, 12, 15, 20, 0)))
        # 窗口内：08:00 开机
        self.assertEqual(self._label_at(group, _ts(2026, 12, 15, 8, 0)), "香港-A")
        self.assertEqual(self._label_at(group, _ts(2026, 12, 15, 19, 59)), "香港-A")
        # slot 起点 = 段首日的窗口开始（12-01 08:00）
        self.assertEqual(shift.duty_at(group, _ts(2026, 12, 15, 8, 0))[1], int(_ts(2026, 12, 1, 8)))
        # 段边界：16 号 08:00 换 B
        self.assertEqual(self._label_at(group, _ts(2026, 12, 16, 8, 0)), "香港-B")
        self.assertEqual(shift.duty_at(group, _ts(2026, 12, 16, 8, 0))[1], int(_ts(2026, 12, 16, 8)))
        # 下一班 = 当班段最后一天（15 号）的窗口结束 20:00
        self.assertEqual(shift.next_switch_at(group, _ts(2026, 12, 15, 10)), _ts(2026, 12, 15, 20))

    # ------------------------------------------------------------------
    # 跨午夜窗口
    # ------------------------------------------------------------------
    def test_cross_midnight_window(self):
        """20:00–02:00：00:00–02:00 仍归前一天那位，02:00–20:00 是空档。"""
        group = self._group([(1, 15), (16, 31)], window_start="20:00", window_end="02:00")
        # 白天空档（02:00–20:00）
        self.assertIsNone(shift.duty_at(group, _ts(2026, 12, 15, 19, 59)))
        self.assertIsNone(shift.duty_at(group, _ts(2026, 12, 16, 2, 0)))
        # 20:00 开机，属于当天（15 号）
        self.assertEqual(self._label_at(group, _ts(2026, 12, 15, 20, 0)), "香港-A")
        self.assertEqual(self._label_at(group, _ts(2026, 12, 15, 23, 59)), "香港-A")
        # 次日凌晨 0–2 点仍归前一天（15 号）的 A
        self.assertEqual(self._label_at(group, _ts(2026, 12, 16, 0, 0)), "香港-A")
        self.assertEqual(self._label_at(group, _ts(2026, 12, 16, 1, 59)), "香港-A")
        # slot 起点 = 段首日 20:00（12-01 20:00），不是 16 号
        self.assertEqual(shift.duty_at(group, _ts(2026, 12, 16, 0, 30))[1], int(_ts(2026, 12, 1, 20)))
        # 16 号 20:00 才换 B
        self.assertEqual(self._label_at(group, _ts(2026, 12, 16, 20, 0)), "香港-B")
        # 下一班 = A 段最后一天 15 号的窗口结束 = 16 号 02:00
        self.assertEqual(shift.next_switch_at(group, _ts(2026, 12, 15, 20)), _ts(2026, 12, 16, 2))

    def test_month_end_overflow_cross_midnight(self):
        """月末最后一天 + 跨午夜窗口：班次自然溢到次月凌晨，仍归上月最后一段。"""
        group = self._group([(1, 15), (16, 31)], window_start="20:00", window_end="02:00")
        # 12-31 20:00 开机 → B（12 月 16–31 段）
        self.assertEqual(self._label_at(group, _ts(2026, 12, 31, 20, 0)), "香港-B")
        self.assertEqual(self._label_at(group, _ts(2026, 12, 31, 23, 59)), "香港-B")
        # 次年 1-01 凌晨 0–2 点仍是 12 月最后一段 B
        self.assertEqual(self._label_at(group, _ts(2027, 1, 1, 0, 0)), "香港-B")
        self.assertEqual(self._label_at(group, _ts(2027, 1, 1, 1, 59)), "香港-B")
        # 1-01 02:00 收班，20:00 才开 1 月第一段 A
        self.assertIsNone(shift.duty_at(group, _ts(2027, 1, 1, 2, 0)))
        self.assertEqual(self._label_at(group, _ts(2027, 1, 1, 20, 0)), "香港-A")

    def test_february_28_overflow(self):
        """2 月只有 28 天：末段 28 号跨午夜溢到 3-01 凌晨，仍归 2 月那位。"""
        group = self._group([(1, 15), (16, 28)], window_start="20:00", window_end="02:00")
        self.assertEqual(self._label_at(group, _ts(2026, 2, 28, 23, 59)), "香港-B")
        self.assertEqual(self._label_at(group, _ts(2026, 3, 1, 0, 0)), "香港-B")
        self.assertEqual(self._label_at(group, _ts(2026, 3, 1, 1, 59)), "香港-B")
        self.assertIsNone(shift.duty_at(group, _ts(2026, 3, 1, 2, 0)))
        self.assertEqual(self._label_at(group, _ts(2026, 3, 1, 20, 0)), "香港-A")

    def test_next_switch_clamps_end_day_to_month_length(self):
        """2 月填 16–31 会被截到月末：next_switch 不能因 end_day 超月而报错。"""
        group = self._group([(1, 15), (16, 31)])
        # 2 月 28 号 B 当班，下一班 = 3-01 00:00（全天窗口，段被截到 28 号）
        self.assertEqual(shift.next_switch_at(group, _ts(2026, 2, 28, 12)), int(_ts(2026, 3, 1)))
        # 闰年 2 月 29 号，下一班仍 = 3-01 00:00
        self.assertEqual(shift.next_switch_at(group, _ts(2028, 2, 29, 12)), int(_ts(2028, 3, 1)))

    # ------------------------------------------------------------------
    # 窗口解析与脏值
    # ------------------------------------------------------------------
    def test_window_span_parsing(self):
        """_window_span 的几种形态与脏值兜底。"""
        self.assertEqual(
            shift._window_span({"window_start": "00:00", "window_end": "00:00"}), (0, 1440)  # noqa: SLF001
        )
        self.assertEqual(
            shift._window_span({"window_start": "08:00", "window_end": "20:00"}), (480, 1200)  # noqa: SLF001
        )
        self.assertEqual(
            shift._window_span({"window_start": "20:00", "window_end": "02:00"}), (1200, 120)  # noqa: SLF001
        )
        # 结束 00:00 且起点非零 = 到当天 24:00
        self.assertEqual(
            shift._window_span({"window_start": "08:00", "window_end": "00:00"}), (480, 1440)  # noqa: SLF001
        )
        # 脏值退回全天，不把整组算崩
        self.assertEqual(shift._window_span({"window_start": "25:00", "window_end": "xx"}), (0, 1440))  # noqa: SLF001
        self.assertEqual(shift._window_span({}), (0, 1440))  # noqa: SLF001

    # ------------------------------------------------------------------
    # 保存校验
    # ------------------------------------------------------------------
    def test_save_validates_window(self):
        """非法窗口拒绝；短格式归一化；切回一天一轮归零。"""
        # 非法 HH:MM
        with self.assertRaises(ValueError):
            self._group([(1, 15), (16, 31)], window_start="25:00", window_end="20:00")
        # 起止相同（非 00:00）= 零长度窗口
        with self.assertRaises(ValueError):
            self._group([(1, 15), (16, 31)], window_start="10:00", window_end="10:00")
        # 短格式归一化
        group_id = repo.upsert_group(
            {
                "name": "月租组",
                "enabled": True,
                "cycle": "month",
                "window_start": "8:00",
                "window_end": "20:00",
                "members": [
                    {"server_id": self.a, "start_day": 1, "end_day": 15},
                    {"server_id": self.b, "start_day": 16, "end_day": 31},
                ],
            }
        )
        self.assertEqual((repo.get_group(group_id) or {})["window_start"], "08:00")
        # 切回一天一轮：窗口归零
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
        self.assertEqual(group["window_start"], "00:00")
        self.assertEqual(group["window_end"], "00:00")

    def test_payload_carries_window(self):
        """界面要能回填这个值，否则一保存就把它覆盖成全天。"""
        group = self._group([(1, 15), (16, 31)], window_start="08:00", window_end="20:00")
        payload = api._group_payload(group, repo.get_settings(), _ts(2026, 12, 5))  # noqa: SLF001
        self.assertEqual(payload["window_start"], "08:00")
        self.assertEqual(payload["window_end"], "20:00")

    # ------------------------------------------------------------------
    # 排班日 / 代班复位
    # ------------------------------------------------------------------
    def test_day_key_uses_window_start(self):
        """排班日以窗口起点为界，不是自然日 0 点。"""
        group = self._group([(1, 15), (16, 31)], window_start="20:00", window_end="02:00")
        # 自然日 16 号 0 点，仍属 15 号那班跨午夜的尾巴
        self.assertEqual(shift._day_key(group, _ts(2026, 12, 16, 0, 0)), "2026-12-15")  # noqa: SLF001
        # 20:00 才是排班日翻页点
        self.assertEqual(shift._day_key(group, _ts(2026, 12, 16, 20, 0)), "2026-12-16")  # noqa: SLF001

    def test_reset_failover_follows_window_start(self):
        """代班复位跟着窗口起点走：08:00 开机那一刻才复位，不是自然日 0 点。"""
        group = self._group([(1, 15), (16, 31)], window_start="08:00", window_end="20:00")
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
        # 16 号 08:00 排班日翻到 16 号 → 复位成排班表当班
        result = shift._reset_month_day_failover(group, group_id, _ts(2026, 12, 16, 8, 0))  # noqa: SLF001
        self.assertIsNotNone(result)
        self.assertEqual(int(result["failover"]), 0)
        self.assertEqual(str(result["duty_day"]), "")

    def test_window_change_closes_events_and_runs(self):
        """运行窗口一改，旧班次（slot）就作废：进行中的事件收尾、旧 run 清掉。"""
        group = self._group([(1, 15), (16, 31)], window_start="08:00", window_end="20:00")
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
        # 窗口 08:00–20:00 → 09:00–21:00，slot 起点整体后移一小时
        repo.upsert_group(
            {
                "id": group_id,
                "name": "月租组",
                "enabled": True,
                "cycle": "month",
                "window_start": "09:00",
                "window_end": "21:00",
                "members": [
                    {"server_id": self.a, "start_day": 1, "end_day": 15},
                    {"server_id": self.b, "start_day": 16, "end_day": 31},
                ],
            }
        )
        self.assertEqual((repo.get_event(event_id) or {}).get("status"), "done")
        self.assertIsNone(repo.get_run(group_id, old_slot))
        fresh = repo.get_group(group_id) or {}
        new_slot = str(shift.duty_at(fresh, _ts(2026, 12, 16, 10))[1])
        self.assertEqual(int(new_slot) - int(old_slot), 3600)
        self.assertIsNone(repo.get_run(group_id, new_slot))

    def test_span_text_follows_schedule_day(self):
        """跨月那几小时里，报告/界面写的段必须是「上一位在跑的那段」。"""
        group = self._group([(1, 10), (11, 20), (21, 30)], window_start="20:00", window_end="02:00")
        duty_c = repo.get_server(self.c, decrypt_secret=True) or {}
        duty_c = {**duty_c, "_timezone": "Asia/Shanghai"}
        # 11 月 30 号 20:00 起 C 当班，一直溢到 12-01 02:00，仍属 11 月 21–30 段
        text = shift._shift_span(group, duty_c, {}, _ts(2026, 12, 1, 0, 30))  # noqa: SLF001
        self.assertIn("11 月 21–30 日", text)
        # 12-01 20:00 才切到 12 月第 1 段
        text = shift._shift_span(group, duty_c, {}, _ts(2026, 12, 1, 20, 0))  # noqa: SLF001
        self.assertIn("12 月 1–10 日", text)


    def test_gap_slot_key_stable_per_window_off(self):
        """窗口外时段用「空档结束时刻」去重：同一段稳定、不同段互不吞事件。"""
        group = self._group([(1, 15), (16, 31)], window_start="08:00", window_end="20:00")
        # 15 号晚窗口外 → 16 号 08:00 才开，同一段内键一致
        self.assertEqual(
            shift._gap_slot_key(group, _ts(2026, 12, 15, 21)), str(int(_ts(2026, 12, 16, 8)))  # noqa: SLF001
        )
        self.assertEqual(
            shift._gap_slot_key(group, _ts(2026, 12, 16, 3)), str(int(_ts(2026, 12, 16, 8)))  # noqa: SLF001
        )
        # 16 号晚是另一段窗口外，键必须不同，否则前一天的停机失败标记会把今天吞掉
        self.assertEqual(
            shift._gap_slot_key(group, _ts(2026, 12, 16, 21)), str(int(_ts(2026, 12, 17, 8)))  # noqa: SLF001
        )

    def test_gap_slot_key_merges_config_gap_and_window_off(self):
        """空档日 + 相邻窗口外时段连成一段停机期，去重键应恒等于这段的结束时刻。"""
        group = self._group([(1, 8), (15, 24)], window_start="08:00", window_end="20:00")
        # 8 号晚窗口外 → 9–14 空档 → 15 号凌晨窗口外，一路停到 15 号 08:00
        for ts in (
            _ts(2026, 12, 8, 21),
            _ts(2026, 12, 13, 12),
            _ts(2026, 12, 15, 3),
        ):
            self.assertEqual(
                shift._gap_slot_key(group, ts), str(int(_ts(2026, 12, 15, 8)))  # noqa: SLF001
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
