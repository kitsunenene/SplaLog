"""ゲーム自身の文字で作る「字の辞書」OCR

名前の分かっているリザルト表の名前画像を1文字ずつに切り分けて辞書にし、
初めて見る名前を1文字ずつ辞書と照合して文字列として読む。
遊ぶほど辞書の字が増え、読める名前が増える。辞書にない字は「?」になる。
"""
from __future__ import annotations

import pickle
from collections import Counter
from pathlib import Path

import cv2
import numpy as np

from .vision import ROOT

from . import account

DICT_PATH = account.DIR / "library" / "glyphs.pkl"  # アカウントごとに覚える (両方のPCで書き換えても git でぶつからない)
SEED_PATH = ROOT / "library" / "glyphs.pkl"  # 新しいアカウントは、ここ (メインで覚えた字) から始める
# Sendou.ink のスキャナーが公開している名前の字のお手本 (sendou-ink/assets の scanner/v2/glyphs/scoreboard-names)
SENDOU_ATLAS = ROOT / "library" / "sendou" / "scoreboard-names"
SENDOU_SCALE, SENDOU_BASELINE = 0.96, 20  # こちらの名前画像に合わせる倍率と、行の中のベースラインの高さ
# (倍率は tools/ocrlab で測って決めた。0.95〜0.97 で安定、0.975 からは急に悪くなる)
NORM_H = 32  # 照合用に字の高さをそろえる
# ゲームの字体のフォントで、名札と同じ大きさ・画質に描いた字のお手本 (tools/font_glyphs.py で作る。フォント自体は配らない)
# これがあれば名前はこれだけで読む (遊んで覚えた字・Sendou の字は使わない)。名札419人で 395人正しい (覚えた字+Sendou は 361人)
FONT_GLYPHS_PATH = ROOT / "library" / "font_glyphs.pkl"
# 描き方: 4倍で描いて縮める。大きさ20、縦は0.95倍 (ゲームの字はフォントより少し平たい)、基準線は行の上から28.5px、
# ぼかし0.6。字が置かれる位置の端数で見え方が変わるので、横に 0.25px ずつずらした4通りを描く
FONT_SIZE, FONT_SY, FONT_BASE, FONT_BLUR, FONT_PHASES = 20, 0.95, 28.5, 0.6, 4
# これより自信のない字は「?」にする (間違った字を書くより「?」のほうが直しやすい)
MIN_SCORE = 0.91
# 1つの字の見本はこの枚数まで。多すぎても読みは良くならず、遅くなるだけ (2026-12 に 30枚→10枚にしても読みは同じだった)
MAX_PER_CHAR = 10

SMALL = set("ぁぃぅぇぉっゃゅょゎァィゥェォッャュョヮ")
# Switch のキーボードで名前に入力できる記号 (@ % \ ♡ ♥ ₽ ₩ は使えない)
NARROW = set("。、・.,'!:;|`\"ilI¡´′°¹²³‘’‚'")          # 幅がとても狭い
SYMBOLS = set("-!#$^&*()_~`=+{}|[]¥<>;:\"',.?/〜ヵヶ【】・※〃々仝〆"
              "¿¡…“”„«»←→↑↓⇒⇔˜¢€£ƒ¤•"
              "´×÷±∞√¬∀⊂⊃∴∵⌒µ№°′∂¹²³¼½¾♪♭♀♂○●◎□■◇◆△▲▽▼☆★©®™§¶†〒"
              "ΑΒΓΔΕΖΗΘΙΚΛΜΝΞΟΠΡΣΤΥΦΧΨΩαβγδεζηθικλμνξοπρστυφχψω")
NOT_ALLOWED = set("@%\♡♥₽₩")  # 名前に使えない


# 名前によく使う字。それ以外 (∂ § · ヵ ヶ ギリシャ文字など) は、似た形のよく使う字に負けるよう少し減点する
_HIRA = {chr(c) for c in range(0x3041, 0x3097)}
_KATA = {chr(c) for c in range(0x30A1, 0x30FB)} - set("ヵヶ")
COMMON = _HIRA | _KATA | set("ー〜～・。、!?_.-'()") | set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
RARE_PENALTY = 0.04
# ゲームの字体で形がまったく同じ字の組。前後の字がひらがなかカタカナかで決める
TWINS = {}
for _a, _b in [("べ", "ベ"), ("ぺ", "ペ"), ("へ", "ヘ"), ("ー", "一"), ("カ", "力"), ("ロ", "口"), ("ニ", "二"),
               ("エ", "工"), ("タ", "夕"), ("ト", "卜"), ("ハ", "八")]:
    TWINS[_a], TWINS[_b] = _b, _a
