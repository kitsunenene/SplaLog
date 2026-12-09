"""手元の全記録 アカウント/<名前>/records.csv (アカウントごとに1つのファイル)。

列はシートと同じ見出し + 最後に「記録元」:
  アプリ = app.py がその場で記録した試合 (シート「試合記録」に写る)
  録画   = あとから録画を読んで足した試合 (tools/archive.py が扱う。シート「過去の録画」に写る)
"""
from __future__ import annotations

import csv
import os
import shutil

from . import account

PATH = account.DIR / "records.csv"
SRC = "記録元"
APP = "アプリ"
VIDEO = "録画"


def _read_all():
    if not PATH.exists():
        return [], []
    with open(PATH, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))
    if not rows:
        return [], []
    hdr, body = rows[0], rows[1:]
    if SRC not in hdr:  # 古い形 (記録元の列が無い) → 全部アプリの記録とみなす
        hdr = hdr + [SRC]
        body = [r + [APP] for r in body]
    return hdr, body


def load(source: str | None = None):
    """→ (見出し (記録元を除く), 行のリスト)。source を渡すとその記録元の行だけ。日時順"""
    hdr, body = _read_all()
    if not hdr:
        return [], []
    i = hdr.index(SRC)
    out = [r[:i] + r[i + 1:] for r in body if source is None or (r[i] if i < len(r) else "") == source]
    return hdr[:i] + hdr[i + 1:], sorted(out, key=lambda r: r[0] if r else "")


def save(source: str, hdr: list, rows: list, backup: str | None = None):
    """source の行を rows で置き換えて書き直す (ほかの記録元の行はそのまま)。backup を渡すと前の版を records.csv.bak_<backup> に残す"""
    old_hdr, body = _read_all()
    if backup and PATH.exists():
        shutil.copy(PATH, PATH.with_suffix(f".csv.bak_{backup}"))
    keep = []
    if old_hdr:
        i = old_hdr.index(SRC)
        cols = old_hdr[:i] + old_hdr[i + 1:]
        for r in body:
            if (r[i] if i < len(r) else "") != source:
                d = dict(zip(cols, r[:i] + r[i + 1:]))
                keep.append([d.get(h, "") for h in hdr] + [r[i]])
    rows = sorted(rows, key=lambda r: r[0] if r else "")
    allrows = sorted(keep + [list(r) + [source] for r in rows], key=lambda r: r[0] if r else "")
    PATH.parent.mkdir(parents=True, exist_ok=True)
    # 別の名前に書いてから置き換える (書いている途中で落ちても、全記録のファイルが途中で切れない)
    tmp = PATH.with_suffix(".csv.tmp")
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:  # Excelで文字化けしないBOM付き
        w = csv.writer(f)
        w.writerow(list(hdr) + [SRC])
        w.writerows(allrows)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, PATH)
    return rows


def append(hdr: list, row: list, source: str = APP):
    """1行足す (アプリが1試合ごとに使う)"""
    PATH.parent.mkdir(parents=True, exist_ok=True)
    old_hdr, _ = _read_all()
    raw = PATH.open(encoding="utf-8-sig").readline() if PATH.exists() else ""
    if old_hdr and (old_hdr[:-1] != list(hdr) or SRC not in raw):
        # 見出しが変わった (config の columns を変えた) → 書き直して列をそろえる
        _, rows = load(source)
        save(source, hdr, rows + [row])
        return
    new = not PATH.exists() or not old_hdr
    with open(PATH, "a", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        if new:
            w.writerow(list(hdr) + [SRC])
        w.writerow(list(row) + [source])
