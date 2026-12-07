"""リザルト表のブキを「決まった四角」で読む

ゲームはブキの絵 (Sendou.ink の絵と同じもの、黒い部分も含めた正方形) を、各行の決まった場所に
53x53px で描いている。明るい所だけを切り抜くと、スパイガジェットの傘のような暗い部分が消えるので、
四角をそのまま切り抜いて、同じ大きさのお手本と比べる。

お手本: library/scoreboard.weapon_sq/<ブキ>/*.png (53x53)
  - sendou_*.png: Sendou.ink の絵を 53x53 に縮めたもの (どのブキにも1枚ある → 初めて見るブキも読める)
  - それ以外: 録画のリザルト表から切り抜いたもの
読めなかった四角は unknown/scoreboard.weapon_sq/ に保存する。
"""
from __future__ import annotations

import time

MAX_UNKNOWN = 300  # 読めなかった絵の見本は、種類ごとにこの枚数まで保存する


import cv2
import numpy as np

from .vision import ROOT, dir_to_label, imread, imwrite

SIZE = 53
TOP_K = 6  # Sendou の絵で上位何ブキまで、録画のお手本でも比べるか

# スコープの有無だけが違う組。点数が僅差になりやすいので、2つの絵が違う場所 (スコープ) だけで比べ直す
SCOPE_PAIRS = [
    ("リッター4K", "4Kスコープ"),
    ("リッター4Kカスタム", "4Kスコープカスタム"),
    ("スプラチャージャー", "スプラスコープ"),
    ("スプラチャージャーコラボ", "スプラスコープコラボ"),
    ("スプラチャージャーFRST", "スプラスコープFRST"),
]
PARTNER = {a: b for a, b in SCOPE_PAIRS} | {b: a for a, b in SCOPE_PAIRS}
# スコープが付く場所 (x0, x1, y0, y1)。53px の絵ではスコープは黒っぽく背景と見分けにくいので、Sendou の絵の差では場所が出ない。
# この四角だけを、録画から切り抜いたお手本の平均と比べる (リッター4K の組: 見本36枚で 27 → 34枚正しい)。
# カスタムもスコープの位置は同じ
SCOPE_BOX = {frozenset(("リッター4K", "4Kスコープ")): (20, 38, 14, 24),
             frozenset(("リッター4Kカスタム", "4Kスコープカスタム")): (20, 38, 14, 24),
             # スプラスコープは銃身の上 (真ん中より右) に小さな出っぱりがある。コラボ・FRST も同じ形
             frozenset(("スプラチャージャー", "スプラスコープ")): (20, 38, 13, 23),
             frozenset(("スプラチャージャーコラボ", "スプラスコープコラボ")): (20, 38, 13, 23),
             frozenset(("スプラチャージャーFRST", "スプラスコープFRST")): (20, 38, 13, 23)}


def _gray(img: np.ndarray) -> np.ndarray:
    if img.ndim == 3:
        img = cv2.cvtColor(img[:, :, :3], cv2.COLOR_BGR2GRAY)
    return img.astype(np.float32)