_KANJI_LOOKALIKE = set("一口力二工夕卜八")


def _script(c: str) -> str:
    return "h" if c in _HIRA else "k" if c in _KATA else "a" if c.isascii() else "x"


def fix_twins(text: str) -> str:
    """形が同じ字: 前後2字にひらがなが多ければひらがな、カタカナが多ければカタカナ。かなの間の漢字そっくりの字はかなにする"""
    out = list(text)
    for i, ch in enumerate(out):
        if ch not in TWINS:
            continue
        near = [_script(x) for x in out[max(0, i - 2):i] + out[i + 1:i + 3] if x not in TWINS and x != "?"]
        h, k = near.count("h"), near.count("k")
        alt = TWINS[ch]
        if (_script(alt) == "h" and h > k) or (_script(alt) == "k" and k > h):
            out[i] = alt
        elif ch in _KANJI_LOOKALIKE and (h or k):
            out[i] = alt
    return "".join(out)


# 「ー」(伸ばし棒) と「-」(ハイフン) などはゲームの字ではほぼ同じ形。前後の字で決める
DASHES = set("ー-－―‐一")


def is_wide(c: str) -> bool:
    return bool(c) and not c.isascii() and c not in DASHES and c != "?"


def fix_dashes(text: str) -> str:
    out = list(text)
    for i, c in enumerate(out):
        if c not in DASHES:
            continue
        prev = next((x for x in reversed(out[:i]) if x not in DASHES and x != "?"), "")
        nxt = next((x for x in out[i + 1:] if x not in DASHES and x != "?"), "")
        if is_wide(prev) or (not prev and is_wide(nxt)):
            out[i] = "ー"  # かな・漢字のあと → 伸ばし棒
        elif prev or nxt:
            out[i] = "-"   # 英数字のあと → ハイフン
    return "".join(out)


def text_mask(img: np.ndarray) -> np.ndarray:
    """白い文字 → True"""
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    return g > 120


# 文字の行の上端・下端 (リザルト表の名前欄の中での位置。固定にすると字の大きさの基準がそろう)
LINE = (8, 32)


def line_box(m: np.ndarray) -> tuple[int, int]:
    return LINE


def column_runs(m: np.ndarray) -> list[tuple[int, int]]:
    """縦に見て文字のある列のかたまり [(x0, x1), ...]"""
    cols = m.any(axis=0)
    runs, start = [], None
    for x, v in enumerate(list(cols) + [False]):
        if v and start is None:
            start = x
        elif not v and start is not None:
            if x - start >= 1:
                runs.append((start, x))
            start = None
    return runs


def expected_width(c: str, H: float) -> float:
    if c in NARROW:
        return 0.3 * H
    if c in SMALL:
        return 0.75 * H
    if c.isascii():  # 英数字と半角記号
        return 0.6 * H
    if c in SYMBOLS:
        return 0.7 * H
    return 0.95 * H


def glyph_image(gray: np.ndarray, x0: int, x1: int, top: int, bottom: int) -> np.ndarray:
    """1文字ぶんを、行の高さを基準に NORM_H の高さへ (縦位置・大きさの情報を残す)。濃淡のまま"""
    g = gray[top:bottom, x0:x1]
    scale = NORM_H / max(1, bottom - top)
    w = max(1, round((x1 - x0) * scale))
    return cv2.resize(g, (w, NORM_H), interpolation=cv2.INTER_AREA)


def glyph_score(a: np.ndarray, b: np.ndarray) -> float:
    """2つの字の似ている度合い (0〜1)。幅が違いすぎれば別の字"""
    wa, wb = a.shape[1], b.shape[1]
    if max(wa, wb) > 1.45 * min(wa, wb) + 3:
        return 0.0
    # 上下左右に少しずらしながら、明るさの平均を引いて比べる (濁点や細い線の違いに強い)。
    # 細い方も同じ幅まで黒で埋めて、はみ出した所も比べる (細い「.」が幅の広い「_」の中にはまって高い点になるのを防ぐ)
    w = max(wa, wb)
    pa = cv2.copyMakeBorder(a, 2, 2, 2, w - wa + 2, cv2.BORDER_CONSTANT, value=0).astype(np.float32)
    bb = cv2.copyMakeBorder(b, 0, 0, 0, w - wb, cv2.BORDER_CONSTANT, value=0).astype(np.float32)
    if np.std(bb) < 1e-3 or np.std(pa) < 1e-3:
        return 0.0
    return float(np.nan_to_num(cv2.matchTemplate(pa, bb, cv2.TM_CCOEFF_NORMED).max()))


