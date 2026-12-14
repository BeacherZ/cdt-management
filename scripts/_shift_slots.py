#!/usr/bin/env python3
"""测试用的排班表构造：让第 1 位成员此刻当班。

一天一轮现在是「当天 0–24 点的一张排班表」，当班由真实时钟决定，`anchor_at`
不再参与判定。测试要钉住「第 1 位当班」这个前提，就只能让他的班次真的盖住
此刻：按当前小时往前挪 1 小时作为起点，第 2 位从第 1 位结束跑到第 1 位开始。

用法：

    "members": [*_pair(self.a, self.b)]
"""

from __future__ import annotations

import datetime as dt


def slots(first_hours: float = 12.0) -> tuple[str, str]:
    """第 1 位的起止时刻；此刻一定落在 [起, 止) 里。"""
    start = (dt.datetime.now().hour - 1) % 24
    end = (start + int(round(first_hours))) % 24
    return f"{start:02d}:00", f"{end:02d}:00"


def pair(first: int, second: int) -> list[dict]:
    """两台成员：第 1 位此刻当班，第 2 位接他的班（首尾相接，没有空档）。"""
    start, end = slots()
    return [
        {"server_id": first, "start_time": start, "end_time": end},
        {"server_id": second, "start_time": end, "end_time": start},
    ]
