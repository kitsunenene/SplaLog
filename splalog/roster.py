"""これまでに見たプレイヤー名の名簿と、読み間違いの補正 (Sendou.ink の name-roster に近い考え方)

同じ人と何試合も続けて当たることが多いので、1文字ずつ読んだ名前が「?」を含んだり 1〜2文字違ったりしたとき、
名簿の中にほぼ同じ名前がちょうど1つだけあれば、その名前に直す。
名簿には、ラベル付きの名前 (確実) と、「?」なしで読めた名前 (試合で見た回数つき) が入る。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .vision import ROOT

from . import account

ROSTER_PATH = account.DIR / "roster.json"  # アカウントごと (フレンドが違うので)
RECENT_SEC = 3 * 3600  # この時間内に見た名前は「さっきの試合にもいた人」として少し甘く比べる


def _norm(s: str) -> str:
    return s.replace(" ", "").replace("　", "").replace("I", "l")


def distance(text: str, cand: str) -> tuple[int, int] | None:
    """(違う字の数, 「?」の数)。字数が違えば None。「?」はどの字とも合う"""
    a, b = _norm(text), _norm(cand)
    if len(a) != len(b):
        return None
    diff = sum(1 for x, y in zip(a, b) if x != "?" and x != y)
    return diff, a.count("?")


def allowed_diff(n: int, recent: bool) -> int:
    if n <= 3:
        return 0
    if n <= 6:
        return 1
    return 2 if recent else 1


class Roster:
    def __init__(self, path: Path = ROSTER_PATH):
        self.path = path
        self.names: dict[str, dict] = {}
        if path.exists():
            try:
                self.names = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                self.names = {}

    def add_trusted(self, names):
        for n in names:
            e = self.names.setdefault(n, {"count": 0, "last": 0})
            e["trusted"] = True

    def seen(self, name: str, now: float | None = None):
        if not name or "?" in name:
            return
        e = self.names.setdefault(name, {"count": 0, "last": 0})
        e["count"] += 1
        e["last"] = now or time.time()

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.names, ensure_ascii=False, indent=0), encoding="utf-8")

    def snap(self, text: str, now: float | None = None) -> str:
        """読んだ名前を名簿の名前に直す。直せないときはそのまま返す"""
        if not text or text in self.names:
            return text
        now = now or time.time()
        n = len(_norm(text))
        best = []  # (違う字の数, -信頼度, 名前)
        for cand, e in self.names.items():
            d = distance(text, cand)
            if d is None:
                continue
            diff, q = d
            recent = now - e.get("last", 0) < RECENT_SEC
            if diff > allowed_diff(n, recent):
                continue
            if q and (n - q) < 0.6 * n:
                continue  # 読めた字が少なすぎる
            if not e.get("trusted") and e.get("count", 0) < 2 and not recent:
                continue  # 1回しか見ていない (読み間違いかもしれない) 名前には寄せない
            best.append((diff + 0.5 * q, cand))
        if not best:
            return text
        best.sort()
        if len(best) > 1 and best[1][0] - best[0][0] < 1:
            return text  # 同じくらい近い名前が2つ以上 → 決めない
        return best[0][1]


_ROSTER: Roster | None = None


def get_roster() -> Roster:
    global _ROSTER
    if _ROSTER is None:
        _ROSTER = Roster()
        # ラベル付きの名前は確実なので名簿に入れておく
        lib = account.lib_dir("scoreboard.name")
        if lib.exists():
            from .vision import dir_to_label
            _ROSTER.add_trusted(dir_to_label(p.name) for p in lib.iterdir() if p.is_dir())
    return _ROSTER
