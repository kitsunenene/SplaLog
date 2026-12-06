"""SplaLog の登録ツール (画面のどこに何があるかを教える)

  python calibrate.py snap                         映像を表示して S でスクショ保存 (snaps/)
  python calibrate.py scene <画面名> <画像>          画面を見分ける目印を範囲選択で登録
        [--starts-match] [--save-shot] [--pre gray|white] [--threshold 0.75]
  python calibrate.py field <画面名> <項目名> <画像> --kind label|number
        [--choices rule] [--pre white] [--parse pair --names kill assist]
  python calibrate.py rows <画面名> <画像>           リザルト表の8行を上からクリック → Enter
  python calibrate.py column <画面名> <項目名> <画像> --kind ...   1行目の上で範囲選択
  python calibrate.py selfcolor <画面名> <画像>      自分の行の目立つ色の部分を範囲選択
  python calibrate.py label                         知らない見た目にラベルを付ける
  python calibrate.py test <画像>                    画像1枚で認識結果を確認
  python calibrate.py show                          登録内容の一覧
"""
from __future__ import annotations

import argparse
import shutil
import time

import cv2
import numpy as np
import yaml

from splalog.profile import SceneReader, build_readers, load_profile, save_profile
from splalog.vision import ROOT, crop, dir_to_label, imread, imwrite, label_to_dir, match_score, preprocess, tight_score

DISPLAY_SCALE = 0.6  # 1920x1080 を画面に収めるための縮小率
WIN = "SplaLog calibrate"


def load_img(path) -> np.ndarray:
    img = imread(path)
    if img is None:
        raise SystemExit(f"画像を開けません: {path}")
    if img.ndim == 3 and img.shape[2] == 4:
        img = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
    if img.shape[1] != 1920:
        img = cv2.resize(img, (1920, 1080))
    return img


def select_roi(img, hint: str, guide_y: list[int] | None = None) -> list[int]:
    view = img.copy()
    for y in guide_y or []:
        cv2.line(view, (0, y), (view.shape[1], y), (0, 255, 255), 2)
    small = cv2.resize(view, None, fx=DISPLAY_SCALE, fy=DISPLAY_SCALE)
    print(f"→ {hint}\n  ドラッグで範囲を選んで Enter / Space (やり直しは c)")
    x, y, w, h = cv2.selectROI(WIN, small, showCrosshair=True)
    cv2.destroyWindow(WIN)
    if w == 0 or h == 0:
        raise SystemExit("キャンセルしました")
    return [round(v / DISPLAY_SCALE) for v in (x, y, w, h)]


def scene_spec(profile, name) -> dict:
    sc = profile["scenes"].get(name)
    if sc is None:
        raise SystemExit(f"画面 '{name}' が未登録です。先に calibrate.py scene {name} <画像> を実行してください")
    return sc


def field_spec(a, roi) -> dict:
    spec = {"kind": a.kind, "roi": roi, "pre": a.pre}
    if a.choices:
        spec["choices"] = a.choices
    if a.parse:
        spec["parse"] = a.parse
    if a.names:
        spec["names"] = a.names
    return spec


# ---------------- コマンド ----------------

def cmd_snap(a):
    from splalog.capture import Source
    cfg = yaml.safe_load(open(ROOT / "config.yaml", encoding="utf-8"))
    src = Source(device=a.device or cfg["capture"].get("device", "auto"), fps=15)
    print("S = 保存 / Q = 終了")
    for frame, _ in src:
        cv2.imshow(WIN, cv2.resize(frame, (960, 540)))
        k = cv2.waitKey(1) & 0xFF
        if k in (ord("q"), 27):
            break
        if k in (ord("s"), 32):
            p = ROOT / "snaps" / (time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time()*1000)%1000:03d}.png")
            imwrite(p, frame)
            print(f"保存: {p.relative_to(ROOT)}")
    src.release()
    cv2.destroyAllWindows()


def cmd_scene(a):
    img = load_img(a.image)
    roi = select_roi(img, f"画面 '{a.name}' だけに出る目印 (文字やマーク) を囲んでください")
    tpl_path = f"templates/{a.name}.png"
    imwrite(ROOT / tpl_path, crop(img, roi))
    p = load_profile()
    sc = p["scenes"].setdefault(a.name, {})
    sc["detect"] = {"roi": roi, "template": tpl_path, "threshold": a.threshold, "pre": a.pre}
    sc["starts_match"] = a.starts_match
    sc["save_screenshot"] = a.save_shot
    save_profile(p)
    print(f"登録しました: scene {a.name} {roi}")


