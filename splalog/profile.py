"""profile.json (画面のどこに何があるか) の読み書きと、画面からの項目読み取り

profile.json の形:
{
  "scenes": {
    "<画面名>": {
      "detect": {"roi": [x,y,w,h], "template": "templates/<画面名>.png", "threshold": 0.75, "pre": "gray"},
      "starts_match": false,      # この画面が出たら新しい試合の始まり
      "save_screenshot": false,   # この画面のスクショを保存
      "fields": {"<項目名>": {"kind": "label"|"number", "roi": [...], "pre": "gray",
                               "choices": "rule", "parse": "int"|"pair", "names": ["kill","assist"]}},
      "rows": {                    # リザルト表(8人分)用。自分の行だけ読む
        "ys": [y1,...,y8],
        "self_probe": {"roi": [x,0,w,h], "color": [b,g,r]},
        "columns": {"<項目名>": {"kind": ..., "roi": [x,dy,w,h], ...}}
      }
    }
  }
}
"""
from __future__ import annotations

import json
import os
from collections import Counter
from pathlib import Path

import cv2
import numpy as np

from .vision import ROOT, LabelLibrary, NumberReader, SceneDetector, crop, split_white, trim_icon

PROFILE_PATH = ROOT / "profile.json"


def load_profile() -> dict:
    alt = os.environ.get("SPLALOG_PROFILE")  # 別の設定で読みたいとき (例: 画面に配信の飾りが重なった動画)
    if alt:
        return json.loads(Path(alt).read_text(encoding="utf-8"))
    if PROFILE_PATH.exists():
        return json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
    return {"scenes": {}}


def save_profile(p: dict) -> None:
    PROFILE_PATH.write_text(json.dumps(p, ensure_ascii=False, indent=2), encoding="utf-8")



def _mtime(p):
    try:
        return p.stat().st_mtime_ns
    except OSError:
        return None

