"""SplaLog 本体: 映像を見張って、試合ごとに戦績をスプレッドシートへ書き込む

  python app.py                    # OBS仮想カメラを自動で探して開始
  python app.py --preview          # 認識の様子をウィンドウで表示 (S=スクショ保存, Q=終了)
  python app.py --video 録画.mp4    # 録画ファイルを解析
  python app.py --list-devices     # カメラ番号の一覧
  python app.py --no-sheets        # CSVだけに書く
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
import time
from datetime import datetime

# numpy の行列計算 (OpenBLAS) は、何もしないと CPU の数だけ作業場所を先に取る (20スレッドの PC で約600MB)。
# SplaLog は大きな行列の計算をしないので1つで足りる。numpy (cv2 が読み込む) より前に決める必要がある
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

import cv2

from splalog.capture import Source, list_devices
from splalog.profile import build_readers, load_profile
from splalog.sinks import AppsScriptSink, CsvSink, SheetsSink
from splalog.tracker import MatchTracker
from splalog.log import say
from splalog.vision import ROOT, imwrite




def setup_log():
    """ダブルクリック起動 (pythonw = 黒い画面なし) のときは、表示を logs/app.log に書く"""
    if sys.stdout is None or sys.stderr is None:
        setup_log.gui = True
        (ROOT / "logs").mkdir(exist_ok=True)
        f = open(ROOT / "logs" / "app.log", "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = f
        print(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} 起動 =====")


def yield_to_obs() -> None:
    """PC が忙しいときは OBS やゲームの音を先にさせる (SplaLog の優先度を「通常以下」にする)"""
    if sys.platform != "win32":
        return
    import ctypes
    k32 = ctypes.windll.kernel32
    k32.SetPriorityClass(k32.GetCurrentProcess(), 0x4000)  # BELOW_NORMAL_PRIORITY_CLASS


def single_instance() -> bool:
    """同時に2つ起動しないようにする (2つ目はメッセージを出して終わる)"""
    if sys.platform != "win32":
        return True
    import ctypes
    k32 = ctypes.windll.kernel32
    single_instance.handle = k32.CreateMutexW(None, False, "SplaLog_live_capture")
    if k32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        ctypes.windll.user32.MessageBoxW(None, "SplaLog はもう起動しています。\n(止めるときは SplaLog のウィンドウの × で閉じてください)",
                                         "SplaLog", 0x40)
        return False
    return True


def load_config() -> dict:
    from splalog import settings  # 見本に増えた列 (順位など) は自分の config.yaml に無くても足して使う
    return settings.load()


def draw_overlay(frame, readers, scene_name, status):
    view = frame.copy()
    for r in readers:
        x, y, w, h = r.detector.roi
        color = (0, 255, 0) if r.name == scene_name else (120, 120, 120)
        cv2.rectangle(view, (x, y), (x + w, y + h), color, 2)
        cv2.putText(view, r.name, (x, max(20, y - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.7, color, 2)
    # OpenCVは日本語を描けないので状態は英数字のみ + コンソールに詳細
    cv2.putText(view, f"scene: {scene_name or '-'}", (20, 40), cv2.FONT_HERSHEY_SIMPLEX, 1.1, (0, 255, 255), 3)
    return cv2.resize(view, (960, 540))


def reread(cfg, path):
    """保存したリザルト画面から、名前・ブキ・ステージなどを読み直してCSVを更新する (勝敗・日時はそのまま)"""
    import csv
    from splalog.profile import vote
    from splalog.vision import imread
    readers = {r.name: r for r in build_readers(load_profile(), cfg.get("my_name") or None)}
    sb = readers["scoreboard"]
    columns = cfg["columns"]
    key_of = {h: k for h, k in columns.items()}
    from splalog import records
    path = ROOT / path
    whole = path.resolve() == records.PATH.resolve()
    if whole:  # 全記録のファイル: アプリの記録だけ読み直す
        hdr, raw = records.load(records.APP)
        rows = [dict(zip(hdr, r)) for r in raw]
    else:
        with open(path, encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
    changed = 0
    for row in rows:
        shot = row.get("スクショ")
        img = imread(ROOT / shot) if shot else None
        if img is None:
            continue
        v = vote([sb.read(img)])
        sb.post_read(img, v)
        for h, k in key_of.items():
            if k in ("datetime", "result", "screenshot"):
                continue
            new = v.get(k)
            if new not in (None, "") and str(new) != row.get(h, ""):
                row[h] = new
                changed += 1
    if whole:
        hdr = list(columns.keys())
        records.save(records.APP, hdr, [[row.get(h, "") for h in hdr] for row in rows], backup="reread")
    else:
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(columns.keys()))
            w.writeheader()
            for row in rows:
                w.writerow({h: row.get(h, "") for h in columns})
    print(f"{path.name}: {len(rows)}試合 / {changed}か所 更新しました")


def start_sheet_update():
    """スプシの統計のタブを、⚙設定 に合わせて裏で新しい版にする (記録はそのまま進む)"""
    import threading

    def run():
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent / "tools"))
            import dashboard
            dashboard.auto_update(lambda m: say("スプシ", m))
        except BaseException as e:  # sheets.call は送れないと SystemExit を出す
            say("スプシ", f"統計のタブの自動更新ができませんでした ({type(e).__name__}: {e})。記録には影響ありません")

    threading.Thread(target=run, daemon=True, name="sheet-update").start()


def sheets_tool(cfg, upload: bool, csv_path: str | None = None, sheet: str | None = None, start: int = 1):
    import csv
    gs, columns = dict(cfg.get("google_sheets", {})), cfg["columns"]
    if sheet:
        gs["worksheet"] = sheet  # 別のシート (なければ作られる) に送る
    sink = AppsScriptSink(gs, columns)
    res = sink.send([])  # 行なし = 見出しだけ作る
    print(f"[Sheets] 応答: {res.strip()[:200]}")
    if not res.strip().startswith("ok"):
        return 1
    print("[Sheets] 接続OK")
    if upload:
        from splalog import records
        path = Path(csv_path) if csv_path else (ROOT / cfg["csv_path"] if cfg.get("csv_path") else records.PATH)
        if path.resolve() == records.PATH.resolve():
            rows = records.load(records.APP)[1]  # アプリの記録だけ (録画から足した試合は「過去の録画」へ)
        else:
            with open(path, encoding="utf-8-sig", newline="") as f:
                rows = list(csv.reader(f))[1:]
        # もうシートにある試合 (日時が同じ行) は送らない (送り直しで同じ試合が2行にならないように)
        from splalog.sinks import date_key
        try:
            have = {date_key(c[0]) for c in sink.dates()[1:] if c and c[0]}
        except Exception as e:  # 古いスクリプト (読む仕組みが無い) → 今までどおり全部送る
            have = set()
            print(f"[Sheets] シートにある試合を確かめられないので、全部送ります ({e})")
        skipped = 0
        for i, row in enumerate(rows, 1):
            if i < start:
                continue
            if row and date_key(row[0]) in have:
                skipped += 1
                continue
            for attempt in range(5):
                try:
                    print(f"  {i}/{len(rows)}: {sink.send(row).strip()[:40]}", flush=True)
                    break
                except Exception as e:  # 時間切れなど → 少し待って送り直す
                    print(f"  {i}/{len(rows)}: 失敗 ({e}) → 送り直します", flush=True)
                    time.sleep(5 * (attempt + 1))
            else:
                print(f"[Sheets] {i}行目で止まりました。--start {i} で続きから送れます")
                return 1
        print(f"[Sheets] {len(rows) - skipped}行 送りました (もうシートにあった {skipped}試合は送っていません)")


def main():
    ap = argparse.ArgumentParser(description="スプラトゥーン戦績自動記録")
    ap.add_argument("--device", help="カメラ番号 (省略時は config / OBSを自動検出)")
    ap.add_argument("--video", help="動画ファイルを解析する")
    ap.add_argument("--csv", help="記録するCSV (省略時は config の csv_path)")
    ap.add_argument("--until", type=float, help="動画の何秒目まで解析するか")
    ap.add_argument("--from", dest="start_sec", type=float, default=0, help="動画の何秒目から解析するか")
    ap.add_argument("--preview", action="store_true", help="認識の様子を表示")
    ap.add_argument("--no-sheets", action="store_true", help="Googleスプレッドシートに書かない")
    ap.add_argument("--list-devices", action="store_true")
    ap.add_argument("--test-sheets", action="store_true", help="スプレッドシートに繋がるか確認 (見出し行だけ作る)")
    ap.add_argument("--start", type=int, default=1, help="--upload-csv で何行目から送るか (途中で止まったとき用)")
    ap.add_argument("--sheet", help="--upload-csv で送り先にするシート名 (省略時は config の worksheet)")
    ap.add_argument("--upload-csv", action="store_true", help="CSVにたまった記録をスプレッドシートへまとめて送る")
    ap.add_argument("--reread", metavar="CSV", help="ラベル付けのあと、CSVの各試合をリザルト画面のスクショから読み直す")
    args = ap.parse_args()
    setup_log()

    if args.list_devices:
        for i, name in list_devices():
            print(f"  {i}: {name}")
        return

    cfg = load_config()
    if args.reread:
        return reread(cfg, args.reread)
    if args.test_sheets or args.upload_csv:
        return sheets_tool(cfg, args.upload_csv, args.csv, args.sheet, args.start)
    if not args.video and not single_instance():  # ライブ記録は1つだけ (動画の解析はいくつでも同時にできる)
        return 0
    if not args.video:
        yield_to_obs()
    readers = build_readers(load_profile(), cfg.get("my_name") or None)
    if not readers:
        print("まだ画面の登録がありません。README の「初回セットアップ」を見て calibrate.py で登録してください。")
        if not args.preview:
            return
        print("(--preview なのでスクショ撮影用に起動します: S キーで snaps/ に保存)")

    win = None
    if args.preview:
        # 映像とログを1つの窓に出す (print はファイル/黒い画面と、窓の両方に出る)
        from splalog.window import PreviewWindow, Tee
        win = PreviewWindow()
        sys.stdout, sys.stderr = Tee(sys.stdout, win), Tee(sys.stderr, win)

    columns = cfg["columns"]
    from splalog import account, records
    say("起動", f"アカウント: {account.NAME} (記録の場所: {account.rel(account.DIR)})")
    sinks = [CsvSink(args.csv or cfg.get("csv_path") or account.rel(records.PATH), columns)]
    gs = cfg.get("google_sheets", {})
    if gs.get("enabled") and not args.no_sheets:
        try:
            if gs.get("method", "apps_script") == "apps_script":
                sinks.append(AppsScriptSink(gs, columns))
                if not args.video:
                    start_sheet_update()
            else:
                sinks.append(SheetsSink(gs, columns))
        except Exception as e:
            say("注意", f"スプシにつながりません: {e}  → 手元のファイル (records.csv) にだけ記録します")

    def on_match(row):
        for s in sinks:
            try:
                s.write(row)
            except Exception as e:
                say("注意", f"書き込めませんでした ({type(s).__name__}): {e}")

    clock = None
    if args.video:
        # OBSの録画ファイル名 (例 2026-03-18 21-35-31.mp4) から録画開始日時を読む
        import re
        from datetime import timedelta
        from pathlib import Path
        m = re.search(r"(\d{4})-(\d{2})-(\d{2})[ _](\d{2})-(\d{2})-(\d{2})", Path(args.video).name)
        if m:
            start = datetime(*map(int, m.groups()))
            clock = lambda t: start + timedelta(seconds=t)
    tracker = MatchTracker(readers, cfg, on_match, clock)
    cap_cfg = cfg.get("capture", {})
    src = Source(device=args.device or cap_cfg.get("device", "auto"), video=args.video,
                 width=cap_cfg.get("width", 1920), height=cap_cfg.get("height", 1080),
                 fps=cap_cfg.get("analyze_fps", 4), start_sec=args.start_sec)
    say("待機", "見張りを始めました。試合が始まるのを待っています (止めるときはウィンドウの × か Q キー)")
    # 勝敗が出てからしばらくは速く見る (XP の画面は 0.1 秒ほどで消えることがある)
    slow_fps, fast_fps = float(cap_cfg.get("analyze_fps", 4)), float(cap_cfg.get("fast_fps", 15))

    def run_loop():
        cur_fps = slow_fps
        try:
            for frame, t in src:
                if args.until and t > args.until:
                    break
                scene = tracker.feed(frame, t) if readers else None
                want = fast_fps if t < tracker.fast_until else slow_fps
                if want != cur_fps:
                    src.set_fps(want)
                    cur_fps = want
                if win is not None:
                    if win.closed:
                        break
                    win.show(draw_overlay(frame, readers, scene, tracker.status))
                    key = ""
                    while not win.keys.empty():
                        key = win.keys.get_nowait() or key
                    if key in ("q", ""):
                        win.close()
                        break
                    if key == "s":
                        p = ROOT / "snaps" / (datetime.now().strftime("%Y%m%d_%H%M%S_%f") + ".png")
                        imwrite(p, frame)
                        say("スクショ", f"snaps に保存しました: {p.relative_to(ROOT).as_posix()}")
        except KeyboardInterrupt:
            pass
        except Exception:
            import traceback
            traceback.print_exc()
            raise
        finally:
            tracker.close()
            src.release()
            for s in sinks:
                if hasattr(s, "flush"):
                    s.flush()
            say("終了", "終了しました")

    if win is not None:
        win.run(run_loop)  # 窓を閉じるまで戻らない (映像の処理は別のスレッド)
    else:
        run_loop()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:
        import traceback
        traceback.print_exc()
        if getattr(setup_log, "gui", False):
            import ctypes  # 黒い画面なしで起動したときは、エラーを小さな画面で知らせる
            ctypes.windll.user32.MessageBoxW(None, f"SplaLog が止まりました:\n{e}\n\n詳しくは logs/app.log を見てください。", "SplaLog", 0x10)
        sys.exit(1)
