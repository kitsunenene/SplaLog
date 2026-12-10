"""試合中の画面上のイカランプ (8人分のブキ) を読む

左の4つが自分のチーム、右の4つが相手チーム。
ランプの決まった位置に Sendou のブキの絵 (library/sendou/main-weapons) をカラーで重ね、
絵の部分の色の差 + 「絵で隠れていない所はチーム色のはず」の差がいちばん小さいブキを選ぶ。
  - ランプの列の大きさは、カウントの状況でチームごとに変わる (勝っている方が大きい)。
    試合開始直後は同点なので決まった大きさ (約87.4px) → 開始 START_SEC 秒のあいだに決まった大きさで読む
  - そこで決まらなかったランプだけ、そのあと大きさも探して読み続ける
  - 自信のある読み (1位と2位の差が GAP 以上) だけを数えて、ランプごとに多数決
  - ホコを持っている人のランプ (金色の魚) と、やられて×が付いたランプは読まない
試合が終わったら:
  - リザルト表で分からなかったブキを、そのチームのランプの読みで埋める
  - リザルト表が読めなかった (スキップした) ときは、ランプの読みでブキを記録する
位置はゲーム画面を 1920x1080 の基準配置 (capture.REF) にそろえた座標。
"""
from __future__ import annotations

import json
import threading
import time
from collections import Counter

import cv2
import numpy as np
from PIL import Image

from .vision import ROOT, imread
from .weaponsq import PARTNER, SCOPE_PAIRS
from .log import say

OFF = [371, 288, 205, 122]  # 時計 (x=960) からの距離
LX = [960 - o for o in OFF] + [960 + o for o in OFF[::-1]]
CY, HW = 92, 50
# 大きさ 1 倍のときの、ランプごとの絵の中心の横ずれ (録画4本の自動合わせと手合わせで確認)
DXL = [-0.5, 0.1, 1.8, 2.2, -2.2, -1.3, 0.0, 0.6]
DY = 0.3
SIZES = (87, 88)          # 1 倍のときの絵の大きさ (87.4)
HX, HY = 3, 4             # 決まった大きさで読むときに探すずれ (縦は録画ごとのずれ用)
FREE_SIZES = range(78, 99)
FREE_K = 30               # 大きさも探すとき、ほかの大きさでも比べる上位の数
TMPL_CACHE = 1200          # 覚えておく縮小した絵の数 (1つ 約0.1MB。決まった大きさの 174種×4 は入る)
TOP_K = 12                # 2段階で読むとき、細かく比べ直す上位の数
FREE_HX = 12
HALF = 66
GAP = 2.0                 # 1位と2位の差 (色の差の単位) がこれ以上の読みだけ数える
MIN_SCORE = -60.0         # 1位でもこれより合っていなければ数えない (×や別の絵。画質の悪い録画は -50 ぐらいでも正しい)
HOKO_SCORE = -30.0
# スコープの有る無しの組 (無印 → スコープ付き)。ランプは地がチームの色なので、黒いスコープが見えるかで決選投票する
SCOPED = dict(SCOPE_PAIRS)
DARK_V = 0.75   # 地の色の明るさのこれ未満を「暗い」とする
DARK_MIN = 0.15  # スコープの場所のうち暗い画素がこれ以上ならスコープ付き (録画で スコープ 0.2〜1.0 / 無印 0〜0.1)
SOFT_MIN = 5              # 開始直後の「差が小さい1位」を使うのに必要な回数
START_SEC = 10.0          # 試合開始 (試合の画面を最初に見た時刻) からこの秒数は決まった大きさで読む (録画4本で 330/330 正解)
SENDOU = ROOT / "library" / "sendou"


def _hue_dist(h, c):
    d = np.abs(h - c)
    return np.minimum(d, 180 - d)


