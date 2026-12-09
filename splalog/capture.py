"""映像の取り込み: OBS仮想カメラ (DirectShow) または動画ファイル"""
from __future__ import annotations

import os
import time

import numpy as np

import cv2
from .log import say


def list_devices() -> list[tuple[int, str]]:
    names: list[str] = []
    try:
        from pygrabber.dshow_graph import FilterGraph
        names = FilterGraph().get_input_devices()
    except Exception:
        pass
    found = []
    for i in range(max(len(names), 6)):
        cap = cv2.VideoCapture(i, cv2.CAP_DSHOW)
        if cap.isOpened():
            found.append((i, names[i] if i < len(names) else "(名前不明)"))
        cap.release()
    return found


def find_obs_camera() -> int | None:
    for i, name in list_devices():
        if "obs" in name.lower():
            return i
    return None


class Source:
    """フレームを返すイテレータ。動画ファイルは analyze_fps に合わせて間引く"""

    def __init__(self, device=None, video: str | None = None, width=1920, height=1080, fps=4, start_sec: float = 0):
        self.video = video
        self.size = (width, height)
        self.interval = 1.0 / max(0.5, fps)
        if video:
            self.cap = cv2.VideoCapture(video)
            vfps = self.cap.get(cv2.CAP_PROP_FPS) or 30
            self.step = max(1, round(vfps / fps))
            self.vfps = vfps
        else:
            if device in (None, "auto"):
                device = find_obs_camera()
                if device is None:
                    raise RuntimeError("OBS Virtual Camera が見つかりません。OBSで「仮想カメラ開始」を押してください")
            self.cap = cv2.VideoCapture(int(device), cv2.CAP_DSHOW)
            self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
            self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
            self.cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        if not self.cap.isOpened():
            raise RuntimeError(f"映像を開けません: {video or device}")
        self.frame_no = 0
        self.layout = LayoutNormalizer()
        self._layout_at = -1e9
        if video:
            fixed = os.environ.get("SPLALOG_RECT")  # ゲーム画面の範囲を決め打ちする "x,y,w,h" (配信で小さく映っている録画など)
            if fixed:
                self.layout.rect = tuple(int(v) for v in fixed.split(","))
                self.layout.update = lambda f: None
                say("起動", f"録画の中のゲーム画面の範囲 (指定): {self.layout.rect}")
            else:
                self._prescan()
            if start_sec:
                self.frame_no = int(start_sec * self.vfps)
                self.cap.set(cv2.CAP_PROP_POS_FRAMES, self.frame_no)

    def _prescan(self, n: int = 60):
        """録画の色々な場所を見て、ゲーム画面の範囲を先に決めておく"""
        total = int(self.cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        for i in range(n):
            self.cap.set(cv2.CAP_PROP_POS_FRAMES, int(total * (i + 0.5) / n))
            ok, f = self.cap.read()
            if ok:
                if (f.shape[1], f.shape[0]) != self.size:
                    f = cv2.resize(f, self.size, interpolation=cv2.INTER_AREA)
                self.layout.update(f)
        self.cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
        say("起動", f"録画の中のゲーム画面の範囲: {self.layout.rect}")

    def set_fps(self, fps: float):
        """1秒に何フレーム見るかを変える (試合のすぐ後だけ速くする、など)"""
        self.interval = 1.0 / max(0.5, fps)
        if self.video:
            self.step = max(1, round(self.vfps / fps))

    def __iter__(self):
        return self

    def __next__(self):
        """(frame, 時刻) を返す。動画では動画内の時刻を使う"""
        if self.video:
            for _ in range(self.step - 1):
                if not self.cap.grab():
                    raise StopIteration
                self.frame_no += 1
            ok, frame = self.cap.read()
            self.frame_no += 1
            if not ok:
                raise StopIteration
            t = self.frame_no / self.vfps
        else:
            start = time.time()
            ok, frame = self.cap.read()
            if not ok:
                time.sleep(0.5)
                return self.__next__()
            t = time.time()
            rest = self.interval - (t - start)
            if rest > 0:
                time.sleep(rest)
        if (frame.shape[1], frame.shape[0]) != self.size:
            frame = cv2.resize(frame, self.size, interpolation=cv2.INTER_AREA)
        if not self.video and t - self._layout_at >= 1.0:
            # 生の映像は見ながら範囲を更新。全体を見るので重い (1回 20ms ほど) → 1秒に1回だけ
            self._layout_at = t
            self.layout.update(frame)
        return self.layout.apply(frame), t

    def release(self):
        self.cap.release()


# 画面位置の登録は「ゲーム画面が (48,27) から 1824x1026 の大きさ、周りが黒い縁」の配置 (今のOBSの設定) で行っている。
# 録画によってゲーム画面の大きさ・位置が違うので、映像の中のゲーム画面の範囲を見つけて、この配置に合わせてから解析する。
REF = (48, 27, 1824, 1026)  # x, y, w, h


class LayoutNormalizer:
    """フレームごとにゲーム画面の範囲を測り、最近の中央値を使う (暗い場面や外れ値に強い)"""

    def __init__(self, keep: int = 60):
        from collections import deque
        self.rects = deque(maxlen=keep)
        self.rect = None

    def update(self, frame):
        m = frame.max(axis=2)
        xs, ys = np.nonzero(m.max(axis=0) > 30)[0], np.nonzero(m.max(axis=1) > 30)[0]
        if not len(xs) or not len(ys):
            return
        x0, x1, y0, y1 = int(xs.min()), int(xs.max()) + 1, int(ys.min()), int(ys.max()) + 1
        # ゲーム画面らしい (十分大きく、16:9 に近い) ときだけ使う
        if x1 - x0 > 0.6 * frame.shape[1] and abs((x1 - x0) / (y1 - y0) - 16 / 9) < 0.06:
            self.rects.append((x0, y0, x1 - x0, y1 - y0))
            self.rect = tuple(int(v) for v in np.median(np.array(self.rects), axis=0))

    def apply(self, frame):
        if self.rect is None:
            return frame
        x, y, w, h = self.rect
        rx, ry, rw, rh = REF
        if abs(x - rx) <= 3 and abs(y - ry) <= 3 and abs(w - rw) <= 6 and abs(h - rh) <= 6:
            return frame  # すでに基準の配置
        out = np.zeros_like(frame)
        out[ry:ry + rh, rx:rx + rw] = cv2.resize(frame[y:y + h, x:x + w], (rw, rh), interpolation=cv2.INTER_AREA)
        return out


def normalize_layout(frame):
    """1枚だけの画像用 (その画像から範囲を見つける)"""
    n = LayoutNormalizer()
    n.update(frame)
    return n.apply(frame)
