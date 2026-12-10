"""画像処理の基本部品: 前処理・切り出し・テンプレート照合・ラベル辞書・数字読み取り"""
from __future__ import annotations

import re
import time
from pathlib import Path

MAX_UNKNOWN = 300  # 読めなかった絵の見本は、種類ごとにこの枚数まで保存する


import cv2
import numpy as np

# OpenCV は何も指定しないと CPU のコアを全部使う。ランプ・名前を比べる瞬間に何コアも一気に取り、
# 配信 (OBS) の音が途切れる。2つまでにしても読む速さは変わらない (12/01 の配信の録画で測った)
CV_THREADS = 2
cv2.setNumThreads(CV_THREADS)

ROOT = Path(__file__).resolve().parent.parent


def preprocess(img: np.ndarray, mode: str = "gray") -> np.ndarray:
    """照合前の前処理。
    gray : グレースケール (デフォルト)
    white: 白い文字だけ残す (背景がゲーム画面で変わる場所向け)
    color: そのまま
    """
    if mode == "color":
        return img
    if mode == "desat" and img.ndim == 3:
        # インクの色の部分 (鮮やかな色) を一定の明るさにして、色を無視して形だけ比べる。右下のバッジも無視
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        g[hsv[..., 1] > 90] = 140
        h, w = g.shape
        g[int(h * 0.62):, int(w * 0.62):] = 0
        return g
    if mode == "mask" and img.ndim == 3:
        # 白い文字の形だけ (明るく色の薄い画素)。背景が動く場所の文字向け
        mn, mx = img.min(axis=2).astype(int), img.max(axis=2).astype(int)
        m = ((mn > 215) & (mx - mn < 45)).astype(np.uint8) * 255
        return cv2.GaussianBlur(m, (3, 3), 0)
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    if mode == "white":
        _, b = cv2.threshold(gray, 200, 255, cv2.THRESH_BINARY)
        return b
    return gray


def crop(frame: np.ndarray, roi, pad: int = 0) -> np.ndarray:
    x, y, w, h = [int(v) for v in roi]
    H, W = frame.shape[:2]
    x0, y0 = max(0, x - pad), max(0, y - pad)
    x1, y1 = min(W, x + w + pad), min(H, y + h + pad)
    return frame[y0:y1, x0:x1]


def match_score(region: np.ndarray, template: np.ndarray) -> float:
    """region の中で template が一番合う位置のスコア (-1〜1)"""
    if region.shape[0] < template.shape[0] or region.shape[1] < template.shape[1]:
        region = cv2.resize(region, (max(region.shape[1], template.shape[1]),
                                     max(region.shape[0], template.shape[0])))
    if np.std(template) < 1e-3:  # 真っ平らなテンプレートは比較できない
        return float(1.0 - np.mean(cv2.absdiff(region[:template.shape[0], :template.shape[1]], template)) / 255.0)
    res = cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED)
    return float(np.nan_to_num(res.max(), nan=0.0))


def imread(path) -> np.ndarray | None:
    # 日本語パス対応の読み込み
    data = np.fromfile(str(path), dtype=np.uint8)
    if data.size == 0:
        return None
    return cv2.imdecode(data, cv2.IMREAD_UNCHANGED)


def imwrite(path, img) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    ok, buf = cv2.imencode(path.suffix or ".png", img)
    if ok:
        buf.tofile(str(path))