def in_match(f) -> bool:
    """試合中の画面か (上の時計の黒い枠と白い数字があり、ランプが5つ以上光っている)"""
    box = cv2.cvtColor(f[68:118, 900:1020], cv2.COLOR_BGR2GRAY)
    dark, white = (box < 60).mean(), (box > 200).mean()
    if not (dark > 0.68 and 0.08 < white < 0.25):
        return False
    return sum(lamp_alive(f, i) for i in range(8)) >= 5


def lamp_alive(f, i) -> bool:
    """チーム色で光っている (やられて×が付いていない)"""
    cx = LX[i]
    core = cv2.cvtColor(f[CY - 20:CY + 30, cx - 25:cx + 25], cv2.COLOR_BGR2HSV)
    return (core[..., 1] > 110).mean() > 0.3


class LampReader:
    """Sendou の絵で、ランプのブキを読む"""

    def __init__(self):
        self.arts: dict[str, np.ndarray] = {}
        self._t: dict = {}
        self.reload()

    def reload(self):
        self.arts, self._t = {}, {}
        names = json.loads((SENDOU / "weapons_ja.json").read_text(encoding="utf-8"))
        for p in sorted((SENDOU / "main-weapons").iterdir()):
            k = "MAIN_" + p.stem
            if k not in names:
                continue
            try:
                rgba = np.array(Image.open(p).convert("RGBA"))
            except Exception:
                continue
            # 0〜255 の整数のまま持つ (小数にすると4倍の 174MB になる。使うときに小数にする)
            self.arts[names[k].replace("/", "／")] = cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGRA)
        h = imread(ROOT / "library" / "lamp_hoko.png")
        if h is not None:
            self.hoko_t = h[..., :3].astype(np.float32)
            m = (h[..., 3] > 127).astype(np.float32)
            self.hoko_w, self.hoko_n = np.dstack([m] * 3), float(m.sum())
        else:
            self.hoko_t = None

    def tmpl(self, label: str, S: int):
        """ブキの絵を S×S にしたもの (絵, 3色ぶんの形, 形, 形の画素数)。
        作るのは軽いが何度も使うので覚えておく。覚えすぎないよう TMPL_CACHE 個までにして、古いものから忘れる"""
        k = (label, S)
        got = self._t.get(k)
        if got is None:
            a = cv2.resize(self.arts[label].astype(np.float32), (S, S), interpolation=cv2.INTER_AREA)
            t = (a[..., :3] * (a[..., 3:] / 255)).astype(np.float32)
            w = (a[..., 3] > 100).astype(np.float32)
            got = (t, w, float(w.sum()))
            if len(self._t) >= TMPL_CACHE:
                for old in [x for x in self._t if x[0] != "scope"][:len(self._t) // 4]:
                    del self._t[old]
            self._t[k] = got
        t, w, n = got
        return t, cv2.merge([w, w, w]), w, n  # 3色ぶんの形は覚えずに毎回作る (覚えるとメモリーが 1.5倍)

    @staticmethod
    def region(f, i):
        """ランプ i のまわり (132x132) と、チーム色のランプの形 L、その差 E"""
        cx = int(round(LX[i] + DXL[i])); cy = int(round(CY + DY))
        x0, y0 = cx - HALF, cy - HALF
        reg = np.zeros((2 * HALF, 2 * HALF, 3), np.float32)
        src = f[max(0, y0):y0 + 2 * HALF, max(0, x0):x0 + 2 * HALF]
        reg[max(0, -y0):max(0, -y0) + src.shape[0], max(0, -x0):max(0, -x0) + src.shape[1]] = src
        hsv = cv2.cvtColor(reg.astype(np.uint8), cv2.COLOR_BGR2HSV).astype(np.int32)
        core = hsv[HALF - 20:HALF + 30, HALF - 25:HALF + 25]
        sat = core[..., 1] > 110
        if sat.sum() < 100:
            return None
        hue = int(np.median(core[..., 0][sat]))
        team = ((_hue_dist(hsv[..., 0], hue) < 14) & (hsv[..., 1] > 90)).astype(np.uint8)
        n, lab, st, _ = cv2.connectedComponentsWithStats(team)
        k = lab[HALF, HALF] if lab[HALF, HALF] else (int(np.argmax(st[1:, 4])) + 1 if n > 1 else 0)
        if k == 0:
            return None
        L = cv2.morphologyEx((lab == k).astype(np.uint8), cv2.MORPH_CLOSE, np.ones((25, 25), np.uint8)).astype(np.float32)
        col = np.median(reg[(L > 0) & (team > 0)], axis=0).astype(np.float32)
        E = ((reg - col) ** 2).sum(axis=2) * L
        return reg, L, E, float(E.sum()), float(L.sum())

    def _score(self, R, label, S, hx, hy) -> float:
        reg, L, E, sumL, nL = R
        t, w3, w, n = self.tmpl(label, S)
        ax, ay = HALF - S // 2 - hx, HALF - S // 2 - hy
        sub = (slice(ay, ay + S + 2 * hy), slice(ax, ax + S + 2 * hx))
        a = np.nan_to_num(cv2.matchTemplate(reg[sub], t, cv2.TM_SQDIFF, mask=w3), nan=1e18, posinf=1e18)
        b = cv2.matchTemplate(E[sub], w, cv2.TM_CCORR)
        o = cv2.matchTemplate(L[sub], w, cv2.TM_CCORR)
        cost = (a + (sumL - b)) / (3 * (n + (nL - o)))
        return -float(np.sqrt(max(float(cost.min()), 0.0)))

    def _place(self, R, label, S, hx, hy) -> tuple[float, int, int]:
        """_score と同じ比べ方で、絵がいちばん合う位置 (コスト, x, y)"""
        reg, L, E, sumL, nL = R
        t, w3, w, n = self.tmpl(label, S)
        ax, ay = HALF - S // 2 - hx, HALF - S // 2 - hy
        sub = (slice(ay, ay + S + 2 * hy), slice(ax, ax + S + 2 * hx))
        a = np.nan_to_num(cv2.matchTemplate(reg[sub], t, cv2.TM_SQDIFF, mask=w3), nan=1e18, posinf=1e18)
        b = cv2.matchTemplate(E[sub], w, cv2.TM_CCORR)
        o = cv2.matchTemplate(L[sub], w, cv2.TM_CCORR)
        cost = (a + (sumL - b)) / (3 * (n + (nL - o)))
        _, _, mn, _ = cv2.minMaxLoc(cost)
        return float(cost.min()), ax + mn[0], ay + mn[1]

    def _scope_mask(self, plain: str, scoped: str, S: int) -> np.ndarray:
        """スコープ付きの絵にだけある所 (= スコープ)。2枚の絵は1px ほどずれているので重ねてから引き、細い縁は消す"""
        k = ("scope", plain, scoped, S)
        if k not in self._t:
            wp, ws = self.tmpl(plain, S)[2], self.tmpl(scoped, S)[2]
            best = None
            for dy in range(-3, 4):
                for dx in range(-3, 4):
                    sh = np.roll(np.roll(wp, dy, 0), dx, 1)
                    d = int(((ws > 0) & (sh == 0)).sum())
                    if best is None or d < best[0]:
                        best = (d, sh)
            sh = cv2.dilate(best[1], np.ones((3, 3), np.uint8))
            D = ((ws > 0) & (sh == 0)).astype(np.uint8)
            self._t[k] = cv2.morphologyEx(D, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8)) > 0
        return self._t[k]

    def scope_pick(self, f, i, plain: str, scoped: str, free: bool = False) -> str | None:
        """スコープの有る無しの組の決選投票: スコープの場所に、チームの色よりはっきり暗い画素 (黒いスコープ) があるか"""
        R = self.region(f, i)
        if R is None:
            return None
        reg, L, E = R[0], R[1], R[2]
        best = min(self._place(R, scoped, S, FREE_HX if free else HX, HY) + (S,) for S in (FREE_SIZES if free else SIZES))
        _, x, y, S = best
        core = self._scope_mask(plain, scoped, S)
        ws = self.tmpl(scoped, S)[2]
        patch = reg[y:y + S, x:x + S]
        if patch.shape[:2] != (S, S):
            return None
        team = (L[y:y + S, x:x + S] > 0) & (ws == 0) & (E[y:y + S, x:x + S] < 900)
        if team.sum() < 20:
            return None
        vt = float(np.max(np.median(patch[team], axis=0)))  # チームの色の明るさ
        v = patch.max(axis=2)
        dark = 0.0
        for dy in range(-2, 3):  # ランプの絵は Sendou の絵と少しずれていることがある
            for dx in range(-2, 3):
                m = np.roll(np.roll(core, dy, 0), dx, 1)
                if m.any():
                    dark = max(dark, float((v[m] < DARK_V * vt).mean()))
        return scoped if dark >= DARK_MIN else plain

    def is_hoko(self, R) -> bool:
        if self.hoko_t is None:
            return False
        reg = R[0]; p = HALF - 60
        a = np.nan_to_num(cv2.matchTemplate(reg[p - HY:p + 120 + HY, p - HY:p + 120 + HY], self.hoko_t, cv2.TM_SQDIFF, mask=self.hoko_w), nan=1e18, posinf=1e18)
        return -float(np.sqrt(a.min() / (3 * self.hoko_n))) > HOKO_SCORE

    def read(self, f, i, free: bool = False) -> list[tuple[str, float]]:
        """ランプ i の読み (合う順)。読めないとき (チーム色が無い・ホコ) は []
        free=False: 決まった大きさ / free=True: 大きさも探す (列が大きく・小さくなっているとき)"""
        R = self.region(f, i)
        if R is None or self.is_hoko(R):
            return []
        labels = list(self.arts)
        if not free:
            # 2段階: まず1つの大きさで全部のブキと比べ、上位だけをほかの大きさでも比べる (使うのは上位3つだけ。半分ほどの手間)
            s1 = {l: self._score(R, l, SIZES[0], HX, HY) for l in labels}
            top = sorted(s1, key=lambda l: -s1[l])[:TOP_K]
            sc = {l: max([s1[l]] + [self._score(R, l, S, HX, HY) for S in SIZES[1:]]) for l in top}
        else:
            s0 = {l: self._score(R, l, 87, FREE_HX, HY) for l in labels}  # まず真ん中の大きさだけで全部
            near = sorted(s0, key=lambda l: -s0[l])[:FREE_K]
            s1 = {l: max(s0[l], *(self._score(R, l, S, FREE_HX, HY) for S in (81, 94))) for l in near}
            top = sorted(s1, key=lambda l: -s1[l])[:8]
            sc = {l: max(self._score(R, l, S, FREE_HX, HY) for S in FREE_SIZES) for l in top}
        return sorted(sc.items(), key=lambda kv: -kv[1])


