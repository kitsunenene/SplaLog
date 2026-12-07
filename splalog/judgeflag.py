"""ジャッジくんの旗で勝ち負けを読む

試合が終わると、塗りの地図の上に「自分のチーム」(左下) と「相手のチーム」(右下) が出て、
勝ったチームの側のネコ (左 = ジャッジくん / 右 = コジャッジくん) が旗を約3秒上げる。
旗の真ん中の白いイカのマークが、左半分にあれば WIN、右半分にあれば LOSE。

左上の WIN/LOSE の字をワイプなどで隠していても勝ち負けが分かるようにするためのもの。
旗の色は勝ったチームのインクの色で毎回違うので、白いマークの形だけを見る。

お手本: templates/team_label_self.png, team_label_enemy.png (チーム名の字),
        judge_flag_mark.png / judge_flag_mark_lose.png (勝ち・負けのときの旗のマーク)
誤判定を防ぐため: 地図の画面のときだけ探す・旗のある側と無い側の点数の差を見る・
マークのまわりが旗の布 (あざやかなインクの色) かを確かめる (ジャッジくんの白い毛などを旗と間違えない)・
tracker で3回続けて同じ側のときだけ決める
"""
from __future__ import annotations

import cv2
import numpy as np

from .vision import ROOT, imread

# チーム名の字 (x, y, w, h) と、探す範囲の広さ
LABEL_SELF = (165, 745, 260, 65)
LABEL_ENEMY = (1445, 745, 280, 65)
LABEL_PAD = 20
LABEL_MIN = 0.45  # 2つとも、これ以上なら「試合の終わりの地図の画面」 (地図の画面では 0.53〜1.0、ほかの画面では 0.3 くらいまで)
LABEL_ONE = 0.6  # 片方がワイプで隠れていても、もう片方がこれ以上なら地図の画面 (ほかの画面では片方だけでも 0.28 くらいまで)
# 旗を探す範囲 (y0, y1, x0, x1)。左 = 自分のチーム側 / 右 = 相手のチーム側
ZONE_SELF = (150, 780, 200, 960)
ZONE_ENEMY = (150, 780, 960, 1800)
FLAG_MIN = 0.87  # 旗のある側は 0.9〜1.0。旗の無い側も白い毛などで 0.8 近くまで上がる
FLAG_GAP = 0.12  # 2つの側の差がこれ以上のときだけ決める
SCALE = 0.5  # 速さのため、半分の大きさで比べる
CLOTH_MIN = 0.8  # マークのまわりのうち、あざやかな色 (旗の布) の割合がこれ以上


def _white(img: np.ndarray) -> np.ndarray:
    """白っぽい所 (明るく色の薄い画素) だけ"""
    h = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    m = ((h[..., 2] > 180) & (h[..., 1] < 80)).astype(np.float32)
    return cv2.GaussianBlur(m, (0, 0), 1.5)


def _grad(img: np.ndarray) -> np.ndarray:
    """字の縁の強さ (チームの色が毎回違っても、字の形で比べられる)"""
    g = cv2.GaussianBlur(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32), (0, 0), 1.0)
    return cv2.magnitude(cv2.Sobel(g, cv2.CV_32F, 1, 0), cv2.Sobel(g, cv2.CV_32F, 0, 1))


def _load(name: str) -> np.ndarray:
    img = imread(ROOT / "templates" / name)
    if img is None:
        raise FileNotFoundError(f"お手本画像がありません: templates/{name}")
    return img[:, :, :3]