class SceneDetector:
    """画面の決まった位置にお手本画像が出ているかで「今どの画面か」を判定"""

    def __init__(self, name: str, spec: dict):
        self.name = name
        self.roi = spec["roi"]
        self.pre = spec.get("pre", "gray")
        self.threshold = float(spec.get("threshold", 0.75))
        self.pad = int(spec.get("search_pad", 16))
        # 少しぼかしてから比べる (録画の解像度・画質の違いに強くなる)
        self.blur = float(spec.get("blur", 1.0))
        # "template": 1枚 / "templates": {"WIN": ..., "LOSE": ...} のように複数 (どれに一致したかも分かる)
        paths = spec.get("templates") or {"": spec["template"]}
        self.templates: dict[str, np.ndarray] = {}
        for label, path in paths.items():
            tpl = imread(ROOT / path)
            if tpl is None:
                raise FileNotFoundError(f"お手本画像がありません: {path}")
            if tpl.ndim == 3 and tpl.shape[2] == 4:
                tpl = cv2.cvtColor(tpl, cv2.COLOR_BGRA2BGR)
            t = preprocess(tpl, self.pre) if tpl.ndim == 3 else tpl
            self.templates[label] = cv2.GaussianBlur(t, (0, 0), self.blur) if self.blur else t
        # "also": [{roi, template, ...}, ...] 別の場所のお手本も全部出ているときだけ、その画面とみなす
        # (リザルト表は「WIN!」の札と「LOSE...」の札の両方。片方だけ一瞬似ても誤検出しない)
        self.also = [SceneDetector(f"{name}+{i}", s) for i, s in enumerate(spec.get("also", []))]

    def best(self, frame: np.ndarray) -> tuple[str, float]:
        region = preprocess(crop(frame, self.roi, self.pad), self.pre)
        if self.blur:
            region = cv2.GaussianBlur(region, (0, 0), self.blur)
        return max(((lb, match_score(region, t)) for lb, t in self.templates.items()), key=lambda x: x[1])

    def score(self, frame: np.ndarray) -> float:
        return self.best(frame)[1]

    def detect(self, frame: np.ndarray) -> bool:
        return self.score(frame) >= self.threshold and all(a.detect(frame) for a in self.also)


def dir_stamp(d) -> tuple:
    """お手本フォルダの「印」: フォルダと、その中のラベルごとのフォルダの更新時刻。
    ファイルを足す・消す・移すと変わるので、変わったときだけ読み直せばよい (中の画像を全部読むより ずっと速い)"""
    out = []
    try:
        out.append(("", d.stat().st_mtime_ns))
        for sub in d.iterdir():
            if sub.is_dir():
                out.append((sub.name, sub.stat().st_mtime_ns))
    except OSError:
        pass
    return tuple(sorted(out))


_BAD = set('<>:"/\|?*%')


def label_to_dir(label: str) -> str:
    """ラベル → フォルダ名。Windowsで使えない文字は %XX に置き換える (末尾の . と空白も)"""
    out = "".join(f"%{ord(c):02X}" if c in _BAD else c for c in label)
    while out and out[-1] in ". ":
        out = out[:-1] + f"%{ord(out[-1]):02X}"
    return out


def dir_to_label(name: str) -> str:
    from urllib.parse import unquote
    return unquote(name)


