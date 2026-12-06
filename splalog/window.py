"""プレビューのウィンドウ: 左に映像 (読んでいる場所の枠つき)、右にログ (黒い画面と同じ表示) を1つの窓に出す

映像の処理は別のスレッドで動かし、この窓は画面の更新だけをする (tkinter は Python に付いているので追加のインストールは要らない)。
ログの中のスクショのファイル名はクリックで開ける。
"""
from __future__ import annotations

import os
import queue
import re
import sys
import threading

from .vision import ROOT

MAX_LINES = 3000
_SHOT = re.compile(r"[^\s;'\"]+\.(?:jpg|png)")
_TAGS = [  # (正規表現, タグ) 上から順に、行に色を付ける
    (re.compile(r"^【試合確定】"), "match"),
    (re.compile(r"^【注意】|Traceback|Error"), "error"),
    (re.compile(r"^【スクショ】"), "shot"),
    (re.compile(r"^【(記録|スプシ)】"), "sheet"),
    (re.compile(r"^【判断】"), "think"),
    (re.compile(r"^【(試合開始|試合中|試合終了|判定|結果|リプレイ)】"), "scene"),
]


class Tee:
    """print の出力を、もとの出力先 (ファイルや黒い画面) とウィンドウの両方に送る"""

    def __init__(self, orig, win: "PreviewWindow"):
        self.orig, self.win = orig, win

    def write(self, s):
        if self.orig is not None:
            try:
                self.orig.write(s)
            except Exception:
                pass
        self.win.log(s)
        return len(s)

    def flush(self):
        if self.orig is not None:
            try:
                self.orig.flush()
            except Exception:
                pass


class PreviewWindow:
    def __init__(self, title: str = "SplaLog"):
        import tkinter as tk
        self.tk = tk
        self.lines: queue.Queue[str] = queue.Queue()
        self.keys: queue.Queue[str] = queue.Queue()
        self.frame = None  # 次に出す映像 (BGR)
        self.closed = False
        self._buf = ""

        root = self.root = tk.Tk()
        root.title(title)
        root.configure(bg="#14161b")
        try:
            root.iconbitmap(str(ROOT / "assets" / "splalog.ico"))
        except Exception:
            pass
        root.columnconfigure(1, weight=1)
        root.rowconfigure(0, weight=1)

        self.video = tk.Label(root, bg="#000000", width=960, height=540)
        self.video.grid(row=0, column=0, sticky="n", padx=(8, 4), pady=8)

        box = tk.Frame(root, bg="#14161b")
        box.grid(row=0, column=1, sticky="nsew", padx=(4, 8), pady=8)
        box.rowconfigure(0, weight=1)
        box.columnconfigure(0, weight=1)
        font = ("BIZ UDGothic", 10) if sys.platform == "win32" else ("TkFixedFont", 10)
        t = self.text = tk.Text(box, width=64, height=34, bg="#0f1115", fg="#c9ced8", insertbackground="#c9ced8",
                                font=font, wrap="char", relief="flat", padx=10, pady=8, cursor="arrow")
        sb = tk.Scrollbar(box, command=t.yview)
        t.configure(yscrollcommand=sb.set, state="disabled")
        t.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        t.tag_configure("scene", foreground="#6cb6ff")
        t.tag_configure("match", foreground="#f2c46d")
        t.tag_configure("error", foreground="#ff7b72")
        t.tag_configure("sheet", foreground="#7ee2a8")
        t.tag_configure("shot", foreground="#d2a8ff")
        t.tag_configure("think", foreground="#8b93a3")
        t.tag_configure("link", underline=True)
        t.tag_bind("link", "<Enter>", lambda e: t.configure(cursor="hand2"))
        t.tag_bind("link", "<Leave>", lambda e: t.configure(cursor="arrow"))
        t.tag_bind("link", "<Button-1>", self._open_shot)

        tk.Label(root, text="S = スクショを snaps/ に保存　/　Q か × = 終了　/　ログの紫のファイル名はクリックで開く",
                 bg="#14161b", fg="#8d90a0", font=(font[0], 9)).grid(row=1, column=0, columnspan=2, sticky="w", padx=10, pady=(0, 6))

        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<Key>", lambda e: self.keys.put((e.char or "").lower()))

    # ---- 別スレッドから呼んでよいもの ----
    def log(self, s: str):
        self.lines.put(s)

    def show(self, bgr):
        self.frame = bgr

    def close(self):
        self.closed = True

    # ---- 窓のスレッド ----
    def run(self, worker):
        """worker (映像の処理) を別スレッドで動かして、窓を出す。窓が閉じられるまで戻らない"""
        self.thread = threading.Thread(target=worker, daemon=True)
        self.thread.start()
        self._tick()
        self.root.mainloop()
        self.closed = True
        self.thread.join(timeout=10)

    def _tick(self):
        if self.closed and not self.thread.is_alive():
            self.root.destroy()
            return
        self._drain()
        f, self.frame = self.frame, None
        if f is not None:
            from PIL import Image, ImageTk
            self._img = ImageTk.PhotoImage(Image.fromarray(f[:, :, ::-1]))
            self.video.configure(image=self._img, width=f.shape[1], height=f.shape[0])
        self.root.after(40, self._tick)

    def _drain(self):
        got = []
        try:
            while True:
                got.append(self.lines.get_nowait())
        except queue.Empty:
            pass
        if not got:
            return
        self._buf += "".join(got)
        *done, self._buf = self._buf.split("\n")
        if not done:
            return
        t = self.text
        at_end = t.yview()[1] > 0.999
        t.configure(state="normal")
        for line in done:
            tag = next((tg for rx, tg in _TAGS if rx.search(line)), None)
            start = t.index("end-1c")
            t.insert("end", line + "\n", (tag,) if tag else ())
            for m in _SHOT.finditer(line):
                t.tag_add("link", f"{start}+{m.start()}c", f"{start}+{m.end()}c")
        n = int(t.index("end-1c").split(".")[0])
        if n > MAX_LINES:
            t.delete("1.0", f"{n - MAX_LINES}.0")
        t.configure(state="disabled")
        if at_end:
            t.see("end")

    def _open_shot(self, e):
        t = self.text
        rng = t.tag_prevrange("link", f"@{e.x},{e.y}+1c")
        if not rng:
            return
        path = t.get(*rng)
        p = (ROOT / path) if not os.path.isabs(path) else path
        try:
            os.startfile(str(p))  # Windows の写真アプリなどで開く
        except Exception as ex:
            self.log(f"[スクショ] 開けません: {p} ({ex})\n")