class LampLog:
    """1試合ぶんのランプの読み (ランプごとに、自信のある読みの多数決)
    読むのに 1コマ 1秒ほどかかるので、画面の処理を止めないよう裏のスレッドで読む (読んでいる間に来たコマは順番待ちにする)"""

    def __init__(self, fresh: bool = True):
        # fresh: 開始の画面を見てから読み始めた (= 最初に見た試合の画面が本当の開始直後)。
        # 途中から見始めたときは、ランプの大きさがもう変わっているかもしれないので、はじめから大きさも探す
        self.fresh = fresh
        self.votes = [Counter() for _ in range(8)]
        # 開始 START_SEC 秒の、差が小さくても1位だった読み (デコと無印など、小さな印だけ違う組は差が付きにくい)
        self.soft = [Counter() for _ in range(8)]
        self.n = [0] * 8
        self.frames = 0
        self.last = 0.0
        self.t0: float | None = None
        self.seen_at = 0.0  # 試合の画面を最後に見た時刻
        self._busy = False
        self._queue: list = []  # まだ読んでいないコマ
        self._lock = threading.Lock()
        self.shot = None  # 編成が分かるコマ (読めたランプがいちばん多かったコマ)。リザルト表が無い試合のスクショ用
        self.shot_n = 0

    def decided(self, i) -> bool:
        if self.votes[i] and self.votes[i].most_common(1)[0][1] >= 2:
            return True
        # 開始直後に同じ1位が続いた (差は小さい) → あとの大きさの変わったランプより、こちらを信じる
        return not self.votes[i] and self.best(i) is not None

    def add(self, reader: LampReader, f, now: float, every: float = 1.0, late_every: float = 3.0, max_frames: int = 80):
        if self.frames >= max_frames:
            return
        late = not self.fresh or (self.t0 is not None and now - self.t0 > START_SEC)
        if late and all(self.decided(i) for i in range(8)):
            return
        # 開始 START_SEC 秒のコマは、読んでいる途中でも飛ばさずに取っておいて全部読む
        # (ランプの大きさが決まっているのはこの間だけ。PC が遅くても、あとからでも読めば同じ結果になる)
        if (late and self._busy) or now - self.last < (late_every if late else every):
            return
        self.last = now
        if not in_match(f):
            return
        self.seen_at = now
        if self.t0 is None:
            self.t0 = now
        self.frames += 1
        with self._lock:
            self._queue.append((f.copy(), late))
            if self._busy:
                return
            self._busy = True
        threading.Thread(target=self._run, args=(reader,), daemon=True).start()

    def _run(self, reader: LampReader):
        while True:
            with self._lock:
                if not self._queue:
                    self._busy = False
                    return
                f, late = self._queue.pop(0)
            self._read(reader, f, late)

    def _read(self, reader: LampReader, f, late: bool):
        got = 0
        try:
            for i in range(8):
                if late and self.decided(i):
                    continue
                if late and not lamp_alive(f, i):
                    continue  # やられて×が付いている (開始直後はまだ誰もやられていないので、色の暗いブキの絵でも読む)
                rk = reader.read(f, i, free=late)
                if len(rk) < 2 or rk[0][1] < MIN_SCORE:
                    continue
                if PARTNER.get(rk[0][0]) == rk[1][0]:
                    # スコープの有る無しの組が1位・2位 → スコープが見えるかで決める
                    plain, scoped = (rk[0][0], rk[1][0]) if rk[0][0] in SCOPED else (rk[1][0], rk[0][0])
                    if reader.scope_pick(f, i, plain, scoped, free=late) == rk[1][0]:
                        rk = [rk[1], rk[0]] + rk[2:]
                if not late:
                    with self._lock:
                        self.soft[i][rk[0][0]] += 1
                # スコープの有る無しの組 (リッター4K と 4Kスコープ など) はランプでは見分けにくいので、3位との差で自信を見る
                second = 2 if PARTNER.get(rk[0][0]) == rk[1][0] and len(rk) > 2 else 1
                if rk[0][1] - rk[second][1] < GAP:
                    continue
                with self._lock:
                    self.votes[i][rk[0][0]] += 1
                    self.n[i] += 1
                got += 1
            if got > self.shot_n:
                self.shot, self.shot_n = f, got
        except Exception as e:  # ランプの読み取りの失敗で記録を止めない
            say("注意", f"イカランプを読めませんでした: {e}")

    def wait(self, timeout: float = 3.0):
        """裏で読んでいる途中なら、終わるまで少し待つ (試合を確定する前に)"""
        end = time.time() + timeout
        while self._busy and time.time() < end:
            time.sleep(0.05)

    def avg(self, i) -> dict[str, float]:
        with self._lock:
            tot = sum(self.votes[i].values())
            return {k: v / tot for k, v in self.votes[i].items()} if tot else {}

    def best(self, i) -> str | None:
        with self._lock:
            if self.votes[i]:
                return self.votes[i].most_common(1)[0][0]
            # 自信のある読みが1つも無い → 開始直後のコマでいちばん多く1位だったもの (5回以上・ほかより多い)。
            # よく似たブキ (デコと無印・スコープの有る無し・色違い) を少し間違えることはあっても、空欄よりよい
            if self.soft[i]:
                top = self.soft[i].most_common(2)
                w, k = top[0]
                if k >= SOFT_MIN and (len(top) == 1 or k > top[1][1]):
                    return w
            return None

    def has(self, i) -> bool:
        """ランプ i のブキが分かっている (記録に使える)"""
        return self.best(i) is not None


