"""名前を読むための字のお手本を、ゲームの字体のフォントから作る

  python tools/font_glyphs.py <フォント.otf>

フォントで1字ずつ、リザルト表の名札と同じ大きさ・画質 (高さ32px・ぼかしあり) に描いて
library/font_glyphs.pkl に保存する。フォントのファイル自体は git に入れない (配らない)。
描く字: Sendou.ink の名前の字の一覧 (Switch のキーボードで入力できる字) + 〜 Ψ
描き方の数字は splalog/glyphocr.py の FONT_* を見る。
"""
from __future__ import annotations

import pickle
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import ImageFont  # noqa: E402

from splalog import glyphocr as G  # noqa: E402


def main():
    if len(sys.argv) != 2:
        print(__doc__)
        return 1
    font = ImageFont.truetype(sys.argv[1], round(G.FONT_SIZE * 4))
    chars = sorted({c for c, _ in G.sendou_glyphs()} | set("〜Ψ"))
    out, missing = [], []
    for c in chars:
        imgs = [G.render_font_glyph(font, c, p) for p in range(G.FONT_PHASES)]
        imgs = [g for g in imgs if g is not None]
        if not imgs:
            missing.append(c)
        out += [(c, g) for g in imgs]
    G.FONT_GLYPHS_PATH.parent.mkdir(parents=True, exist_ok=True)
    pickle.dump(out, open(G.FONT_GLYPHS_PATH, "wb"))
    print(f"{G.FONT_GLYPHS_PATH.relative_to(G.ROOT)}: {len(chars) - len(missing)}字 / {len(out)}枚")
    if missing:
        print("描けなかった字:", "".join(missing))
    return 0


if __name__ == "__main__":
    sys.exit(main())
