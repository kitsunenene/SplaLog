"""録画を使った答え合わせ (コードを直したら、壊していないかをこれで確かめる)

  python tools/regress.py                 # 全部の録画を流して、正しい記録と見比べる
  python tools/regress.py today night     # 名前を指定した録画だけ
  python tools/regress.py --update        # 流して、その結果を「正しい記録」として保存する (目で確かめてから)
  python tools/regress.py --accept        # 流し直さずに、前回流した結果を「正しい記録」として保存する

録画と正しい記録は test_video/regress.json (git には入れない。自分の試合の記録なので)。
  {"cases": [{"name": "today", "video": "D:/video/2026-12-07 12-36-51.mp4",
              "from": 0, "until": null, "env": {}, "expected": [...]}]}
  - from / until: 録画の何秒目から何秒目まで (長い録画を分けて同時に流すとき)
  - env: その録画だけの環境変数 (例 {"SPLALOG_PROFILE": "tools/profile_otherpov.json"})
  - expected: --update で作られる。1試合ずつ、勝ち負け・ステージ・成績・8人のブキ (名前は入れない)

流している間は、辞書・名簿を書き換えず (SPLALOG_NO_LEARN)、スクショも記録もスプシも作らない。
録画ごとに別のプロセスで同時に流す。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CASES = ROOT / "test_video" / "regress.json"
OUT = ROOT / "test_video" / "regress_out"

# 見比べる項目 (名前は人の名前なので入れない。読めた数だけ見る)
FIELDS = ["datetime", "result", "mode", "rule", "stage", "weapon", "kill", "death", "special", "paint", "xp", "xrank"]
ALLY = ["weapon", "weapon_ally1", "weapon_ally2", "weapon_ally3"]
ENEMY = ["weapon_enemy1", "weapon_enemy2", "weapon_enemy3", "weapon_enemy4"]
NAMES = ["name", "name_ally1", "name_ally2", "name_ally3", "name_enemy1", "name_enemy2", "name_enemy3", "name_enemy4"]


def run_one(case: dict, out_path: Path) -> None:
    """1本の録画を流して、記録された試合を JSON に書く (別のプロセスで動く)"""
    sys.path.insert(0, str(ROOT))
    os.environ["SPLALOG_NO_LEARN"] = "1"
    import yaml
    from datetime import datetime, timedelta
    from splalog.capture import Source
    from splalog.profile import build_readers, load_profile
    from splalog.tracker import MatchTracker

    cfg = yaml.safe_load(open(ROOT / "config.yaml", encoding="utf-8"))
    cfg["screenshot_dir"] = ""
    cfg.pop("google_sheets", None)
    video = case["video"]
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})[ _](\d{2})-(\d{2})-(\d{2})", Path(video).name)
    start = datetime(*map(int, m.groups())) if m else datetime(2000, 1, 1)
    rows = []

    def on_match(row):
        full = tr.last_flushed or {}
        rows.append({**{k: row.get(k) for k in FIELDS + ALLY + ENEMY},
                     "_names_read": sum(1 for k in NAMES if row.get(k) and "?" not in str(row.get(k))),
                     "_names_q": sum(1 for k in NAMES if row.get(k) and "?" in str(row.get(k))),
                     "_lamps": full.get("_lamp_pred"),
                     "_scoreboard": "scoreboard" in full.get("_scenes", set())})

    tr = MatchTracker(build_readers(load_profile(), cfg.get("my_name") or None), cfg, on_match,
                      clock=lambda t: start + timedelta(seconds=t))
    src = Source(video=video, fps=float(cfg.get("capture", {}).get("analyze_fps", 4)), start_sec=float(case.get("from") or 0))
    slow, fast = float(cfg.get("capture", {}).get("analyze_fps", 4)), float(cfg.get("capture", {}).get("fast_fps", 15))
    until = case.get("until")
    cur = slow
    t0 = time.time()
    for frame, t in src:
        if until and t > until:
            break
        tr.feed(frame, t)
        want = fast if t < tr.fast_until else slow
        if want != cur:
            src.set_fps(want)
            cur = want
    tr.close()
    out_path.write_text(json.dumps({"rows": rows, "sec": round(time.time() - t0)}, ensure_ascii=False, indent=1, default=str),
                        encoding="utf-8")


def lamp_stats(rows) -> Counter:
    """ランプの読みと、リザルト表のブキの見比べ (リザルト表がある試合だけ)。一致・違う・読めない の数"""
    c = Counter()
    for r in rows:
        if not r.get("_scoreboard") or not r.get("_lamps"):
            continue
        for side, keys in (("味方", ALLY), ("敵", ENEMY)):
            table = Counter(w for w in (r.get(k) for k in keys) if w and w != "?")
            lamp = Counter(r["_lamps"].get(side, []))
            ok = sum((table & lamp).values())
            c["一致"] += ok
            c["違う"] += sum(lamp.values()) - ok
            c["読めない"] += max(0, sum(table.values()) - sum(lamp.values()))
    return c


def compare(expected, got) -> list[str]:
    """正しい記録と見比べて、違う所を文で返す"""
    out = []
    by_dt = {r["datetime"]: r for r in got}
    for e in expected:
        g = by_dt.pop(e["datetime"], None)
        if g is None:
            out.append(f"  ✗ {e['datetime']} {e.get('result')} {e.get('stage')}: 記録されなかった")
            continue
        for k in FIELDS[1:]:
            if str(e.get(k)) != str(g.get(k)):
                out.append(f"  ✗ {e['datetime']} {k}: {e.get(k)} → {g.get(k)}")
        for side, keys in (("味方のブキ", ALLY), ("敵のブキ", ENEMY)):
            a = Counter(str(e.get(k)) for k in keys)
            b = Counter(str(g.get(k)) for k in keys)
            if a != b:
                out.append(f"  ✗ {e['datetime']} {side}: {', '.join(sorted((a - b).elements()))} → {', '.join(sorted((b - a).elements()))}")
        if g.get("_names_read", 0) < e.get("_names_read", 0):
            out.append(f"  △ {e['datetime']} 読めた名前が減った: {e.get('_names_read')} → {g.get('_names_read')}")
    for g in by_dt.values():
        out.append(f"  ✗ {g['datetime']} {g.get('result')} {g.get('stage')}: 正しい記録に無い試合が増えた")
    return out


def main():
    ap = argparse.ArgumentParser(description="録画を使った答え合わせ")
    ap.add_argument("names", nargs="*", help="流す録画の名前 (省略で全部)")
    ap.add_argument("--update", action="store_true", help="今の結果を正しい記録として保存する")
    ap.add_argument("--accept", action="store_true", help="前回流した結果を正しい記録として保存する")
    ap.add_argument("--run-one", help=argparse.SUPPRESS)
    ap.add_argument("--out", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.run_one:
        run_one(json.loads(a.run_one), Path(a.out))
        return 0

    data = json.loads(CASES.read_text(encoding="utf-8"))
    cases = [c for c in data["cases"] if not a.names or c["name"] in a.names]
    if a.accept:
        for c in cases:
            out = OUT / f"{c['name']}.json"
            if out.exists():
                c["expected"] = json.loads(out.read_text(encoding="utf-8"))["rows"]
                print(f"{c['name']}: 前回の結果を正しい記録にしました")
        CASES.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        return 0
    OUT.mkdir(parents=True, exist_ok=True)
    procs = []
    for c in cases:
        out = OUT / f"{c['name']}.json"
        out.unlink(missing_ok=True)
        env = {**os.environ, **{k: str(v) for k, v in (c.get("env") or {}).items()}, "PYTHONIOENCODING": "utf-8"}
        one = {k: v for k, v in c.items() if k != "expected"}
        log = open(OUT / f"{c['name']}.log", "w", encoding="utf-8")
        procs.append((c, out, log, subprocess.Popen([sys.executable, __file__, "--run-one", json.dumps(one, ensure_ascii=False), "--out", str(out)],
                                                    cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)))
        print(f"流しています: {c['name']} ({c['video']})", flush=True)
    bad = 0
    total = Counter()
    for c, out, log, p in procs:
        p.wait()
        log.close()
        if not out.exists():
            print(f"\n== {c['name']}: 途中で止まりました (ログ: {OUT / (c['name'] + '.log')})")
            bad += 1
            continue
        res = json.loads(out.read_text(encoding="utf-8"))
        rows = res["rows"]
        ls = lamp_stats(rows)
        total += ls
        nq = sum(r.get("_names_q", 0) for r in rows)
        print(f"\n== {c['name']}: {len(rows)}試合 ({res['sec']}秒)  ランプ 一致{ls['一致']} 違う{ls['違う']} 読めない{ls['読めない']}  名前の? {nq}")
        if a.update:
            c["expected"] = rows
            print("  正しい記録として保存しました")
            continue
        if "expected" not in c:
            print("  (正しい記録がまだありません。結果を確かめてから --update で保存してください)")
            continue
        diff = compare(c["expected"], rows)
        print("\n".join(diff) if diff else "  ◯ 正しい記録と同じでした")
        bad += bool([d for d in diff if d.lstrip().startswith("✗")])
    if a.update:
        CASES.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(f"\nランプ合計: 一致{total['一致']} 違う{total['違う']} 読めない{total['読めない']}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
