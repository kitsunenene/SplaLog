"""手元の全記録のうち録画から足した試合 (data/records.csv の記録元「録画」) とシート「過去の録画」の手入れ。

  python tools/archive.py read 動画.mp4 ... [--other] [--out フォルダ]
        録画を読み取って 1本ずつ CSV にする (3本ずつ並べて)。--other: 他の人の視点の動画 (配信のオーバーレイ付き) 用の設定で読む
  python tools/archive.py download 動画ID ... [--to D:/video/inkwave_other]
        YouTube の動画を1本ずつダウンロード (止まったらやり直し)。ファイル名と ID の対応を ids.txt に残す
  python tools/archive.py merge-other CSV ... --who 動画の持ち主の名前 [--dry]
        他の人の視点で読んだ試合のうち、手元に無いプラベだけを全記録に足す (個人成績は空欄、スクショ欄に出どころ)
  python tools/archive.py fix-names [--dry]
        プラベの名前の読み間違いを直す (チームメンバー: config の team / 相手: 同じ日の書き方にそろえる)
  python tools/archive.py upload
        全記録をシート「過去の録画」に書き直す

merge-other と fix-names は records.csv を書き換える前に .bak_<日時> を残し、最後にシートも書き直す (--dry なら何も書かない)。
"""
import argparse
import csv
import datetime as dt
import os
import subprocess
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from sheets import ROOT, config, load_records, save_records, upload_archive  # noqa: E402
from splalog.team import TeamFixer, unify_names  # noqa: E402

PY = sys.executable
F = "%Y-%m-%d %H:%M:%S"
PRIV = "プライベートマッチ"
PERSONAL = ["キル", "デス", "スペシャル", "塗り", "ウデマエ", "XP"]  # 他の人の視点では自分の成績ではないので空欄にする
NAME_COLS = ["自分", "味方1", "味方2", "味方3", "敵1", "敵2", "敵3", "敵4"]
ENEMY_COLS = ["敵1", "敵2", "敵3", "敵4"]
OTHER_PROFILE = Path(__file__).resolve().parent / "profile_otherpov.json"


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def stamp():
    return dt.datetime.now().strftime("%m%d_%H%M")


