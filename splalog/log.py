"""ログ: [時刻] 【場面】ひとこと

時刻は、ライブでは今の時刻、録画の解析では録画の中の時刻 (MatchTracker が set_clock で教える)。
裏のスレッド (スプシへの送信・イカランプ・名前読み) から呼んでもよい。
"""
from __future__ import annotations

from datetime import datetime

_clock = None  # () -> datetime。無ければ今の時刻


def set_clock(fn) -> None:
    global _clock
    _clock = fn


def stamp() -> str:
    try:
        t = _clock() if _clock else datetime.now()
    except Exception:
        t = datetime.now()
    return t.strftime("%H:%M:%S")


def say(tag: str, msg: str) -> None:
    print(f"[{stamp()}] 【{tag}】{msg}")
