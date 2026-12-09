"""記録先: CSV (必ず) と Google スプレッドシート (別スレッドで送信・失敗したら再送)"""
from __future__ import annotations

import csv
import queue
import threading
import time

from .vision import ROOT
from .log import say


class CsvSink:
    def __init__(self, path: str, columns: dict):
        self.path = ROOT / path
        self.columns = columns

    def write(self, match: dict):
        from . import records
        if self.path.resolve() == records.PATH.resolve():  # 全記録のファイル → 記録元「アプリ」として足す
            records.append(list(self.columns.keys()), to_row(match, self.columns))
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        new = not self.path.exists()
        with open(self.path, "a", newline="", encoding="utf-8-sig") as f:  # Excelで文字化けしないBOM付き
            w = csv.writer(f)
            if new:
                w.writerow(list(self.columns.keys()))
            w.writerow(to_row(match, self.columns))


def date_key(v) -> tuple:
    """日時の見比べ用: 「2026-12-05 09:00:00」と、スプシの表示の「2026-12-05 9:00:00」を同じとみなす"""
    import re
    return tuple(int(x) for x in re.findall(r"\d+", str(v)))


def to_row(match: dict, columns: dict) -> list:
    return ["" if match.get(key) is None else match.get(key) for key in columns.values()]


class SheetsSink:
    def __init__(self, cfg: dict, columns: dict):
        import gspread

        self.columns = columns
        cred = ROOT / cfg.get("credentials", "credentials.json")
        if not cred.exists():
            raise FileNotFoundError(f"鍵ファイルがありません: {cred}")
        if not cfg.get("spreadsheet_id"):
            raise ValueError("config.yaml の google_sheets.spreadsheet_id が空です")
        gc = gspread.service_account(filename=str(cred))
        sh = gc.open_by_key(cfg["spreadsheet_id"])
        title = cfg.get("worksheet", "戦績")
        try:
            self.ws = sh.worksheet(title)
        except gspread.WorksheetNotFound:
            self.ws = sh.add_worksheet(title=title, rows=1000, cols=max(20, len(columns)))
        if not self.ws.row_values(1):
            self.ws.append_row(list(columns.keys()), value_input_option="USER_ENTERED")
        self.q: queue.Queue = queue.Queue()
        threading.Thread(target=self._worker, daemon=True).start()
        say("スプシ", f"つながりました: {sh.title} / {title}")

    def write(self, match: dict):
        self.q.put(to_row(match, self.columns))

    def _worker(self):
        while True:
            row = self.q.get()
            for attempt in range(6):
                try:
                    self.ws.append_row(row, value_input_option="USER_ENTERED")
                    break
                except Exception as e:  # ネットワーク・API制限など
                    wait = 5 * 2 ** attempt
                    say("スプシ", f"送れませんでした ({e})。{wait}秒後にもう一度送ります")
                    time.sleep(wait)
            else:
                say("注意", "スプシに送れませんでした。記録は手元のファイル (records.csv) に残っています")

    def flush(self, timeout: float = 20):
        end = time.time() + timeout
        while not self.q.empty() and time.time() < end:
            time.sleep(0.2)


class AppsScriptSink:
    """スプレッドシートに付けた Apps Script (ウェブアプリ) に送る方式。
    Google Cloud の設定や鍵ファイルが要らない。合言葉(token)が合わない送信はスクリプト側で拒否する"""

    def __init__(self, cfg: dict, columns: dict):
        import json
        import urllib.request

        self._json, self._req = json, urllib.request
        self.url = cfg.get("apps_script_url", "")
        self.token = cfg.get("token", "")
        self.sheet = cfg.get("worksheet", "戦績")
        self.columns = columns
        if not self.url.startswith("https://script.google.com/"):
            raise ValueError("config.yaml の google_sheets.apps_script_url が未設定です (README の手順を参照)")
        self.q: queue.Queue = queue.Queue()
        threading.Thread(target=self._worker, daemon=True).start()
        say("起動", f"スプシのシート「{self.sheet}」に書きます")

    def _post(self, payload: dict) -> str:
        data = self._json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = self._req.Request(self.url, data=data, headers={"Content-Type": "application/json"})
        with self._req.urlopen(req, timeout=60) as r:  # スプシのスクリプトは 30 秒以上かかることがある
            return r.read().decode("utf-8", "replace")

    def send(self, row: list) -> str:
        return self._post({"token": self.token, "sheet": self.sheet,
                           "header": list(self.columns.keys()), "row": row})

    def write(self, match: dict):
        self.q.put(to_row(match, self.columns))

    def _ops(self, ops: list) -> list:
        res = self._json.loads(self._post({"token": self.token, "ops": ops}))
        if not all(r.get("ok") for r in res):
            raise RuntimeError(str(res)[:200])
        return [r.get("result") for r in res]

    def dates(self) -> list:
        """シートの1列目 (日時) を全部"""
        return self._ops([{"op": "get", "sheet": self.sheet, "a1": "A1:A"}])[0] or []

    def _upsert(self, row: list) -> str:
        """1列目 (日時) が同じ行があればその行を書き換え、無ければ書き足す
        (時間切れで送り直したとき、スプシ側では前の分が書けていても2行にならないように)"""
        key = date_key(row[0])
        col = self.dates() if len(key) >= 5 else []
        for i in range(len(col) - 1, 0, -1):
            if col[i] and date_key(col[i][0]) == key:
                self._ops([{"op": "values", "sheet": self.sheet, "row": i + 1, "col": 1, "values": [row]}])
                return "ok"
        return self.send(row)

    def _worker(self):
        while True:
            row = self.q.get()
            for attempt in range(6):
                try:
                    try:
                        res = self._upsert(row)
                    except Exception as e:
                        if isinstance(e, OSError):
                            # 時間切れ・ネットの不調 (OSError) は書き足さずに、少し待ってもう一度上書きを試す。
                            # 時間切れでもスプシ側では書けていることがあり、書き足すと同じ試合が2行になる
                            raise
                        res = self.send(row)  # 上書きの仕組みが無い古いスクリプト: 書き足す
                    if res.strip().startswith("ok"):
                        break
                    say("注意", f"スプシのスクリプトに断られました (合言葉の違いなど): {res[:200]}")
                    break  # 合言葉違いなどは再送しても同じ
                except Exception as e:
                    wait = 5 * 2 ** attempt
                    say("スプシ", f"送れませんでした ({e})。{wait}秒後にもう一度送ります")
                    time.sleep(wait)
            else:
                say("注意", "スプシに送れませんでした。記録は手元のファイル (records.csv) に残っています")
            self.q.task_done()

    def flush(self, timeout: float = 30):
        end = time.time() + timeout
        while self.q.unfinished_tasks and time.time() < end:
            time.sleep(0.2)