def cmd_field(a):
    img = load_img(a.image)
    p = load_profile()
    sc = scene_spec(p, a.scene)
    roi = select_roi(img, f"項目 '{a.field}' の場所を囲んでください (少し余白を持たせる)")
    sc.setdefault("fields", {})[a.field] = field_spec(a, roi)
    save_profile(p)
    print(f"登録しました: {a.scene}.{a.field} {roi}")


def cmd_rows(a):
    img = load_img(a.image)
    p = load_profile()
    sc = scene_spec(p, a.scene)
    ys: list[int] = []
    small = cv2.resize(img, None, fx=DISPLAY_SCALE, fy=DISPLAY_SCALE)

    def on_mouse(ev, x, y, *_):
        if ev == cv2.EVENT_LBUTTONDOWN:
            ys.append(round(y / DISPLAY_SCALE))
            cv2.line(small, (0, y), (small.shape[1], y), (0, 255, 255), 1)
            cv2.imshow(WIN, small)
            print(f"  {len(ys)}行目 y={ys[-1]}")

    print("→ リザルト表の各プレイヤー行の『上端』を上から順に8回クリック → Enter (Backspaceで最初から)")
    cv2.imshow(WIN, small)
    cv2.setMouseCallback(WIN, on_mouse)
    while True:
        k = cv2.waitKey(50) & 0xFF
        if k in (13, 10, 32):
            break
        if k == 8:
            ys.clear()
            small[:] = cv2.resize(img, None, fx=DISPLAY_SCALE, fy=DISPLAY_SCALE)
            cv2.imshow(WIN, small)
            print("  クリアしました")
        if k == 27:
            raise SystemExit("キャンセルしました")
    cv2.destroyAllWindows()
    if len(ys) != 8:
        print(f"[注意] {len(ys)}行クリックされました (通常は8行)")
    sc.setdefault("rows", {})["ys"] = sorted(ys)
    sc["rows"].setdefault("columns", {})
    save_profile(p)
    print(f"登録しました: {a.scene}.rows {sorted(ys)}")


