"""スプレッドシートの Apps Script (apps_script.gs) に ops を送る共通の部品と、手元の全記録 (data/records.csv の記録元「録画」の行) の読み書き。
tools/ の各スクリプトから使う。"""
import json
import time
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
import sys  # noqa: E402
sys.path.insert(0, str(ROOT))
from splalog import records  # noqa: E402

RECORDS = records.PATH
ARCHIVE = "過去の録画"  # 手元の全記録を写すシート


def config():
    from splalog import settings  # 見本に増えた列 (順位など) は自分の config.yaml に無くても足して使う
    return settings.load()


def call(ops, quiet=False):
    """ops をまとめて送り、それぞれの結果 ({ok, result | error}) を返す。つながらなければ少し待って送り直す"""
    gs = config()["google_sheets"]
    data = json.dumps({"token": gs["token"], "ops": ops}, ensure_ascii=False).encode()
    for a in range(4):
        try:
            req = urllib.request.Request(gs["apps_script_url"], data=data, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=300) as r:
                txt = r.read().decode()
            res = json.loads(txt)
            if not quiet:
                for op, x in zip(ops, res):
                    if not x.get("ok"):
                        print("  失敗:", op.get("op"), op.get("sheet") or op.get("name"), op.get("a1", ""), x.get("error"), flush=True)
            return res
        except json.JSONDecodeError:
            raise SystemExit("Apps Script が新しい版になっていません (応答: " + txt[:100] + ")")
        except Exception as e:
            print("  再送", e, flush=True)
            time.sleep(5 * (a + 1))
    raise SystemExit("送れませんでした")


def send(ops, chunk=60):
    """たくさんの ops を chunk 個ずつ送る"""
    for i in range(0, len(ops), chunk):
        call(ops[i:i + chunk])


def sheet_names():
    return call([{"op": "list"}])[0]["result"]


def write_rows(sheet, rows, chunk=100):
    """シートを空にして rows (見出し行を含む) を書き、見出しを太字・固定にする"""
    call([{"op": "reset", "name": sheet, "rows": len(rows) + 10}])
    for i in range(0, len(rows), chunk):
        part = rows[i:i + chunk]
        w = max(len(x) for x in part)
        call([{"op": "values", "sheet": sheet, "row": i + 1, "col": 1, "values": [x + [""] * (w - len(x)) for x in part]}])
    call([{"op": "format", "sheet": sheet, "a1": "1:1", "bold": True}, {"op": "freeze", "sheet": sheet, "rows": 1}])


# ---- 手元の全記録 ----
def load_records():
    """録画から足した記録 → (見出し, 行のリスト)。アプリの記録は入らない"""
    return records.load(records.VIDEO)


def save_records(hdr, rows, backup=None):
    """録画から足した記録を書き直す (日時順。アプリの記録はそのまま)。backup を渡すと前の版を records.csv.bak_<backup> に残す"""
    return records.save(records.VIDEO, hdr, rows, backup)


def upload_archive():
    """録画から足した記録をシート「過去の録画」に書き直す"""
    hdr, rows = load_records()
    write_rows(ARCHIVE, [hdr] + rows)
    print(f"「{ARCHIVE}」に書きました", len(rows), "試合", flush=True)