class SquareIconLibrary:
    def __init__(self, key: str = "scoreboard.weapon_sq", threshold: float = 0.8, gap: float = 0.02):
        self.key = key
        self.threshold = threshold  # これより低ければ「?」 (空の行・知らない絵)
        self.gap = gap  # 1位と2位のブキの差がこれより小さければ「?」 (スコープの組は除く)
        from . import account
        self.lib_dir = account.lib_dir(key)
        self.unk_dir = account.unk_dir(key)
        self.samples: list[tuple[str, np.ndarray]] = []
        self.sendou: dict[str, np.ndarray] = {}
        self.files: list[str] = []  # お手本のファイル名 (samples と同じ並び)
        self.unknown: list[np.ndarray] = []
        self.reload()

    def reload_if_changed(self):
        from .vision import dir_stamp
        if dir_stamp(self.lib_dir) != self._stamp:
            self.reload()

    def reload(self):
        from .vision import dir_stamp
        self._stamp = dir_stamp(self.lib_dir)
        self.samples, self.sendou, self.files = [], {}, []
        for p in sorted(self.lib_dir.glob("*/*.png")):
            im = imread(p)
            if im is None:
                continue
            g = _gray(im)
            if g.shape != (SIZE, SIZE):
                g = cv2.resize(g, (SIZE, SIZE), interpolation=cv2.INTER_AREA)
            lab = dir_to_label(p.parent.name)
            self.samples.append((lab, g))
            self.files.append(p.name)
            if p.name.startswith("sendou"):
                self.sendou[lab] = g
        # スコープの組: 録画から切り抜いたお手本の平均 (2枚以上あるとき)
        self.real_mean = {}
        for pair in SCOPE_BOX:
            for lab in pair:
                real = [g for (l, g), f in zip(self.samples, self.files) if l == lab and not f.startswith("sendou")]
                if len(real) >= 2:
                    self.real_mean[lab] = np.mean(real, 0)
        self.unknown = []
        if self.unk_dir.exists():
            for p in self.unk_dir.glob("*.png"):
                im = imread(p)
                if im is not None and im.shape[:2] == (SIZE, SIZE):
                    self.unknown.append(_gray(im))

    def scores(self, region: np.ndarray) -> dict[str, tuple[float, tuple[int, int]]]:
        """ブキごとのいちばん良い点数と、その位置 (region の中の四角の左上)"""
        g = _gray(region)
        out: dict[str, tuple[float, tuple[int, int]]] = {}
        if g.shape[0] < SIZE or g.shape[1] < SIZE:
            return out
        # 速さのため: まず Sendou の絵 (1ブキ1枚) で比べ、上位のブキだけ録画のお手本でも比べる
        for lab, t in self.sendou.items():
            _, v, _, loc = cv2.minMaxLoc(cv2.matchTemplate(g, t, cv2.TM_CCOEFF_NORMED))
            out[lab] = (float(np.nan_to_num(v)), loc)
        top = {lab for lab, _ in sorted(out.items(), key=lambda kv: -kv[1][0])[:TOP_K]}
        top |= {PARTNER[lab] for lab in list(top) if lab in PARTNER}
        has_sendou = set(self.sendou)
        for lab, t in self.samples:
            if lab in has_sendou and lab not in top:
                continue
            if t is self.sendou.get(lab):
                continue
            _, v, _, loc = cv2.minMaxLoc(cv2.matchTemplate(g, t, cv2.TM_CCOEFF_NORMED))
            v = float(np.nan_to_num(v))
            if v > out.get(lab, (-1.0, (0, 0)))[0]:
                out[lab] = (v, loc)
        return out

    def _scope_pick(self, square: np.ndarray, a: str, b: str) -> str:
        """スコープの組: スコープの場所が決めてあれば、そこだけを録画のお手本の平均と比べる。
        なければ Sendou の2枚の絵がはっきり違う場所だけで比べる"""
        box = SCOPE_BOX.get(frozenset((a, b)))
        if box and a in self.real_mean and b in self.real_mean and square.shape == (SIZE, SIZE):
            x0, x1, y0, y1 = box

            def score(m):  # ±1px のずれは許す
                best = -1.0
                for dy in (-1, 0, 1):
                    for dx in (-1, 0, 1):
                        x = np.roll(np.roll(square, dy, 0), dx, 1)[y0:y1, x0:x1].ravel()
                        y = m[y0:y1, x0:x1].ravel()
                        x, y = x - x.mean(), y - y.mean()
                        best = max(best, float((x * y).sum() / (np.linalg.norm(x) * np.linalg.norm(y) + 1e-6)))
                return best
            return a if score(self.real_mean[a]) >= score(self.real_mean[b]) else b
        ta, tb = self.sendou.get(a), self.sendou.get(b)
        if ta is None or tb is None:
            return a
        mask = cv2.dilate((np.abs(ta - tb) > 40).astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool)
        if mask.sum() < 5:
            return a

        def corr(t):
            x, y = square[mask], t[mask]
            x, y = x - x.mean(), y - y.mean()
            return float((x * y).sum() / (np.linalg.norm(x) * np.linalg.norm(y) + 1e-6))
        return a if corr(ta) >= corr(tb) else b

    def classify_region(self, region: np.ndarray) -> tuple[str | None, float]:
        """region: 四角が入っている少し広い範囲 (左右に±20px, 上下に±3px)"""
        sc = self.scores(region)
        if not sc:
            return None, 0.0
        ranked = sorted(sc.items(), key=lambda kv: -kv[1][0])
        (l1, (v1, loc)), (l2, (v2, _)) = ranked[0], ranked[1] if len(ranked) > 1 else ("", (-1.0, (0, 0)))
        x, y = loc
        square = region[y:y + SIZE, x:x + SIZE]
        if v1 < self.threshold:
            if v1 > 0.5:  # 空の行 (3人対3人など) は保存しない
                self._save_unknown(square)
            return None, v1
        if PARTNER.get(l1) == l2:
            return self._scope_pick(_gray(square), l1, l2), v1
        if v1 - v2 < self.gap:
            self._save_unknown(square)
            return None, v1
        return l1, v1

    def _save_unknown(self, square: np.ndarray):
        import os
        if os.environ.get("SPLALOG_NO_LEARN") or square.shape[:2] != (SIZE, SIZE):
            return
        g = _gray(square)
        if len(self.unknown) >= MAX_UNKNOWN:
            return  # 見本がたまりすぎると、見比べるだけで読みが遅くなる。ラベルを付けて減らせばまた保存する
        for u in self.unknown:
            if float(cv2.matchTemplate(g, u, cv2.TM_CCOEFF_NORMED).max()) >= 0.95:
                return  # 同じものは1枚だけ保存
        self.unknown.append(g)
        self.unk_dir.mkdir(parents=True, exist_ok=True)
        imwrite(self.unk_dir / f"{int(time.time() * 1000)}_{len(self.unknown)}.png", square)