def cmd_column(a):
    img = load_img(a.image)
    p = load_profile()
    sc = scene_spec(p, a.scene)
    rows = sc.get("rows")
    if not rows or not rows.get("ys"):
        raise SystemExit("先に calibrate.py rows で行の位置を登録してください")
    ys = rows["ys"]
    x, y, w, h = select_roi(img, f"列 '{a.field}' を、黄色い線のどれか1行の中で囲んでください", ys)
    base = max([v for v in ys if v <= y + h // 2] or [ys[0]])
    spec = field_spec(a, [x, y - base, w, h])
    rows["columns"][a.field] = spec
    save_profile(p)
    print(f"登録しました: {a.scene}.columns.{a.field} {spec['roi']} (行の上端からの位置)")


def cmd_selfcolor(a):
    img = load_img(a.image)
    p = load_profile()
    sc = scene_spec(p, a.scene)
    rows = sc.get("rows")
    if not rows or not rows.get("ys"):
        raise SystemExit("先に calibrate.py rows で行の位置を登録してください")
    ys = rows["ys"]
    x, y, w, h = select_roi(img, "『自分の行』だけ色が違う部分 (背景や枠) を小さく囲んでください", ys)
    base = max([v for v in ys if v <= y + h // 2] or [ys[0]])
    color = crop(img, [x, y, w, h]).reshape(-1, 3).mean(axis=0)
    rows["self_probe"] = {"roi": [x, y - base, w, h], "color": [round(float(c), 1) for c in color]}
    save_profile(p)
    print(f"登録しました: 自分の行の色 BGR={rows['self_probe']['color']} (行{ys.index(base) + 1})")


def cmd_label(a):
    cfg = yaml.safe_load(open(ROOT / "config.yaml", encoding="utf-8"))
    choices_all = cfg.get("choices", {})
    profile = load_profile()
    from splalog import account
    key_dirs = sorted((d for r in account.unk_roots() if r.exists() for d in r.iterdir() if d.is_dir()), key=lambda d: d.name)
    if not key_dirs:
        print("ラベル待ちの画像はありません")
        return
    for key_dir in key_dirs:
        files = sorted(key_dir.glob("*.png"))
        if not files:
            continue
        scene, _, field = key_dir.name.partition(".")
        fspec = _find_field(profile, scene, field)
        # 共有辞書 (library 名) は対応する候補一覧を使う
        alias = {"rule_big": "rule", "stage_intro": "stage"}.get(key_dir.name)
        if alias:
            fspec = {"choices": alias, "pre": "mask" if alias == "stage" else "white"}
        if key_dir.name == "member_plate":
            fspec = {"pre": "gray"}
        choices = list(choices_all.get(fspec.get("choices", ""), [])) if fspec else []
        lib_dir = account.lib_dir(key_dir.name)
        known = sorted({dir_to_label(d.name) for d in lib_dir.iterdir() if d.is_dir()}) if lib_dir.exists() else []
        options = choices + [k for k in known if k not in choices]
        print(f"\n===== {key_dir.name} : {len(files)}枚 =====")
        if len(options) <= 40:
            for i, o in enumerate(options, 1):
                print(f"  {i:2d}: {o}")
            print("  番号 or 名前を入力 / Enter=あとで / x=削除 / q=終了")
        else:
            print(f"  候補 {len(options)}個。名前の一部 (例: ローラー) を入力すると絞り込めます")
            print("  名前を入力 / Enter=あとで / x=削除 / q=終了")
        for f in files:
            img = imread(f)
            if img is None:
                continue
            scale = max(1, 300 // max(1, img.shape[0]))
            cv2.imshow(WIN, cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_NEAREST))
            cv2.waitKey(300)
            ans = input(f"{f.name} → ").strip()
            if ans == "q":
                cv2.destroyAllWindows()
                return
            if ans == "":
                continue
            if ans == "x":
                f.unlink()
                continue
            label = _pick(ans, options)
            if label is None:
                continue
            same = [g for g in files if g != f and g.exists() and _similar(img, imread(g), fspec)]
            for g in [f] + same:
                dest = lib_dir / label_to_dir(label) / g.name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(g), str(dest))
            if same:
                print(f"  そっくりな {len(same)}枚 も「{label}」にしました")
            if label not in options:
                options.append(label)
                print(f"  {len(options):2d}: {label} (追加)")
    cv2.destroyAllWindows()
    print("完了。アプリを再起動すると反映されます")


def _pick(ans: str, options: list) -> str | None:
    """番号・完全一致・部分一致で候補から選ぶ。どれにも無ければ入力した名前をそのまま使う"""
    while True:
        if ans.isdigit() and 0 < int(ans) <= len(options) and len(options) <= 40:
            return options[int(ans) - 1]
        if ans in options:
            return ans
        hits = [o for o in options if ans in o]
        if not hits:
            yn = input(f"  候補にありません。「{ans}」で登録しますか? (y/n) → ").strip().lower()
            return ans if yn in ("y", "yes", "") else None
        if len(hits) == 1:
            print(f"  → {hits[0]}")
            return hits[0]
        for i, o in enumerate(hits, 1):
            print(f"    {i:2d}: {o}")
        sel = input("  番号を選ぶ / 別の文字で検索し直す / Enter=やめる → ").strip()
        if sel == "":
            return None
        if sel.isdigit() and 0 < int(sel) <= len(hits):
            return hits[int(sel) - 1]
        ans = sel


def _similar(a, b, fspec, threshold: float = 0.88) -> bool:
    """ラベル付け時に「同じもの」とみなすか (アプリの照合と同じ基準)"""
    if a is None or b is None:
        return False
    pre = (fspec or {}).get("pre", "gray")
    ga = preprocess(a[..., :3] if a.ndim == 3 else a, pre)
    gb = preprocess(b[..., :3] if b.ndim == 3 else b, pre)
    if ga.shape == gb.shape:
        return match_score(ga, gb) >= threshold
    return tight_score(ga, gb) >= threshold


def _find_field(profile, scene, field) -> dict | None:
    sc = profile.get("scenes", {}).get(scene, {})
    for f in sc.get("fields", {}).values():
        if field in f.get("names", []):
            return {"choices": field}
    spec = sc.get("fields", {}).get(field) or sc.get("rows", {}).get("columns", {}).get(field)
    if spec and "choices" not in spec:
        spec = {**spec, "choices": field}  # 項目名と同じ名前の候補一覧があれば使う
    return spec


def cmd_test(a):
    img = load_img(a.image)
    readers = build_readers(load_profile())
    if not readers:
        raise SystemExit("画面が未登録です")
    view = img.copy()
    for r in readers:
        s = r.detector.score(img)
        hit = s >= r.detector.threshold
        print(f"[{r.name}] 一致度 {s:.3f} (しきい値 {r.detector.threshold}) → {'検出' if hit else '-'}")
        x, y, w, h = r.detector.roi
        cv2.rectangle(view, (x, y), (x + w, y + h), (0, 255, 0) if hit else (0, 0, 255), 3)
        if hit or a.all:
            print(f"    読み取り: {r.read(img)}")
            _draw_fields(view, r)
    out = ROOT / "snaps" / "test_result.png"
    imwrite(out, view)
    print(f"枠を描いた画像: {out.relative_to(ROOT)}")


def _draw_fields(view, r: SceneReader):
    for f in r.fields.values():
        for x, y, w, h in ([f["roi"]] if "roi" in f else f.get("left", []) + f.get("right", [])):
            cv2.rectangle(view, (x, y), (x + w, y + h), (255, 200, 0), 2)
    if r.rows:
        for ry in r.rows.get("ys", []):
            for f in r.rows.get("columns", {}).values():
                x, dy, w, h = f["roi"]
                cv2.rectangle(view, (x, ry + dy), (x + w, ry + dy + h), (255, 0, 255), 1)
            if "self_probe" in r.rows:
                x, dy, w, h = r.rows["self_probe"]["roi"]
                cv2.rectangle(view, (x, ry + dy), (x + w, ry + dy + h), (0, 255, 255), 1)


def cmd_glyphs(a):
    """字の辞書を、保存したリザルト画面と名前のラベルから作り直す"""
    import glob
    from splalog.glyphocr import GlyphDict
    sb = {r.name: r for r in build_readers(load_profile())}["scoreboard"]
    ys = sb.rows["ys"]; fs = sb.rows["columns"]["name"]; x, dy, w, h = fs["roi"]
    gd = GlyphDict(); n = 0
    from splalog import account
    for p in sorted(glob.glob(str(account.DIR / "shots" / "*.jpg"))):
        f = imread(p)
        if f is None:
            continue
        for y in ys:
            lab = sb._read_field(f, "name", fs, [x, y + dy, w, h])["name"]
            if lab and gd.add_name(crop(f, [x, y + dy, w, h]), lab):
                n += 1
    gd.save()
    print(f"字の辞書を作り直しました: 名前 {n}件 → 字形 {len(gd.glyphs)} / 字の種類 {len({c for c, _ in gd.glyphs})}")


def cmd_show(a):
    p = load_profile()
    if not p["scenes"]:
        print("未登録です")
    for name, sc in p["scenes"].items():
        flags = [f for f, on in (("試合開始", sc.get("starts_match")), ("スクショ保存", sc.get("save_screenshot"))) if on]
        print(f"■ {name} {' '.join(flags)}")
        for f, s in sc.get("fields", {}).items():
            print(f"    {f}: {s['kind']} {s.get('roi', '(8人分)')}")
        rows = sc.get("rows")
        if rows:
            print(f"    行: {rows.get('ys')}  自分の色: {rows.get('self_probe', {}).get('color')}")
            for f, s in rows.get("columns", {}).items():
                print(f"    列 {f}: {s['kind']} {s['roi']}")
    from splalog import account
    n = sum(1 for r in account.unk_roots() if r.exists() for _ in r.glob("*/*.png"))
    if n:
        print(f"\nラベル待ち: {n}枚 → python calibrate.py label")


def main():
    ap = argparse.ArgumentParser(description="SplaLog 登録ツール")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("snap"); s.add_argument("--device")
    s = sub.add_parser("scene"); s.add_argument("name"); s.add_argument("image")
    s.add_argument("--starts-match", action="store_true"); s.add_argument("--save-shot", action="store_true")
    s.add_argument("--pre", default="gray", choices=["gray", "white", "color"])
    s.add_argument("--threshold", type=float, default=0.75)

    for cmd in ("field", "column"):
        s = sub.add_parser(cmd); s.add_argument("scene"); s.add_argument("field"); s.add_argument("image")
        s.add_argument("--kind", required=True, choices=["label", "number"])
        s.add_argument("--choices"); s.add_argument("--pre", default="gray", choices=["gray", "white", "color"])
        s.add_argument("--parse", choices=["int", "pair"]); s.add_argument("--names", nargs="+")

    s = sub.add_parser("rows"); s.add_argument("scene"); s.add_argument("image")
    s = sub.add_parser("selfcolor"); s.add_argument("scene"); s.add_argument("image")
    sub.add_parser("label")
    s = sub.add_parser("test"); s.add_argument("image"); s.add_argument("--all", action="store_true")
    sub.add_parser("show")
    sub.add_parser("glyphs")

    a = ap.parse_args()
    globals()[f"cmd_{a.cmd}"](a)


if __name__ == "__main__":
    main()
