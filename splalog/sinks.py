"""記録先: CSV (必ず) と Google スプレッドシート (別スレッドで送信・失敗したら再送)"""
from __future__ import annotations

import csv
import queue
import threading
import time

from .vision import ROOT


class CsvSink:
    def __init__(self, path: str, columns: dict):
        self.path = ROOT / path
        self.columns = columns

    def write(self, match: dict):
        from . import records
        if self.path.resolve() == records.PATH.resolve():  # 全記録のファイル → 記録元「アプリ」として足す
            records.append(list(self.columns.keys()), to_row(match, self.columns))
            print(f"【記録】CSV に書きました: {self.path.relative_to(ROOT).as_posix() if self.path.is_relative_to(ROOT) else self.path}")
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        new = not self.path.exists()
        with open(self.path, "a", newline="", encoding="utf-8-sig") as f:  # Excelで文字化けしないBOM付き
            w = csv.writer(f)
            if new:
                w.writerow(list(self.columns.keys()))
            w.writerow(to_row(match, self.columns))
        print(f"【記録】CSV に書きました: {self.path.relative_to(ROOT).as_posix() if self.path.is_relative_to(ROOT) else self.path}")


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
        print(f"【スプシ】つながりました: {sh.title} / {title}")

    def write(self, match: dict):
        self.q.put(to_row(match, self.columns))

    def _worker(self):
        while True:
            row = self.q.get()
            for attempt in range(6):
                try:
                    self.ws.append_row(row, value_input_option="USER_ENTERED")
                    print(f"【記録】スプシに書きました (シート「{self.ws.title}」)")
                    break
                except Exception as e:  # ネットワーク・API制限など
                    wait = 5 * 2 ** attempt
                    print(f"【スプシ】送れませんでした ({e})。{wait}秒後にもう一度送ります")
                    time.sleep(wait)
            else:
                print("【注意】スプシに送れませんでした。記録は手元のファイル (records.csv) に残っています")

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
        print(f"【起動】スプシのシート「{self.sheet}」に書きます")

    def _post(self, payload: dict) -> str:
        data = self._json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = self._req.Request(self.url, data=data, headers={"Content-Type": "application/json"})
        with self._req.urlopen(req, timeout=30) as r:
            return r.read().decode("utf-8", "replace")

    def send(self, row: list) -> str:
        return self._post({"token": self.token, "sheet": self.sheet,
                           "header": list(self.columns.keys()), "row": row})

    def write(self, match: dict):
        self.q.put((to_row(match, self.columns), True))

    def update(self, match: dict):
        """試合の途中経過 (勝敗が出たあと、画面を読むたび)。同じ試合の行があれば上書き、無ければ書き足す。
        試合が確定したら write で確定版に上書きする"""
        self.q.put((to_row(match, self.columns), False))

    def _ops(self, ops: list) -> list:
        res = self._json.loads(self._post({"token": self.token, "ops": ops}))
        if not all(r.get("ok") for r in res):
            raise RuntimeError(str(res)[:200])
        return [r.get("result") for r in res]

    def _upsert(self, row: list) -> str:
        """1列目 (日時) が同じ行があればその行を書き換え、無ければ書き足す"""
        import re

        def nums(v):  # 「2026-12-05 09:00:00」と表示の「2026-12-05 9:00:00」を同じとみなす
            return tuple(int(x) for x in re.findall(r"\d+", str(v)))
        key = nums(row[0])
        col = self._ops([{"op": "get", "sheet": self.sheet, "a1": "A1:A"}])[0] if len(key) >= 5 else []
        for i in range(len(col) - 1, 0, -1):
            if col[i] and nums(col[i][0]) == key:
                self._ops([{"op": "values", "sheet": self.sheet, "row": i + 1, "col": 1, "values": [row]}])
                return "ok"
        return self.send(row)

    def _superseded(self, row: list) -> bool:
        """同じ試合の新しい版がもう待っている (古い途中経過は送らなくてよい)"""
        with self.q.mutex:
            return any(r[0] == row[0] for r, _ in self.q.queue)

    def _worker(self):
        while True:
            row, final = self.q.get()
            if not final and self._superseded(row):
                self.q.task_done()
                continue
            for attempt in range(6):
                try:
                    try:
                        res = self._upsert(row)
                    except Exception as e:  # 上書きできなかったら、今までどおり書き足す (確定版だけ)
                        if not final:
                            raise
                        print(f"【スプシ】仮に書いた行を上書きできないので、新しい行に書きます ({e})")
                        res = self.send(row)
                    if res.strip().startswith("ok"):
                        print(f"【記録】スプシに書きました (シート「{self.sheet}」)" if final
                              else "【スプシ】勝ち負けが出たので仮に書きました (試合が確定したら書き直します)")
                        break
                    print(f"【注意】スプシのスクリプトに断られました (合言葉の違いなど): {res[:200]}")
                    break  # 合言葉違いなどは再送しても同じ
                except Exception as e:
                    if not final:
                        print(f"【スプシ】仮の書き込みを送れませんでした ({e})。試合が確定したときにまた送ります")
                        break
                    wait = 5 * 2 ** attempt
                    print(f"【スプシ】送れませんでした ({e})。{wait}秒後にもう一度送ります")
                    time.sleep(wait)
            else:
                print("【注意】スプシに送れませんでした。記録は手元のファイル (records.csv) に残っています")
            self.q.task_done()

    def flush(self, timeout: float = 30):
        end = time.time() + timeout
        while self.q.unfinished_tasks and time.time() < end:
            time.sleep(0.2)