# ---- read: 録画 → CSV ----
def read_one(video, out_dir, other):
    out = out_dir / (video.stem + ".csv")
    if out.exists():
        log("読み取り済み", out.name)
        return
    env = dict(os.environ, SPLALOG_NO_LEARN="1", PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    if other:
        env["SPLALOG_PROFILE"] = str(OTHER_PROFILE)
    t0 = time.time()
    with open(out_dir / (video.stem + ".log"), "w", encoding="utf-8") as lf:
        r = subprocess.run([PY, "app.py", "--video", str(video), "--no-sheets", "--csv", str(out)],
                           cwd=ROOT, env=env, stdout=lf, stderr=subprocess.STDOUT)
    log("読み取り完了", video.name, "rc", r.returncode, f"{(time.time() - t0) / 60:.1f}分")


def cmd_read(a):
    out_dir = Path(a.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(a.jobs) as ex:
        list(ex.map(lambda v: read_one(Path(v), out_dir, a.other), a.videos))


# ---- download: YouTube → mp4 ----
def download(vid, to):
    """ファイル名は配信の開始時刻 (日本時間) にする。2分間ふえなければやり直す"""
    info = subprocess.run([PY, "-m", "yt_dlp", "--print", "%(release_timestamp|timestamp)s", "--js-runtimes", f"deno:{ROOT}/.venv/Scripts/deno.exe",
                           "https://www.youtube.com/watch?v=" + vid], capture_output=True, text=True).stdout.strip()
    try:
        name = dt.datetime.fromtimestamp(int(info), dt.timezone(dt.timedelta(hours=9))).strftime("%Y-%m-%d %H-%M-%S")
    except ValueError:
        name = vid
    out = to / (name + ".mp4")
    part = Path(str(out) + ".part")
    while not out.exists():
        p = subprocess.Popen([PY, "-m", "yt_dlp", "-f", "299", "-o", str(out), "--js-runtimes", f"deno:{ROOT}/.venv/Scripts/deno.exe",
                              "https://www.youtube.com/watch?v=" + vid], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        last, since = -1, time.time()
        while p.poll() is None:
            size = part.stat().st_size if part.exists() else 0
            if size != last:
                last, since = size, time.time()
            elif time.time() - since > 120:
                log("止まっていたのでやり直し", out.name, f"{size / 1e9:.2f}GB")
                p.kill()
                break
            time.sleep(15)
        p.wait()
    with open(to / "ids.txt", "a", encoding="utf-8") as f:
        f.write(f"{out.name}\t{vid}\n")
    log("ダウンロード完了", out.name)


def cmd_download(a):
    to = Path(a.to)
    to.mkdir(parents=True, exist_ok=True)
    for vid in a.ids:
        download(vid, to)


# ---- merge-other: 他の人の視点の試合を足す ----
def cmd_merge_other(a):
    hdr, old = load_records()
    H = {h: i for i, h in enumerate(hdr)}
    have = [(dt.datetime.strptime(r[0], F), r[H["ルール"]]) for r in old if r[H["モード"]] == PRIV]

    def known(t, rule):  # 手元に同じ試合がある (5分以内・同じルール)
        return any(abs((t - u).total_seconds()) <= 300 and rule == ru for u, ru in have)

    new = []
    for p in map(Path, a.csvs):
        ids_txt = p.parent / "ids.txt"
        ids = dict(l.rstrip("\n").split("\t") for l in open(ids_txt, encoding="utf-8") if "\t" in l) if ids_txt.exists() else {}
        vid = ids.get(p.stem + ".mp4", a.video_id or "?")
        rows = [d for d in csv.DictReader(open(p, encoding="utf-8-sig", newline="")) if d.get("モード") in ("", PRIV)]
        shift = a.shift or 0
        if a.auto_shift:  # 開始時刻の分からない動画: 手元の試合といちばん多く重なるずらし幅 (分)
            best = max(range(-180, 181), key=lambda m: sum(
                known(dt.datetime.strptime(d["日時"], F) + dt.timedelta(minutes=m), d["ルール"]) for d in rows))
            shift = best
            log(p.stem, f"手元の試合と重なるように {shift} 分ずらします")
        add = 0
        for d in rows:
            t = dt.datetime.strptime(d["日時"], F) + dt.timedelta(minutes=shift)
            if known(t, d["ルール"]):
                continue
            if a.who not in d.get("自分", ""):  # 自分の行が読めていない = 振り返り (メモリープレイヤー) などの映像
                print("  除外 (本人の試合ではない)", d["日時"], d["ルール"], d["ステージ"], d.get("自分"))
                continue
            row = [d.get(h, "") for h in hdr]
            row[0] = t.strftime(F)
            row[H["モード"]] = PRIV
            for h in PERSONAL:
                row[H[h]] = ""
            row[H["スクショ"]] = f"他の人の視点 ({a.who}) youtube.com/watch?v={vid}"
            new.append(row)
            have.append((t, d["ルール"]))
            add += 1
            print("  追加", row[0], d["ルール"], d["ステージ"], d["勝敗"], "|", d.get("味方1"), d.get("味方2"), d.get("味方3"))
        print(p.stem, "読めた", len(rows), "→ 追加", add)
    print("追加する試合", len(new))
    if a.dry or not new:
        return
    save_records(hdr, old + new, backup="other_" + stamp())
    fix_names(dry=False, upload=False)
    upload_archive()


# ---- fix-names: 名前の読み間違い ----
def fix_names(dry, upload=True):
    hdr, rows = load_records()
    mode = hdr.index("モード")
    team = TeamFixer(config().get("team"))
    ch = Counter()
    # チームメンバー (?いかぞく.いかすけ → いかぞく_いかすけ など)
    for r in rows:
        if r[mode] != PRIV:
            continue
        for i in (hdr.index(c) for c in NAME_COLS):
            new = team.fix(r[i])
            if new != r[i]:
                ch[(r[i], new)] += 1
                r[i] = new
    # 相手: 同じ日に見た名前の中で、いちばん確かな書き方にそろえる
    eidx = [hdr.index(c) for c in ENEMY_COLS]
    day = defaultdict(Counter)
    for r in rows:
        if r[mode] == PRIV:
            for i in eidx:
                day[r[0][:10]][r[i]] += 1
    maps = {d: unify_names(c) for d, c in day.items()}
    for r in rows:
        if r[mode] != PRIV:
            continue
        m = maps[r[0][:10]]
        for i in eidx:
            if r[i] in m:
                ch[(r[i], m[r[i]])] += 1
                r[i] = m[r[i]]
    for (x, y), v in sorted(ch.items(), key=lambda kv: -kv[1]):
        print(f"{v:3} {x} → {y}")
    print("直した数", sum(ch.values()))
    if dry or not ch:
        return
    save_records(hdr, rows, backup="names_" + stamp())
    if upload:
        upload_archive()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("read")
    p.add_argument("videos", nargs="+")
    p.add_argument("--other", action="store_true", help="他の人の視点の動画")
    from splalog import account
    p.add_argument("--out", default=str(account.DIR / "reads"))
    p.add_argument("--jobs", type=int, default=3)
    p = sub.add_parser("download")
    p.add_argument("ids", nargs="+")
    p.add_argument("--to", default="D:/video/inkwave_other")
    p = sub.add_parser("merge-other")
    p.add_argument("csvs", nargs="+")
    p.add_argument("--who", required=True, help="動画の持ち主 (この名前が「自分」にある試合だけ足す)")
    p.add_argument("--video-id", help="ids.txt に無いときの YouTube の ID")
    p.add_argument("--shift", type=int, help="日時を何分ずらすか")
    p.add_argument("--auto-shift", action="store_true", help="開始時刻の分からない動画: 手元の試合に合わせてずらす")
    p.add_argument("--dry", action="store_true")
    p = sub.add_parser("fix-names")
    p.add_argument("--dry", action="store_true")
    sub.add_parser("upload")
    a = ap.parse_args()
    if a.cmd == "read":
        cmd_read(a)
    elif a.cmd == "download":
        cmd_download(a)
    elif a.cmd == "merge-other":
        cmd_merge_other(a)
    elif a.cmd == "fix-names":
        fix_names(a.dry)
    else:
        upload_archive()


if __name__ == "__main__":
    main()