class LabelLibrary:
    """「この見た目 = このラベル」を覚えておく辞書。
    library/<key>/<label>/*.png にお手本、知らない見た目は unknown/<key>/ に保存して後でラベル付けする。
    ブキアイコン・ルール名・ステージ名・WIN/LOSE などすべてこれで判定する。
    """

    def __init__(self, key: str, pre: str = "gray", threshold: float = 0.88, icon: bool = False):
        self.icon = icon  # True: アイコン用の比べ方 (大きさを揃えて比べる)
        self.key = key
        self.pre = pre
        self.threshold = threshold
        from . import account
        self.lib_dir = account.lib_dir(key)  # 人の名前のお手本はアカウントごと、ほかは共通
        self.unk_dir = account.unk_dir(key)
        self.samples: list[tuple[str, np.ndarray]] = []
        self.unknown: list[np.ndarray] = []
        self.reload()

    def reload_if_changed(self):
        if dir_stamp(self.lib_dir) != self._stamp:
            self.reload()

    def reload(self):
        self._stamp = dir_stamp(self.lib_dir)
        self.samples.clear()
        if self.lib_dir.exists():
            for p in sorted(self.lib_dir.glob("*/*.png")):
                img = imread(p)
                if img is not None:
                    self.samples.append((dir_to_label(p.parent.name), self._norm(img)))
        self.unknown = []
        if self.unk_dir.exists():
            for p in self.unk_dir.glob("*.png"):
                img = imread(p)
                if img is not None:
                    self.unknown.append(self._norm(img))

    def _norm(self, img):
        if img.ndim == 3 and img.shape[2] == 4:
            img = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
        if self.icon:
            return icon_norm(img)
        if img.ndim == 2 and self.pre == "color":
            img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
        return preprocess(img, self.pre) if img.ndim == 3 else img

    def classify(self, frame: np.ndarray, roi, pad: int = 4) -> tuple[str | None, float]:
        region = preprocess(crop(frame, roi, pad), self.pre)
        best_label, best = None, -1.0
        for label, tpl in self.samples:
            s = match_score(region, tpl)
            if s > best:
                best_label, best = label, s
        if best >= self.threshold:
            return best_label, best
        self._save_unknown(crop(frame, roi))
        return None, best

    def classify_image(self, img: np.ndarray) -> tuple[str | None, float]:
        """文字だけ切り出した画像 (長さが変わる名前など) を照合"""
        g = self._norm(img)
        best_label, best = None, -1.0
        cmp = icon_score if self.icon else tight_score
        for label, tpl in self.samples:
            s = cmp(g, tpl)
            if s > best:
                best_label, best = label, s
        if best >= self.threshold:
            return best_label, best
        self._save_unknown(img, tight=True)
        return None, best

    def _save_unknown(self, img, tight: bool = False):
        g = self._norm(img)
        if len(self.unknown) >= MAX_UNKNOWN:
            return  # 見本がたまりすぎると、見比べるだけで読みが遅くなる。ラベルを付けて減らせばまた保存する
        for u in self.unknown:
            if self.icon:
                s = icon_score(g, u)
            else:
                s = tight_score(g, u) if tight else (match_score(g, u) if u.shape == g.shape else 0)
            if s >= max(0.95, self.threshold):
                return  # 同じものは1枚だけ保存
        self.unknown.append(g)
        imwrite(self.unk_dir / f"{int(time.time() * 1000)}_{len(self.unknown)}.png", img)


def tight_score(a: np.ndarray, b: np.ndarray) -> float:
    """ぴったり切り出した2枚の一致度。大きさが違いすぎれば別物"""
    ha, wa = a.shape[:2]
    hb, wb = b.shape[:2]
    if abs(ha - hb) > 6 or abs(wa - wb) > max(6, 0.1 * wb):
        return 0.0
    # 数pxのずれを許して比べる (切り出し位置が毎回少し違うため)
    fill = int(np.median(a))
    big = cv2.copyMakeBorder(a, 6, 6, 6, 6, cv2.BORDER_CONSTANT, value=(fill, fill, fill) if a.ndim == 3 else fill)
    core = b[2:min(hb, ha + 8) - 2, 2:min(wb, wa + 8) - 2]
    if core.size == 0 or np.std(core) < 1e-3:
        return 0.0
    return float(np.nan_to_num(cv2.matchTemplate(big, core, cv2.TM_CCOEFF_NORMED).max()))


def _longest_run(row: np.ndarray) -> int:
    """True が途切れずに続く一番長い長さ"""
    if not row.any():
        return 0
    d = np.diff(np.concatenate([[0], row.astype(np.int8), [0]]))
    starts, ends = np.nonzero(d == 1)[0], np.nonzero(d == -1)[0]
    return int((ends - starts).max())