def split_known(m: np.ndarray, text: str) -> list[tuple[int, int]] | None:
    """答えの分かっている名前を、文字数ぴったりに切り分ける (列のかたまりをくっつけて文字にする)"""
    runs = column_runs(m)
    N, M = len(text), len(runs)
    if M < N or N == 0:
        return None
    top, bottom = line_box(m)
    H = bottom - top
    INF = 1e18
    # dp[i][j]: 先頭 i 文字に列のかたまり j 個を使ったときの最小コスト
    dp = np.full((N + 1, M + 1), INF)
    back = np.zeros((N + 1, M + 1), int)
    dp[0][0] = 0
    for i in range(1, N + 1):
        e = expected_width(text[i - 1], H)
        for j in range(i, M + 1):
            for k in range(max(i - 1, j - 4), j):  # 1文字 = かたまり1〜4個
                if dp[i - 1][k] >= INF:
                    continue
                x0, x1 = runs[k][0], runs[j - 1][1]
                inner_gap = max((runs[t + 1][0] - runs[t][1]) for t in range(k, j - 1)) if j - k > 1 else 0
                cost = ((x1 - x0 - e) / H) ** 2 + 0.5 * (inner_gap / H) ** 2
                if dp[i - 1][k] + cost < dp[i][j]:
                    dp[i][j] = dp[i - 1][k] + cost
                    back[i][j] = k
    if dp[N][M] >= INF:
        return None
    spans, j = [], M
    for i in range(N, 0, -1):
        k = back[i][j]
        spans.append((runs[k][0], runs[j - 1][1]))
        j = k
    return spans[::-1]


_SENDOU_CACHE: list | None = None


def sendou_glyphs() -> list[tuple[str, np.ndarray]]:
    """Sendou.ink の字のお手本を、glyph_image と同じ形にして返す (ファイルがなければ空)"""
    global _SENDOU_CACHE
    if _SENDOU_CACHE is not None:
        return _SENDOU_CACHE
    import json
    out = []
    png, js = SENDOU_ATLAS.with_suffix(".png"), SENDOU_ATLAS.with_suffix(".json")
    if png.exists() and js.exists():
        atlas = cv2.imdecode(np.fromfile(str(png), np.uint8), cv2.IMREAD_GRAYSCALE)
        LT, LB = LINE
        LH = LB - LT
        for g in json.loads(js.read_text(encoding="utf-8"))["glyphs"]:
            a = atlas[g["y"]:g["y"] + g["h"], g["x"]:g["x"] + g["w"]]
            a = cv2.resize(a, None, fx=SENDOU_SCALE, fy=SENDOU_SCALE, interpolation=cv2.INTER_LINEAR)
            line = np.zeros((LH + 20, a.shape[1]), np.uint8)
            y0 = int(round(SENDOU_BASELINE - g["baseline"] * SENDOU_SCALE)) + 10
            ya, yb = max(0, y0), min(line.shape[0], y0 + a.shape[0])
            if yb <= ya:
                continue
            line[ya:yb] = a[ya - y0:yb - y0]
            line = line[10:10 + LH]
            cols = np.nonzero((line > 120).any(0))[0]
            if not len(cols):
                continue
            line = line[:, cols[0]:cols[-1] + 1]
            img = cv2.resize(line, (max(1, round(line.shape[1] * NORM_H / LH)), NORM_H), interpolation=cv2.INTER_AREA)
            out.append((g["char"].replace("I", "l"), img))
    _SENDOU_CACHE = out
    return out


def render_font_glyph(font, c: str, phase: int = 0) -> np.ndarray | None:
    """フォントで1字を、名札の切り抜き (高さ42) と同じ大きさ・画質に描いて、glyph_image と同じ形にする。
    font: PIL の ImageFont (大きさ FONT_SIZE*4)。phase: 横のずらし (1 = 0.25px)"""
    from PIL import Image, ImageDraw
    SS = 4
    k = round(FONT_SIZE * SS)
    W, H = 4 * k, round(42 * SS / FONT_SY)
    im = Image.new("L", (W, H), 0)
    # 縮めたあと基準線がちょうど FONT_BASE に来るように描く (半ピクセルの違いでも読みが落ちる)
    ImageDraw.Draw(im).text((k + phase, FONT_BASE * SS / FONT_SY), c, fill=255, font=font, anchor="ls")
    a = cv2.resize(np.array(im), (max(1, round(W / SS)), 42), interpolation=cv2.INTER_AREA)
    if FONT_BLUR:
        a = cv2.GaussianBlur(a, (0, 0), FONT_BLUR)
    cols = np.nonzero((a[LINE[0]:LINE[1]] > 120).any(0))[0]
    if not len(cols):
        return None
    return glyph_image(a, cols[0], cols[-1] + 1, *LINE)


