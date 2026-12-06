"""チームメンバーの名前の読み間違いを、試合を書き込む前に直す

  例 (タグが いかぞく、メンバーに いかすけ・たこみ がいるとき)
  ?いかぞく.いかすけ / いかぞンく_いかすけ → いかぞく_いかすけ,   たこ → たこみ

config.yaml の team: で設定する (メンバーとタグ)。メンバーにほぼ同じ名前だけを直し、別の人は変えない。
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher

NAME_KEYS = ["name", "name_ally1", "name_ally2", "name_ally3",
             "name_enemy1", "name_enemy2", "name_enemy3", "name_enemy4"]
_SPLIT = re.compile(r"^(.*?)[_.ー\-]+\.?(.+)$")


class TeamFixer:
    def __init__(self, cfg: dict | None):
        cfg = cfg or {}
        self.members = [str(m) for m in cfg.get("members", [])]
        self.tag = str(cfg.get("tag", ""))
        self.other_tags = [str(t) for t in cfg.get("other_tags", [])]

    def _tag_like(self, tag: str) -> bool:
        """読み間違えたタグ (ぜんンぽう / ぜぽぽう / んんう など) も「チームのタグ」とみなす"""
        if not self.tag or not tag or len(tag) > len(self.tag) + 2:
            return False
        if SequenceMatcher(None, self.tag, tag).ratio() >= 0.5:
            return True
        return any(ch in tag for ch in self.tag[-2:])  # 最後の2文字 (ぽう) のどちらかが残っていれば

    def fix(self, name: str) -> str:
        if not name or not self.members:
            return name
        raw = name.lstrip("?*").strip()
        m = _SPLIT.match(raw)
        tag, body = (m.group(1), m.group(2)) if m else ("", raw)
        best = max(self.members, key=lambda x: SequenceMatcher(None, x, body).ratio())
        if body != best:
            close = SequenceMatcher(None, best, body).ratio() >= 0.75 and abs(len(body) - len(best)) <= 1
            if not close:
                return name  # メンバーではない
        if tag == "":
            return best
        for t in self.other_tags:
            if SequenceMatcher(None, t, tag).ratio() >= 0.5:
                return f"{t}_{best}"
        if self._tag_like(tag):
            return f"{self.tag}_{best}"
        return name

    def apply(self, row: dict, now: float | None = None) -> list[str]:
        """row の名前を直す。直した内容の説明を返す"""
        notes = []
        for k in NAME_KEYS:
            v = row.get(k)
            if isinstance(v, str):
                new = self.fix(v)
                if new != v:
                    row[k] = new
                    notes.append(f"{v} → {new}")
        notes += self._enemies(row, now)
        return notes

    def _enemies(self, row: dict, now: float | None) -> list[str]:
        """プラベの相手の名前: 3時間以内に見た名前とほぼ同じなら、いちばん確かな書き方にそろえる"""
        if row.get("mode") != "プライベートマッチ":
            return []
        import time
        now = time.time() if now is None else now
        recent = getattr(self, "recent", [])
        self.recent = recent = [(t, n) for t, n in recent if now - t < 3 * 3600]
        keys = [k for k in NAME_KEYS if k.startswith("name_enemy")]
        counts: dict[str, int] = {}
        for _, n in recent:
            counts[n] = counts.get(n, 0) + 1
        for k in keys:
            if isinstance(row.get(k), str):
                counts[row[k]] = counts.get(row[k], 0) + 1
        m = unify_names(counts)
        notes = []
        for k in keys:
            v = row.get(k)
            if isinstance(v, str):
                recent.append((now, v))
                if v in m:
                    row[k] = m[v]
                    notes.append(f"{v} → {m[v]}")
        return notes


# ---- 相手の名前: 同じ日に何回も見た名前の読み間違いを、いちばん確かな書き方にそろえる ----
_JUNK_HEAD = "?*´ιン"  # 名前の頭に紛れ込みやすい字 (読み間違い)


def _core(s: str) -> str:
    """比べるための形: 頭のゴミ・区切りの違い (. と _ 、〜 と ～)・濁点・紛れ込んだ「ン」をならす (「?」は残す)"""
    import unicodedata
    s = s.lstrip("?*´").replace("～", "〜").replace(".", "_")
    if s[:2] in ("ιぃ", "ンぃ"):
        s = "い" + s[2:]
    elif s[:1] in ("ι", "ン") and len(s) > 2:
        s = s[1:]
    s = unicodedata.normalize("NFD", s)
    s = "".join(c for c in s if c not in "゙゚")  # か/が・は/ば/ぱ は読み間違えやすい
    return s.replace("ン", "").replace("ぃ", "い")


def _same(a: str, b: str) -> bool:
    ca, cb = _core(a), _core(b)
    if ca == cb:
        return True
    if len(ca) == len(cb) and all(x == y or "?" in (x, y) for x, y in zip(ca, cb)):
        return sum(x == y for x, y in zip(ca, cb)) >= 2  # 「?」の字以外が同じ (つく? と つくし)
    pa, pb = ca.replace("?", ""), cb.replace("?", "")
    short, long_ = sorted((pa, pb), key=len)
    if len(short) >= 3 and len(long_) - len(short) == 1 and (long_.endswith(short) or long_.startswith(short)):
        return True  # 1字読み落とした (るひま と はるひま)
    if min(len(pa), len(pb)) <= 3 or abs(len(pa) - len(pb)) > 1:
        return False  # 短い名前はここまでの決まりでだけ同じ人とみなす
    return SequenceMatcher(None, pa, pb).ratio() >= 0.8


def _quality(name: str, count: int) -> tuple:
    return ("?" not in name,                    # 「?」(自信のない字) がない
            name[:1] not in _JUNK_HEAD,          # 頭にゴミがない
            -(name.count("ン") + name.count("ι")),  # 紛れ込みやすい「ン」「ι」が少ない
            "." not in name,                     # いかぞく_ と いかぞく. なら _ のほう
            count,                               # たくさん見た書き方
            "～" not in name)


def unify_names(counts: dict[str, int]) -> dict[str, str]:
    """{名前: 見た回数} → {読み間違いの名前: そろえた名前} (変わる名前だけ)"""
    names = sorted((n for n in counts if n and len(_core(n).replace("?", "")) >= 1), key=lambda n: -counts[n])
    groups: list[list[str]] = []
    for n in names:
        for g in groups:
            if any(_same(n, x) for x in g):
                g.append(n)
                break
        else:
            groups.append([n])
    out = {}
    for g in groups:
        best = max(g, key=lambda n: _quality(n, counts[n]))
        best = best.lstrip("?*´")
        if best[:2] in ("ιぃ", "ンぃ"):
            best = "い" + best[2:]
        for n in g:
            if n != best:
                out[n] = best
    return out