class SceneReader:
    def __init__(self, name: str, spec: dict, me: str | None = None):
        self.name = name
        self.me = me  # 自分のプレイヤー名 (ラベル名)。メンバー表から自分を除くのに使う
        self.spec = spec
        self.detector = SceneDetector(name, spec["detect"])
        # "variants": 同じ画面の別の形 (例: 表彰が無いときの自分の成績の画面は、成績の行が下にずれる)。
        # [{"detect": {...}, "shift": {"dy": 111, "fields": [...]}}]。ふつうの形で見つからないときに試す
        self.variants = [(SceneDetector(name, v["detect"]), v.get("shift") or {}) for v in spec.get("variants", [])]
        # "after": ["judge", ...], "after_sec": 20 → その画面を見てから after_sec 秒の間だけ、別の形を探す
        self.variant_windows = [(v.get("after") or [], float(v.get("after_sec", 0))) for v in spec.get("variants", [])]
        if self.variants:
            self.detector = _AnyDetector(self.detector, self.variants)
        self.starts_match = bool(spec.get("starts_match"))
        self.save_screenshot = bool(spec.get("save_screenshot"))
        self.fields = spec.get("fields", {})
        self.rows = spec.get("rows")
        # 画面が出始めは演出で動いていることがあるので、最初の数フレームは読まない
        self.settle_frames = int(spec.get("settle_frames", 0))
        # "requires" がある画面 (成績・リザルト表・XP) は、映っている間は1回だけ読む (いったん消えてからまた出たら、また読む)。
        # 中身 ({"scene": "judge", ...}) は今は使っていない
        self.requires = spec.get("requires")
        self._libs: dict[str, LabelLibrary] = {}

    def lib(self, field: str, fspec: dict) -> LabelLibrary:
        # 複数の項目で同じ辞書を共有できる。"library_scene" があれば別の画面の辞書を使う (自分だけのリザルト → リザルト表の辞書)
        key = fspec.get("library") or f"{self.spec.get('library_scene', self.name)}.{field}"
        if key not in self._libs:
            self._libs[key] = LabelLibrary(key, fspec.get("pre", "gray"), float(fspec.get("threshold", 0.88)),
                                           icon=bool(fspec.get("trim")))
        return self._libs[key]

    def square_lib(self, fspec: dict):
        from .weaponsq import SquareIconLibrary
        key = fspec.get("library", "scoreboard.weapon_sq")
        if key not in self._libs:
            self._libs[key] = SquareIconLibrary(key, float(fspec.get("threshold", 0.8)))
        return self._libs[key]

    def warm_up(self):
        """お手本の辞書・数字の読み取りを先に読み込んでおく (起動直後に裏で呼ぶ)。
        初めてのリザルト表で辞書をディスクから読むと、録画を読みながらだと十数秒止まることがあったため"""
        specs = list(self.fields.items()) + list((self.rows or {}).get("columns", {}).items())
        for field, fspec in specs:
            if fspec.get("kind") == "label":
                if fspec.get("square"):
                    self.square_lib(fspec)
                else:
                    self.lib(field, fspec)
            elif fspec.get("kind") == "number":
                NumberReader.engine()

    def reload_libraries(self):
        """ラベル付けで増えたお手本を使えるようにする。中身が変わった辞書だけ読み直す"""
        for lib in self._libs.values():
            lib.reload_if_changed()
        if hasattr(self, "_glyphs") and _mtime(self._glyphs_path) != self._glyphs_at:
            del self._glyphs  # 字の辞書も、ほかで書き換えられていたら次に使うとき読み直す

    def _read_field(self, frame, field: str, fspec: dict, roi) -> dict:
        kind = fspec["kind"]
        if kind == "label" and fspec.get("tight"):
            # 白文字だけをぴったり切り出して照合 (プレイヤー名など長さが変わるもの)
            segs = split_white(crop(frame, roi), gap=10_000, thr=fspec.get("white", 170),
                               dark_bg=fspec.get("dark_bg", True))
            if not segs:
                return {field: None}
            label, _ = self.lib(field, fspec).classify_image(segs[0])
            if label is None:
                # 文字の右に背景の明るい所がくっついて読めないことがある (イベントマッチなど)
                # → 隙間で区切った最初のかたまりだけで照合し直す
                segs = split_white(crop(frame, roi), gap=8, thr=fspec.get("white", 170),
                                   dark_bg=fspec.get("dark_bg", True))
                if segs:
                    label, _ = self.lib(field, fspec).classify_image(segs[0])
            return {field: label}
        if kind == "label" and fspec.get("square"):
            # 決まった四角 (53x53) をそのまま切り抜いて照合 (暗い部分も含めて比べる。roi は四角より少し広い探す範囲)
            region = crop(frame, roi)
            size = fspec["square"] if not isinstance(fspec["square"], bool) else 53
            if size != 53:  # お手本は 53x53。画面ごとの四角の大きさに合わせて縮める
                region = cv2.resize(region, (round(region.shape[1] * 53 / size), round(region.shape[0] * 53 / size)),
                                    interpolation=cv2.INTER_AREA)
            label, _ = self.square_lib(fspec).classify_region(region)
            return {field: label}
        if kind == "label" and fspec.get("trim"):
            # アイコンだけを切り出して照合 (位置が数pxずれても大丈夫)
            icon = trim_icon(crop(frame, roi))
            if icon is None:
                return {field: None}
            label, _ = self.lib(field, fspec).classify_image(icon)
            return {field: label}
        if kind == "label":
            label, _ = self.lib(field, fspec).classify(frame, roi)
            return {field: label}
        if kind == "label_split":
            # 「ガチアサリ  コンブトラック」のように隙間で区切られた白文字を複数項目に分ける
            segs = split_white(crop(frame, roi), gap=fspec.get("gap", 20), thr=fspec.get("white", 170),
                               dark_bg=fspec.get("dark_bg", True))
            out = {}
            for i, name in enumerate(fspec["names"]):
                out[name] = self.lib(name, fspec).classify_image(segs[i])[0] if i < len(segs) else None
            return out
        if kind == "members":
            # 試合開始画面の名札: 左 = 自分のチーム, 右 = 相手チーム
            one = {**fspec, "kind": "label"}
            left = [self._read_field(frame, field, one, r)[field] or "?" for r in fspec["left"]]
            right = [self._read_field(frame, field, one, r)[field] or "?" for r in fspec["right"]]
            return team_slots(field_out(fspec, "name"), left, right, self.me)
        text = NumberReader.read_text(crop(frame, roi), fspec.get("pre", "gray"))
        parsed = NumberReader.parse(text, fspec.get("parse", "int"))
        if fspec.get("parse") == "pair":
            names = fspec.get("names", [field, field + "_2"])
            return dict(zip(names, parsed))
        return {field: parsed}

    def self_row(self, frame) -> int | None:
        probe = self.rows.get("self_probe") if self.rows else None
        if not probe or "color" not in probe:
            return None
        target = np.array(probe["color"], dtype=float)
        best, best_d = None, 1e9
        for i, y in enumerate(self.rows["ys"]):
            x, dy, w, h = probe["roi"]
            patch = crop(frame, [x, y + dy, w, h])
            if patch.size == 0:
                continue
            d = float(np.linalg.norm(patch.reshape(-1, 3).mean(axis=0) - target))
            if d < best_d:
                best, best_d = i, d
        if best_d > float(probe.get("max_dist", 80)):
            return None  # どの行にも目印がない
        return best

    def read(self, frame) -> dict:
        out: dict = {}
        if self.spec["detect"].get("label_as"):
            # どのお手本に一致したか (WIN / LOSE) をそのまま項目にする
            out[self.spec["detect"]["label_as"]] = self.detector.best(frame)[0]
        shift = self.detector.shift(frame) if self.variants else {}
        moved = set(shift.get("fields", []))
        for field, fspec in self.fields.items():
            roi = fspec.get("roi")
            if field in moved and roi:
                roi = [roi[0] + shift.get("dx", 0), roi[1] + shift.get("dy", 0), roi[2], roi[3]]
            out.update(self._read_field(frame, field, fspec, roi))
        if self.rows:
            idx = self.self_row(frame)
            if idx is not None:
                out["_self_row"] = idx
                y = self.rows["ys"][idx]
                ys = self.rows["ys"]
                half = len(ys) // 2
                for field, fspec in self.rows.get("columns", {}).items():
                    x, dy, w, h = fspec["roi"]
                    if not fspec.get("all_rows"):
                        out.update(self._read_field(frame, field, fspec, [x, y + dy, w, h]))
                        continue
                    # 全員分読む → 自分 / 味方1〜3 / 敵1〜4 の列に分ける (上半分と下半分がチーム、並びは表の順)
                    vals = [self._read_field(frame, field, fspec, [x, ry + dy, w, h]).get(field) for ry in ys]
                    vals = ["?" if v is None else v for v in vals]
                    mine = list(range(0, half) if idx < half else range(half, len(ys)))
                    slots = [(field, idx)]
                    slots += [(f"{field}_ally{i}", r) for i, r in enumerate([r for r in mine if r != idx], 1)]
                    slots += [(f"{field}_enemy{i}", r) for i, r in enumerate([r for r in range(len(ys)) if r not in mine], 1)]
                    for key, r in slots:
                        out[key] = vals[r]
                    if fspec.get("glyph_ocr"):
                        out["_slots_" + field] = tuple(slots)  # あとで1文字ずつ読む/字を覚えるのに使う
        return out


    def post_read(self, frames, values: dict) -> None:
        """画面を読み終えたあと1回だけ: 知らない名前を1文字ずつ読み (何フレームかで多数決)、
        知っている名前から字を覚える"""
        if not isinstance(frames, (list, tuple)):
            frames = [frames]
        frame = frames[-1]
        if not self.rows:
            return
        from .glyphocr import GlyphDict
        for field, fspec in self.rows.get("columns", {}).items():
            slots = values.get("_slots_" + field)
            if not fspec.get("glyph_ocr") or not slots:
                continue
            if not hasattr(self, "_glyphs"):
                from .glyphocr import DICT_PATH
                self._glyphs_path = DICT_PATH
                self._glyphs = GlyphDict.load()
                self._glyphs_at = _mtime(DICT_PATH)
            gd = self._glyphs
            from .roster import get_roster
            roster = get_roster()
            x, dy, w, h = fspec["roi"]
            learned = False
            for key, r in slots:
                y = self.rows["ys"][r]
                img = crop(frame, [x, y + dy, w, h])
                name = values.get(key)
                if name and "?" not in str(name):
                    learned |= gd.add_name(img, name)
                else:
                    text = gd.read_many([crop(f, [x, y + dy, w, h]) for f in frames])
                    if text:
                        values[key] = roster.snap(text)  # 前に見た名前とほぼ同じならその名前に直す。自信のない字は「?」
            if os.environ.get("SPLALOG_NO_LEARN"):
                continue  # まとめて解析するとき (同時に何本も動かす) は辞書・名簿に書き込まない
            if learned:
                gd.save()
                self._glyphs_at = _mtime(self._glyphs_path)  # 自分で書いた分は読み直さなくてよい
            for key, _ in slots:
                roster.seen(values.get(key))
            roster.save()