_FONT_CACHE: list | None = None


def font_glyphs() -> list[tuple[str, np.ndarray]]:
    """フォントで描いた字のお手本 (ファイルがなければ空)"""
    global _FONT_CACHE
    if _FONT_CACHE is None:
        _FONT_CACHE = pickle.load(open(FONT_GLYPHS_PATH, "rb")) if FONT_GLYPHS_PATH.exists() else []
    return _FONT_CACHE


# 形がよく似ていて、全体で比べると取り違えやすい字の組。2つのお手本が違う所だけで比べ直す
# (う と ラ: 2画目の書き始めが、う は下から丸く、ラ はまっすぐ)
LOOKALIKE = {"う": "ラ", "ラ": "う"}


def _pick_lookalike(g: np.ndarray, a: str, b: str, glyphs: list) -> str:
    ta = next((t for c, t in glyphs if c == a), None)
    tb = next((t for c, t in glyphs if c == b), None)
    if ta is None or tb is None:
        return a
    w = max(ta.shape[1], tb.shape[1], g.shape[1])
    pad = lambda x, k=0: cv2.copyMakeBorder(x.astype(np.float32), k, k, k, w - x.shape[1] + k, cv2.BORDER_CONSTANT, value=0)
    ta, tb, gp = pad(ta), pad(tb), pad(g, 2)
    mask = cv2.dilate((np.abs(ta - tb) > 60).astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool)
    if mask.sum() < 5:
        return a

    def corr(t):
        best = -1.0
        for dy in range(5):
            for dx in range(5):
                x, y = gp[dy:dy + t.shape[0], dx:dx + t.shape[1]][mask], t[mask]
                x, y = x - x.mean(), y - y.mean()
                best = max(best, float((x * y).sum() / (np.linalg.norm(x) * np.linalg.norm(y) + 1e-6)))
        return best
    return a if corr(ta) >= corr(tb) else b


