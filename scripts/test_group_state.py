#!/usr/bin/env python3
"""换班组徽章状态测试（纯函数，不碰数据库 / 阿里云）。

徽章要回答的是「此刻这个组到底在干什么」，所以判定看的是实例真实状态 +
本班次的覆盖来源，而不是上一轮写进库的 phase：

    正常排班中（绿） / 换班中（黄） / 故障转移中（黄） / 已停机（红）
    换班异常（红） / 空档中 / 待排班 / 已停用

    手动换班、抢占恢复、状态读不到都归「换班中」；熔断和超限停机都归「已停机」。
    徽章只说用户扫一眼要知道的，过程细节在事件里。

跑法：python scripts/test_group_state.py
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="cdt-group-state-")
os.environ["CDT_DATA_DIR"] = _TMP
os.environ["CDT_DRY_RUN"] = "1"

from app import api  # noqa: E402


def _server(server_id: int, status: str) -> dict:
    return {"id": server_id, "instance_status": status}


class GroupState(unittest.TestCase):
    def _state(
        self,
        *,
        enabled: bool = True,
        run: dict | None = None,
        duty_status: str = "Running",
        other_status: str = "Stopped",
        members: int = 2,
    ) -> str:
        group = {"id": 1, "enabled": enabled}
        member_rows = [{"server_id": 1}, {"server_id": 2}, {"server_id": 3}][:members]
        picked = (member_rows[0], 0) if member_rows else None
        servers = {1: _server(1, duty_status), 2: _server(2, other_status)}
        if members >= 3:
            servers[3] = _server(3, "Stopped")
        return api.group_state(group, run or {}, picked, member_rows, servers)

    def test_all_matching_is_scheduled(self):
        self.assertEqual(self._state(), "scheduled")
        self.assertEqual(api.GROUP_STATES["scheduled"], "正常排班中")

    def test_duty_stopped_is_switching(self):
        """该跑却没跑：被抢占或被手动关机，引擎正拉起，统一显示「换班中」。"""
        self.assertEqual(self._state(duty_status="Stopped"), "switching")

    def test_duty_starting_is_switching(self):
        self.assertEqual(self._state(duty_status="Starting"), "switching")

    def test_standby_still_running_is_switching(self):
        """换班还没到位：下一台已经开了，上一台还没停完。"""
        self.assertEqual(self._state(other_status="Running"), "switching")

    def test_failover_stays_amber_for_whole_slot(self):
        self.assertEqual(self._state(run={"failover": 1, "phase": "failover"}), "failover")
        # 故障转移后重新就绪，仍然算这段班次的故障转移，不是「正常排班中」
        self.assertEqual(self._state(run={"failover": 1, "phase": "switching"}), "failover")

    def test_manual_switch_is_plain_switching(self):
        """手动换班不再单独成状态：人切的和自动切的是同一件事。

        过程里（当班还没起来）是「换班中」；切完了（当班 Running + 其余停机）
        就是「正常排班中」，不再整段挂着「手动换班中」。
        """
        self.assertEqual(
            self._state(run={"manual": 1, "phase": "manual"}, duty_status="Starting"), "switching"
        )
        self.assertEqual(self._state(run={"manual": 1, "phase": "manual"}), "scheduled")

    def test_next_normal_slot_clears_override(self):
        """下次正常换班开新班次，run 里没有 manual / failover，回到正常排班中。"""
        self.assertEqual(self._state(run={"duty_server_id": 2}), "scheduled")

    def test_stopped_and_error(self):
        # 熔断（全组）和超限（当班）都是流量保护停机，徽章只报「已停机」
        self.assertEqual(self._state(run={"phase": "breaker"}), "stopped")
        self.assertEqual(self._state(run={"phase": "limit_stop"}), "stopped")
        self.assertEqual(self._state(run={"phase": "error"}), "error")

    def test_disabled_and_idle(self):
        self.assertEqual(self._state(enabled=False), "disabled")
        self.assertEqual(self._state(members=1), "idle")

    def test_missing_status_is_switching(self):
        """状态没读到：按「换班中」处理，既不误报正常，也不单独造「状态未知」。"""
        self.assertEqual(self._state(duty_status=""), "switching")
        # 非当班状态没读到也不许报「正常排班中」：不知道它停没停
        self.assertEqual(self._state(other_status=""), "switching")

    def test_labels_cover_every_state(self):
        """每个状态都得有中文文案，界面不能漏出英文 key。"""
        states = {
            "scheduled",
            "switching",
            "failover",
            "stopped",
            "error",
            "disabled",
            "gap",
            "idle",
        }
        self.assertEqual(set(api.GROUP_STATES), states)


if __name__ == "__main__":
    unittest.main(verbosity=2)