def white_mask(img: np.ndarray, thr: int = 170, dark_bg: bool = True) -> np.ndarray:
    """白っぽい (明るくて色の薄い) 画素だけ。背景の写真や枠線を除く"""
    if img.ndim == 3:
        mn, mx = img.min(axis=2).astype(int), img.max(axis=2).astype(int)
        m = (mn > thr) & (mx - mn < 60)
    else:
        m = img > thr
    # 文字は黒い帯の上にある → 暗い画素が少ない列 (背景の写真など) を先に除く
    if dark_bg:
        g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
        m[:, (g < 60).mean(axis=0) < 0.35] = False
        # 横に長く途切れずに続く線 (枠の縁) は文字ではないので消す
        for y in range(m.shape[0]):
            if _longest_run(m[y]) > 0.3 * m.shape[1]:
                m[y] = False
    # 高さ2px以下の細い線も消す
    m = cv2.morphologyEx(m.astype(np.uint8), cv2.MORPH_OPEN, np.ones((3, 1), np.uint8)) > 0
    if not dark_bg:
        return m
    # 上下の縁の線を除く: 白い画素が一番多い「行のかたまり」だけ残す (黒い帯の上の1行の文字用)
    has = m.any(axis=1)
    runs, start = [], None
    for y, v in enumerate(list(has) + [False]):
        if v and start is None:
            start = y
        elif not v and start is not None:
            runs.append((start, y))
            start = None
    if len(runs) > 1:
        y0, y1 = max(runs, key=lambda r: m[r[0]:r[1]].sum())
        m[:y0] = False
        m[y1:] = False
    return m


def split_white(img: np.ndarray, gap: int = 20, thr: int = 170, pad: int = 2, dark_bg: bool = True) -> list[np.ndarray]:
    """白い文字を、横方向の隙間(gap px以上)で区切って、それぞれぴったり切り出す。
    gap を大きくすれば「文字全体をぴったり1つ」として切り出せる"""
    m = white_mask(img, thr, dark_bg)
    cols = np.nonzero(m.any(axis=0))[0]
    if len(cols) == 0:
        return []
    groups, start, prev = [], cols[0], cols[0]
    for c in cols[1:]:
        if c - prev > gap:
            groups.append((start, prev))
            start = c
        prev = c
    groups.append((start, prev))
    H, W = img.shape[:2]
    boxes = []
    for x0, x1 in groups:
        rows = np.nonzero(m[:, x0:x1 + 1].any(axis=1))[0]
        boxes.append((x0, x1, rows[0], rows[-1]))
    max_h = max(y1 - y0 for _, _, y0, y1 in boxes) + 1
    out = []
    for x0, x1, y0, y1 in boxes:
        if x1 - x0 < 3 or (y1 - y0 + 1) < 0.5 * max_h:
            continue  # 点や線などのゴミ
        out.append(img[max(0, y0 - pad):min(H, y1 + pad + 1), max(0, x0 - pad):min(W, x1 + pad + 1)])
    return out


OCR_THREADS = 2  # 数字の読み取りに使うスレッドの数


