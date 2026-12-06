"""アカウントごとのフォルダ。

ゲームのアカウント (メイン・サブなど) ごとに、記録・名簿・名前のお手本・スクショを分けて置く:
  アカウント/<名前>/records.csv      全記録
  アカウント/<名前>/roster.json      見た名前の名簿
  アカウント/<名前>/shots/           リザルトのスクショ (git には入れない)
  アカウント/<名前>/reads/           録画を読んだ結果
  アカウント/<名前>/library/         名前のお手本 (scoreboard.name・member_plate) と字の辞書 glyphs.pkl
  アカウント/<名前>/unknown/         名前の、まだラベルの無い見本

ブキ・ステージ・ルールのお手本や画面判定はゲーム共通なので、今まで通り library/ templates/ を全アカウントで使う。
どのアカウントかは config.yaml の account: で決める (環境変数 SPLALOG_ACCOUNT があればそちらを優先)。
"""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT = "メイン"
PER_ACCOUNT_LIBS = {"scoreboard.name", "member_plate"}  # 人の名前のお手本 (フレンドが変わるとまったく別になる)


def _name() -> str:
    env = os.environ.get("SPLALOG_ACCOUNT")
    if env:
        return env
    try:
        import yaml
        cfg = yaml.safe_load(open(ROOT / "config.yaml", encoding="utf-8")) or {}
        return str(cfg.get("account") or DEFAULT)
    except Exception:
        return DEFAULT


NAME = _name()
DIR = ROOT / "アカウント" / NAME

# アカウント/ は、各自が自分の記録を GitHub などにバックアップする「記録用のリポジトリ」にできる。
# そのとき大きいスクショと、ラベル待ちの見本は送らないように、.gitignore を用意しておく
_IGNORE = ROOT / "アカウント" / ".gitignore"
try:
    if not _IGNORE.exists():
        _IGNORE.parent.mkdir(parents=True, exist_ok=True)
        _IGNORE.write_text("# 記録用のリポジトリに入れないもの (大きい・あとで作り直せる)\n*/shots/\n*/unknown/\n", encoding="utf-8")
except OSError:
    pass


def lib_dir(key: str) -> Path:
    return (DIR / "library" if key in PER_ACCOUNT_LIBS else ROOT / "library") / key


def unk_dir(key: str) -> Path:
    return (DIR / "unknown" if key in PER_ACCOUNT_LIBS else ROOT / "unknown") / key


def unk_roots() -> list[Path]:
    """ラベル待ちの見本があるフォルダ (共通のものと、このアカウントのもの)"""
    return [ROOT / "unknown", DIR / "unknown"]


def rel(p: Path) -> str:
    """記録に書く用の、このフォルダからの相対パス (/ 区切り)"""
    try:
        return p.resolve().relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        return str(p).replace("\\", "/")
