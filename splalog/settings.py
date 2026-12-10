"""config.yaml を読む。

アプリが新しくなって config.example.yaml の columns: に列が増えたとき、自分の config.yaml に無い列は
自動で足して使う (config.yaml は書き換えない)。足したくない列は config.yaml の columns_skip: に
項目の名前 (例 [xrank]) を書いておく。
"""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def add_new_columns(cfg: dict) -> list[str]:
    """見本 (config.example.yaml) にあって自分の columns に無い列を、見本の並びの位置に足す。足した列の見出しを返す"""
    cols = cfg.get("columns")
    if not isinstance(cols, dict) or not cols:
        return []
    try:
        ex = (yaml.safe_load(open(ROOT / "config.example.yaml", encoding="utf-8")) or {}).get("columns") or {}
    except Exception:
        return []
    have = set(cols.values())
    skip = set(cfg.get("columns_skip") or [])
    items, added, prev = list(cols.items()), [], None
    for title, field in ex.items():
        if field not in have and field not in skip and title not in cols:
            # 見本で1つ前の列の後ろに入れる (無ければ最後)
            pos = next((i + 1 for i, (_, f) in enumerate(items) if f == prev), len(items))
            items.insert(pos, (title, field))
            added.append(title)
        prev = field
    if added:
        cfg["columns"] = dict(items)
    return added


def load() -> dict:
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    add_new_columns(cfg)
    return cfg