class JudgeFlag:
    def __init__(self):
        self.lab_self = _grad(_load("team_label_self.png"))
        self.lab_enemy = _grad(_load("team_label_enemy.png"))
        # 旗は揺れるので、傾きと大きさを変えたお手本をいくつか作る
        self.marks = []
        for name in ("judge_flag_mark.png", "judge_flag_mark_lose.png"):
            mark = cv2.resize(_white(_load(name)), None, fx=SCALE, fy=SCALE, interpolation=cv2.INTER_AREA)
            h, w = mark.shape
            for ang in range(-40, 41, 8):
                for sc in (0.85, 1.0, 1.15):
                    M = cv2.getRotationMatrix2D((w / 2, h / 2), ang, sc)
                    S = int(max(h, w) * 1.3 * sc)
                    M[0, 2] += S / 2 - w / 2
                    M[1, 2] += S / 2 - h / 2
                    self.marks.append(cv2.warpAffine(mark, M, (S, S)))
        self.noise = None
        self.last_cloth: list[float] = []

    def _label(self, frame, roi, tpl) -> float:
        x, y, w, h = roi
        p = LABEL_PAD
        region = _grad(frame[max(0, y - p):y + h + p, max(0, x - p):x + w + p])
        return float(np.nan_to_num(cv2.matchTemplate(region, tpl, cv2.TM_CCOEFF_NORMED).max()))

    def is_map_screen(self, frame) -> bool:
        """試合の終わりの地図の画面 (「自分のチーム」「相手のチーム」が出ている)"""
        a = self._label(frame, LABEL_SELF, self.lab_self)
        b = self._label(frame, LABEL_ENEMY, self.lab_enemy)
        return min(a, b) >= LABEL_MIN or max(a, b) >= LABEL_ONE

    def _zone(self, wm, sat, zone) -> float:
        """その範囲でいちばん旗のマークらしい所の点数。まわりが旗の布でなければ 0"""
        y0, y1, x0, x1 = [int(v * SCALE) for v in zone]
        region = wm[y0:y1, x0:x1]
        best, at, tpl = -1.0, (0, 0), None
        for t in self.marks:
            _, v, _, loc = cv2.minMaxLoc(cv2.matchTemplate(region, t, cv2.TM_CCOEFF_NORMED))
            v = float(np.nan_to_num(v))
            if v > best:
                best, at, tpl = v, loc, t
        x, y = at
        h, w = tpl.shape
        # マークのすぐ外側 (幅 4px) = 旗の布のはずの所
        body = (tpl > 0.3).astype(np.uint8)
        ring = (cv2.dilate(body, np.ones((9, 9), np.uint8)) > 0) & (tpl < 0.1)
        cloth = sat[y0 + y:y0 + y + h, x0 + x:x0 + x + w]
        frac = float(cloth[ring].mean()) if cloth.shape == ring.shape and ring.any() else 0.0
        self.last_cloth.append(frac)
        return best if frac >= CLOTH_MIN else 0.0

    def scores(self, frame) -> tuple[float, float]:
        """(自分のチーム側, 相手のチーム側) の旗のマークらしさ"""
        small = cv2.resize(frame, None, fx=SCALE, fy=SCALE, interpolation=cv2.INTER_AREA)
        wm = _white(small)
        if self.noise is None or self.noise.shape != wm.shape:
            # 真っ黒・真っ白な所で点数が 1 になってしまうのを防ぐ、ごく弱いざらつき
            self.noise = np.random.default_rng(0).normal(0, 0.02, wm.shape).astype(np.float32)
        wm = wm + self.noise
        self.last_cloth = []  # 確かめ用: 各側のマークのまわりの旗の布らしさ
        hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
        sat = ((hsv[..., 1] > 90) & (hsv[..., 2] > 70)).astype(np.float32)  # あざやかな色 (インク)
        return self._zone(wm, sat, ZONE_SELF), self._zone(wm, sat, ZONE_ENEMY)

    def read(self, frame) -> str | None:
        """地図の画面で旗が見えていれば "WIN" / "LOSE"。分からなければ None"""
        if not self.is_map_screen(frame):
            return None
        s, e = self.scores(frame)
        if s >= FLAG_MIN and s - e >= FLAG_GAP:
            return "WIN"
        if e >= FLAG_MIN and e - s >= FLAG_GAP:
            return "LOSE"
        return None