class NumberReader:
    """数字の読み取り (RapidOCR: pip だけで入る軽量OCR)"""

    _engine = None

    @classmethod
    def engine(cls):
        if cls._engine is None:
            from rapidocr_onnxruntime import RapidOCR
            from rapidocr_onnxruntime.utils import infer_engine
            make = infer_engine.OrtInferSession._init_sess_opts

            def quiet(config):
                # そのままだと読むたびに CPU を全部使い、読み終わっても空回りし続ける
                # (配信中の OBS の音がブツブツ途切れる)。少しのスレッドで、空回りさせずに読む
                opt = make(config)
                opt.intra_op_num_threads = OCR_THREADS
                opt.inter_op_num_threads = 1
                opt.add_session_config_entry("session.intra_op.allow_spinning", "0")
                opt.add_session_config_entry("session.inter_op.allow_spinning", "0")
                return opt

            infer_engine.OrtInferSession._init_sess_opts = staticmethod(quiet)
            cls._engine = RapidOCR()
        return cls._engine

    @classmethod
    def read_text(cls, img: np.ndarray, pre: str = "gray") -> str:
        g = preprocess(img, pre if pre != "color" else "gray")
        # 文字の部分だけをぴったり切り出し、白地に黒文字・高さ48pxにそろえる
        # (余白が多いとOCRが「0」を読めないことがある)
        _, b = cv2.threshold(g, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        if b.mean() > 127:  # 文字のほうが面積が小さいはず
            b = 255 - b
        # 数字より背の低いもの (「x」記号・アイコンの切れ端・点) を消す
        n, lab, stats, _ = cv2.connectedComponentsWithStats(b)
        if n > 1:
            max_h = stats[1:, cv2.CC_STAT_HEIGHT].max()
            keep = np.zeros(n, bool)
            keep[1:] = stats[1:, cv2.CC_STAT_HEIGHT] >= 0.7 * max_h
            b = np.where(keep[lab], 255, 0).astype(np.uint8)
        ys, xs = np.nonzero(b)
        if len(ys) == 0:
            return ""
        b = 255 - b[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
        scale = 48 / b.shape[0]
        b = cv2.resize(b, (max(1, int(b.shape[1] * scale)), 48), interpolation=cv2.INTER_AREA)
        b = cv2.copyMakeBorder(b, 12, 12, 24, 24, cv2.BORDER_CONSTANT, value=255)
        result, _ = cls.engine()(cv2.cvtColor(b, cv2.COLOR_GRAY2BGR), use_det=False, use_cls=False, use_rec=True)
        if not result:
            return ""
        return "".join(str(r[0]) for r in result)

    @staticmethod
    def parse(text: str, mode: str = "int"):
        # OCRがよく間違える文字を数字に寄せる
        t = text.translate(str.maketrans({"O": "0", "o": "0", "D": "0", "I": "1", "l": "1",
                                          "|": "1", "S": "5", "B": "8", "Z": "2", ",": "", ".": "."}))
        nums = re.findall(r"\d+(?:\.\d+)?", t)
        if mode == "pair":  # 例 "12(3)" → (12, 3)
            a = nums[0] if len(nums) > 0 else None
            b = nums[1] if len(nums) > 1 else None
            return (_num(a), _num(b))
        if mode == "tenth":  # Xパワー: いつも小数1桁 (1946.8)。小数点は読めたり読めなかったりするので数字だけで判断
            digits = "".join(re.findall(r"\d", t))
            if len(digits) < 4 or len(digits) > 5:
                return None
            v = int(digits) / 10
            return v if 300 <= v <= 5000 else None
        if mode == "last2":  # 画面上いつも2桁 (x00〜x99)。「x」を1と読んでも下2桁なら正しい
            digits = "".join(nums)
            return int(digits[-2:]) if digits else None
        return _num(nums[0]) if nums else None


def _num(s):
    if s is None:
        return None
    return float(s) if "." in s else int(s)


def trim_icon(img: np.ndarray, thr: int = 60, pad: int = 1) -> np.ndarray | None:
    """暗い背景の上のアイコンだけをぴったり切り出す。左端に触れているもの (隣の顔アイコン) は除く"""
    m = (img.max(axis=2) > thr).astype(np.uint8)
    n, lab, stats, _ = cv2.connectedComponentsWithStats(m)
    keep = np.zeros(n, bool)
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if area < 4 or x <= 1:
            continue
        if h <= 2 and (y <= 1 or y + h >= img.shape[0] - 1):
            continue  # 上下の端の薄い横線 (表の区切り線など) はアイコンではない
        keep[i] = True
    mm = keep[lab]
    ys, xs = np.nonzero(mm)
    if len(xs) < 20:
        return None
    H, W = img.shape[:2]
    return img[max(0, ys.min() - pad):min(H, ys.max() + pad + 1), max(0, xs.min() - pad):min(W, xs.max() + pad + 1)]


ICON_SIZE = (48, 36)


def icon_norm(img: np.ndarray) -> np.ndarray:
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    g = cv2.resize(g.astype(np.float32), ICON_SIZE, interpolation=cv2.INTER_AREA)
    return cv2.GaussianBlur(g, (0, 0), 1.0)


def icon_score(a: np.ndarray, b: np.ndarray) -> float:
    """アイコン同士の一致度。大きさを揃え、少しぼかし、2pxずらしながら比べる"""
    pa = cv2.copyMakeBorder(a, 2, 2, 2, 2, cv2.BORDER_CONSTANT, value=0)
    return float(np.nan_to_num(cv2.matchTemplate(pa, b, cv2.TM_CCOEFF_NORMED).max()))