class GlyphDict:
    def __init__(self):
        self.glyphs: list[tuple[str, np.ndarray]] = []  # 遊んで覚えた字 (glyphs.pkl に保存)
        self.extra: list[tuple[str, np.ndarray]] = []   # フォントで描いた字 (なければ Sendou.ink の字)。保存しない
        self.use_learned = True  # 遊んで覚えた字も読むのに使うか (フォントの字があれば使わない)

    def add_name(self, img: np.ndarray, text: str) -> bool:
        if not self.use_learned:
            return False  # フォントの字で読むときは、もう字を覚えない
        text = text.replace(" ", "").replace("　", "")  # 空白は字ではない
        # このゲームの字体では大文字の I と小文字の l が同じ形 (縦棒だけ) なので、l として覚える
        text = text.replace("I", "l")
        m = text_mask(img)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
        spans = split_known(m, text)
        if spans is None:
            return False
        top, bottom = line_box(m)
        for c, (x0, x1) in zip(text, spans):
            g = glyph_image(gray, x0, x1, top, bottom)
            # 同じ字でそっくりなものは増やさない
            same = [t for ch, t in self.glyphs if ch == c]
            if len(same) >= MAX_PER_CHAR or any(glyph_score(g, t) > 0.97 for t in same):
                continue
            self.glyphs.append((c, g))
        return True

    def _templates(self) -> list:
        """お手本を、比べるときの形 (小数・真っ平らかどうか) にしておく (毎回作り直すと遅い)"""
        src = (self.glyphs if self.use_learned else []) + self.extra
        key = (len(src), id(self.glyphs), id(self.extra), self.use_learned)
        if getattr(self, "_tkey", None) != key:
            self._tlist = [(c, t, t.shape[1], t.astype(np.float32), bool(np.std(t.astype(np.float32)) < 1e-3)) for c, t in src]
            self._tkey = key
        return self._tlist

    def best(self, g: np.ndarray) -> tuple[str, float, float]:
        """→ (字, 字を決める点数, いちばん似たお手本の点数)。
        字を決める点数では、めったに使わない字を RARE_PENALTY だけ減点する
        (濁点だけ見直す・上位いくつかの平均で決める・両方向に比べる も試したが、良くならなかった)
        点数は glyph_score と同じ。読む字の側の下ごしらえを幅ごとに1回だけにして速くしてある"""
        best_c, best_s, raw = "?", 0.0, 0.0
        wa = g.shape[1]
        pads: dict = {}
        for c, t, wb, tf, tflat in self._templates():
            if max(wa, wb) > 1.45 * min(wa, wb) + 3:
                s = 0.0
            else:
                w = max(wa, wb)
                if w not in pads:
                    pa = cv2.copyMakeBorder(g, 2, 2, 2, w - wa + 2, cv2.BORDER_CONSTANT, value=0).astype(np.float32)
                    pads[w] = (pa, bool(np.std(pa) < 1e-3))
                pa, aflat = pads[w]
                if wb == w:
                    bb, bflat = tf, tflat
                else:
                    bb = cv2.copyMakeBorder(tf, 0, 0, 0, w - wb, cv2.BORDER_CONSTANT, value=0)
                    bflat = bool(np.std(bb) < 1e-3)
                if aflat or bflat:
                    s = 0.0
                else:
                    s = float(cv2.matchTemplate(pa, bb, cv2.TM_CCOEFF_NORMED).max())
                    if s != s:  # NaN
                        s = 0.0
            raw = max(raw, s)
            if c not in COMMON and c not in TWINS:
                s -= RARE_PENALTY
            if s > best_s:
                best_c, best_s = c, s
        return best_c, best_s, raw

    def read(self, img: np.ndarray, min_score: float = MIN_SCORE) -> tuple[str, float]:
        """名前を読む。戻り値: (文字列, いちばん自信のない字のスコア)"""
        m = text_mask(img)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
        runs = column_runs(m)
        if not runs or not ((self.use_learned and self.glyphs) or self.extra):
            return "", 0.0
        top, bottom = line_box(m)
        M = len(runs)
        INF = 1e18
        dp = [INF] * (M + 1)
        back: list = [None] * (M + 1)
        dp[0] = 0.0
        for j in range(1, M + 1):
            for k in range(max(0, j - 4), j):
                if dp[k] >= INF:
                    continue
                x0, x1 = runs[k][0], runs[j - 1][1]
                if x1 - x0 > 1.6 * (bottom - top) and j - k > 1:
                    continue  # 1文字にしては広すぎる (1つの塊だけなら、広くても1字として読む。でないと最後まで区切れない)
                g = glyph_image(gray, x0, x1, top, bottom)
                c, s, raw = self.best(g)
                # 区切り方は、めったに使わない字の減点を入れた点数で決める (「"」を「’」2つに分けない)。
                # 字を少なくまとめすぎないよう、1文字ごとに少しおまけ (0.05 だと分けすぎるので 0.02)
                cost = dp[k] + (1.0 - (s if self.extra and not self.use_learned else raw)) - 0.02
                if cost < dp[j]:
                    dp[j] = cost
                    back[j] = (k, c, s, g)
        out, scores, j = [], [], M
        while j > 0:
            k, c, s, g = back[j]
            if c in LOOKALIKE and s >= min_score:
                c = _pick_lookalike(g, c, LOOKALIKE[c], self.extra)
            out.append(c if s >= min_score else "?")
            scores.append(s)
            j = k
        return fix_dashes(fix_twins("".join(reversed(out)))), (min(scores) if scores else 0.0)

    def read_many(self, imgs: list, min_score: float = MIN_SCORE) -> str:
        """同じ名前を写した何枚かを読み、多数決する (たまたまの読み違いを減らす)"""
        texts = [self.read(im, min_score)[0] for im in imgs]
        texts = [t for t in texts if t]
        if not texts:
            return ""
        top, n = Counter(texts).most_common(1)[0]
        if n * 2 > len(texts):
            return top  # 過半数が同じ文字列
        # 字数がいちばん多く出たものの中で、1文字ずつ多数決 (「?」は他の字に負ける)
        L = Counter(len(t) for t in texts).most_common(1)[0][0]
        same = [t for t in texts if len(t) == L]
        out = []
        for i in range(L):
            c = Counter(t[i] for t in same if t[i] != "?").most_common()
            if not c:
                out.append("?")
            elif len(c) > 1 and c[0][1] == c[1][1]:
                out.append("?")  # 票が割れた字は分からないことにする
            else:
                out.append(c[0][0])
        return "".join(out)

    def save(self, path: Path = DICT_PATH):
        path.parent.mkdir(parents=True, exist_ok=True)
        pickle.dump(self.glyphs, open(path, "wb"))

    @classmethod
    def load(cls, path: Path = DICT_PATH) -> "GlyphDict":
        d = cls()
        if not path.exists() and path == DICT_PATH and SEED_PATH.exists():
            path = SEED_PATH
        if path.exists():
            d.glyphs = pickle.load(open(path, "rb"))
        d.extra = font_glyphs()
        if d.extra:
            d.use_learned = False
        else:
            d.extra = sendou_glyphs()
        return d