class _AnyDetector:
    """ふつうの形と、別の形 (variants) のどれかが出ていれば、その画面とみなす"""

    def __init__(self, main: SceneDetector, variants: list):
        self.main, self.variants = main, variants
        self.on = [True] * len(variants)  # 別の形を探してよいか (見張りが、時間で入れたり切ったりする)

    def __getattr__(self, k):  # roi・threshold など (calibrate.py が見る) は、ふつうの形のもの
        return getattr(self.main, k)

    def _alts(self):
        return [(d, sh) for (d, sh), on in zip(self.variants, self.on) if on]

    def detect(self, frame) -> bool:
        return self.main.detect(frame) or any(d.detect(frame) for d, _ in self._alts())

    def score(self, frame) -> float:
        return max([self.main.score(frame)] + [d.score(frame) for d, _ in self._alts()])

    def best(self, frame):
        return self.main.best(frame)

    def shift(self, frame) -> dict:
        """このコマが別の形なら、そのずれ。ふつうの形なら {}"""
        if self.main.detect(frame):
            return {}
        for d, sh in self._alts():
            if d.detect(frame):
                return sh
        return {}


def field_out(fspec: dict, default: str) -> str:
    return fspec.get("as", default)


def team_slots(field: str, left: list, right: list, me) -> dict:
    """試合開始画面の名札 (左=自分のチーム) → 自分 / 味方1〜3 / 敵1〜4"""
    mine = set(me if isinstance(me, list) else [me]) if me else set()
    left = list(left)
    self_name = None
    for n in left:
        if n in mine:
            self_name = n
            break
    if self_name is None and left.count("?") == 1:
        self_name = "?"  # 知らない名札が1枚だけなら、それが自分 (名前を変えたなど)
    if self_name is not None:
        left.remove(self_name)
    out = {field: self_name} if self_name and self_name != "?" else {}
    for i, n in enumerate(left[:3], 1):
        out[f"{field}_ally{i}"] = n
    for i, n in enumerate(right, 1):
        out[f"{field}_enemy{i}"] = n
    return out


def vote(readings: list[dict]) -> dict:
    """複数フレームの読み取り結果を多数決 (None は無視)"""
    keys = {k for r in readings for k in r}
    out = {}
    for k in keys:
        vals = [r.get(k) for r in readings if r.get(k) is not None]
        out[k] = Counter(vals).most_common(1)[0][0] if vals else None
    return out


def build_readers(profile: dict, me: str | None = None) -> list[SceneReader]:
    readers = []
    for name, spec in profile.get("scenes", {}).items():
        if "detect" not in spec:
            continue
        try:
            readers.append(SceneReader(name, spec, me))
        except FileNotFoundError as e:
            print(f"[警告] {name}: {e}")
    return readers