ALLY = ["weapon", "weapon_ally1", "weapon_ally2", "weapon_ally3"]
ENEMY = ["weapon_enemy1", "weapon_enemy2", "weapon_enemy3", "weapon_enemy4"]


def resolve(match: dict, log: LampLog | None, self_weapon: str | None = None, usual: dict | None = None) -> list[str]:
    """試合の記録をランプの読みで補う。何をしたかのメモを返す
    self_weapon: さっきの試合の自分のブキ / usual: 自分が最近使ったブキの回数 (どの味方ランプが自分か分からないとき用)"""
    notes: list[str] = []
    if log is None or log.frames == 0:
        return notes
    log.wait()
    unread = [k for k in ALLY + ENEMY if match.get(k) == "?"]
    for keys, lamps, name in ((ALLY, range(0, 4), "味方"), (ENEMY, range(4, 8), "敵")):
        preds = [log.best(i) for i in lamps if log.has(i)]
        for k in keys:  # リザルト表で読めなかったブキは「?」で入っている → 空欄として、ランプの読みで埋める
            if match.get(k) == "?":
                match[k] = None
        have = [match.get(k) for k in keys]
        known = [w for w in have if w]
        if name == "味方" and known == [have[0]] and (have[0] in preds or len(preds) == 3):
            # 自分のブキだけ分かっている (リザルト中の自分の画面から) → ランプの残りの3つが味方
            # (自分のランプが読めず、読めたのが3つだけのときは、その3つが味方)
            fill = list(preds)
            if have[0] in fill:
                fill.remove(have[0])
            for k, w in zip(keys[1:], fill):
                match[k] = w
            notes.append(f"リザルト表が無いので、味方のブキは試合中にイカランプで読んだものにします: {', '.join(fill)} (自分の {have[0]} は自分の成績の画面から)")
            continue
        if not known:
            # リザルト表が読めなかった → ランプの読みで記録 (並びはランプの順)
            fill = list(preds)
            mine = None
            if name == "味方":
                if self_weapon and self_weapon in fill:
                    mine = self_weapon
                elif usual:  # さっきのブキが無い → 味方ランプの中で、自分がいちばんよく使っているブキ
                    cands = [w for w in fill if usual.get(w)]
                    if cands:
                        mine = max(cands, key=lambda w: usual[w])
                        notes.append(f"どのランプが自分か分からないので、よく使うブキから自分のブキを決めました: {mine} (最近 {usual[mine]} 回)")
            if mine:
                fill.remove(mine)
                match["weapon"] = mine
                targets = keys[1:]
            else:
                targets = keys[1:] if name == "味方" else keys
            for k, w in zip(targets, fill):
                match[k] = w
            notes.append(f"リザルト表が無いので、{name}のブキは試合中にイカランプで読んだものにします: {', '.join(fill)}")
            continue
        missing = [k for k, w in zip(keys, have) if not w]
        left = Counter(preds) - Counter(known)
        if missing and len(missing) == sum(left.values()) == 1:
            w = next(iter(left))
            match[missing[0]] = w
            notes.append(f"リザルト表で読めなかった{name}のブキ1つを、イカランプで読んだものにしました: {w}")
        if len(known) == 4:
            odd = [w for w in known if w not in preds]
            if odd and len(preds) == 4:
                notes.append(f"{name}のブキがリザルト表とイカランプで違います (リザルト表のほうを記録します): 表 {', '.join(known)} / ランプ {', '.join(preds)}")
    for k in unread:  # ランプでも埋まらなかった所は「?」に戻す (読めなかった印)
        if not match.get(k):
            match[k] = "?"
    return notes
