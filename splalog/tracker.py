"""試合の流れを追う状態機械

フレームごとに「どの画面か」を判定し、画面が出ている間に数フレーム読んで多数決、
画面が消えたら(または十分読めたら)その試合の記録に反映する。
勝敗が分かった後、一定時間なにも来ないか次の試合が始まったら1試合として確定する。
"""
from __future__ import annotations

import threading
import time
from datetime import datetime
from pathlib import Path

from .profile import SceneReader, vote
from .lamps import START_SEC
from .log import say, set_clock
from .vision import ROOT, imwrite


DRAW_MIN_PLAY = 30.0  # 試合の画面をこの秒数以上見ていて勝ち負けが出なかったら、無効試合 (通信切断など) とみなす (記録はしない)
NAMES_WAIT = 90.0  # 名前待ちの試合は、名前を読み終わらなくてもこの秒数 (本当の時間) で記録する


def last_stable(readings: list[dict]) -> dict:
    """数字が動く演出のある画面 (Xパワー) 用: 最後に2回以上続けて同じだった値を使う。
    すぐ飛ばされて同じ値が2回続かなかったときは、最後に読めた値を使う (スクショも残すので、あとで確かめられる)"""
    out = {}
    for k in {k for r in readings for k in r}:
        vals = [r.get(k) for r in readings]
        out[k] = None
        for i in range(len(vals) - 1, 0, -1):
            if vals[i] is not None and vals[i] == vals[i - 1]:
                out[k] = vals[i]
                break
        else:
            got = [v for v in vals if v is not None]
            if got:
                out[k] = got[-1]
    return out




_SIDES = (("味方", ["name", "name_ally1", "name_ally2", "name_ally3"]),
          ("敵", ["name_enemy1", "name_enemy2", "name_enemy3", "name_enemy4"]))
_SCENE_JA = {"start": "開始の画面", "judge": "勝ち負けの画面", "personal": "自分の成績の画面",
             "scoreboard": "リザルト表", "xpower": "Xパワーの画面", "xp_measure": "Xパワー計測の画面"}
_WEAPONS = (("味方", ["weapon", "weapon_ally1", "weapon_ally2", "weapon_ally3"]),
            ("敵", ["weapon_enemy1", "weapon_enemy2", "weapon_enemy3", "weapon_enemy4"]))


def _team_list(m: dict, groups) -> str:
    """{'name': 'いかすけ', ...} → 「味方 いかすけ, たこみ / 敵 …」 (読めなかった「?」は除く)"""
    parts = []
    for side, keys in groups:
        got = [str(m[k]) for k in keys if m.get(k) and str(m[k]).strip("?")]
        if got:
            parts.append(f"{side} " + ", ".join(got))
    return " / ".join(parts)


def _sides(m: dict, groups) -> dict:
    """{'味方': [...], '敵': [...]} (読めなかった「?」は除き、並びは気にしないので並べ替える)"""
    return {side: sorted(str(m[k]) for k in keys if m.get(k) and str(m[k]).strip("?")) for side, keys in groups}


def _side_diff(before: dict, after: dict) -> list[str]:
    """チームごとに、前の読みと今の読みの違い: ["味方 ○○ → △△", ...]"""
    from collections import Counter
    out = []
    for side in after:
        a, b = Counter(before.get(side, [])), Counter(after[side])
        gone, new = sorted((a - b).elements()), sorted((b - a).elements())
        if gone or new:
            out.append(f"{side} {', '.join(gone) or '(なし)'} → {', '.join(new) or '(なし)'}")
    return out


# ログに出した値と、確定した値を見比べる項目 (並び順は _summary と同じ)
_SAID_KEYS = (("result", ""), ("mode", "モード"), ("rule", "ルール"), ("stage", "ステージ"), ("weapon", "自分のブキ"),
              ("kill", "キル"), ("death", "デス"), ("special", "スペシャル"), ("paint", "塗り"), ("xp", "XP"))


def _summary(m: dict) -> str:
    """試合の記録を1行で: WIN / Xマッチ ガチエリア ナメロウ金属 / スプラローラー 7キル 8デス 2スペシャル / XP 2234.0"""
    where = " ".join(str(m[k]) for k in ("mode", "rule", "stage") if m.get(k))
    me = " ".join(([str(m["weapon"])] if m.get("weapon") else []) +
                  [f"{m[k]}{u}" for k, u in (("kill", "キル"), ("death", "デス"), ("special", "スペシャル")) if m.get(k) is not None])
    parts = [str(m.get("result") or "?"), where, me]
    if m.get("xp"):
        parts.append(f"XP {m['xp']}")
    return " / ".join(x for x in parts if x)


class MatchTracker:
    def __init__(self, readers: list[SceneReader], cfg: dict, on_match, clock=None):
        self.readers = readers
        m = cfg.get("match", {})
        self.flush_after = float(m.get("flush_after_sec", 40))
        self.cooldown = float(m.get("scene_cooldown_sec", 15))
        self.votes = int(m.get("votes_per_scene", 5))
        self.winner_on_top = bool(m.get("winner_on_top", True))
        self.shot_dir = cfg.get("screenshot_dir", "auto") or ""  # 空 = 保存しない
        if self.shot_dir == "auto":
            from . import account
            self.shot_dir = account.rel(account.DIR / "shots")
        self.on_match = on_match
        from .team import TeamFixer
        self.team = TeamFixer(cfg.get("team"))  # チームメンバーの名前の読み間違いを直す
        # 時刻 → 日時。録画ファイルでは「録画開始 + 経過秒」にする
        self.clock = clock or (lambda t: datetime.fromtimestamp(t))
        self._now = None  # 今のコマの時刻 (ログの時刻に使う。録画では録画の中の時刻)
        if clock:
            set_clock(lambda: self.clock(self._now) if self._now is not None else datetime.now())

        self.match: dict = {}
        self.last_flushed: dict | None = None  # 最後に記録した試合 (_ で始まる中の値も。tools/regress.py が見る)
        self.last_update = 0.0
        self.active: SceneReader | None = None
        self.active_seen_at = -1e9  # 読んでいる画面を最後に見た時刻
        self.readings: list[dict] = []
        self.seen = 0  # 今の画面が続いているフレーム数
        self.best_frame = None
        self.good_frame = None  # 今の画面で、最後に値が読めたフレーム (スクショ用)
        self.fast_until = 0.0  # この時刻までは速く見る (すぐ消える XP の画面を見逃さないため。app.py が見る)
        self.fast_window = float(m.get("fast_after_result_sec", 40))
        self.frames: list = []  # 今の画面で読んだフレーム (名前の多数決用)
        self.committed_at: dict[str, float] = {}
        # 成績・リザルト表・XP の画面は、映っている間は1回だけ読む (いったん消えてからまた出たら、また読む)。
        # リザルト表は長く映ったままなので、読み直して同じ試合を2行にしないため
        self.reread_blocked: dict[str, bool] = {}
        self.gone_since: dict[str, float] = {}
        self.status = "待機中"
        # 試合中のイカランプ (8人分のブキ)。試合が始まってから勝敗が出るまで、数秒おきに読む
        self.use_lamps = bool(m.get("lamps", True))
        self.lamp_reader = None
        self.lamp_log = None
        self.close_after_names = False  # リザルト表を読んだ → 名前を読み終わったら確定する
        self._names = None  # 裏で名前を読んでいる途中のもの (スレッド, 読んだ値, 書き込む先の試合)
        # 確定したいが名前をまだ読んでいる試合 (試合, ランプの読み, 確定の理由, いつから)。
        # 見張りは止めずに次の試合へ進み、名前を読み終わったら (または NAMES_WAIT 秒たったら) 記録する
        self._pending = None
        self.last_self_weapon = None
        self.usual_weapons = self._usual_weapons(cfg)  # 自分が最近使ったブキ {ブキ: 回数}
        self.play_first = None  # 試合中の画面を最初に見た時刻
        self.play_last = 0.0
        self.play_checked = 0.0
        # メモリープレイヤー (リプレイ) の目印。どれか1つでも見えたらリプレイ (表示を消すと右下は消え、左上も消せることがある)
        #   左上: ピンクの再生マーク / 左下: 見ている人の名前 (薄い字) / 右下: 「⊕メニュー ⊖非表示」
        # (ふつうの試合・ロビー・リザルトでは高くても 0.5 くらい、メモリープレイヤーでは 0.9〜1.0。録画で測った)
        #   左下の名前は人によって違うので、アカウントのフォルダに memory_player_name.png があるときだけ使う
        self.replay_detectors = []
        from . import account
        marks = [("左上", [95, 65, 84, 60], "templates/memory_player_icon.png", "gray"),
                 ("右下", [1503, 977, 320, 61], "templates/memory_player.png", "mask")]
        if (account.DIR / "memory_player_name.png").exists():
            marks.insert(1, ("左下", [216, 1000, 240, 34], account.rel(account.DIR / "memory_player_name.png"), "gray"))
        for name, roi, tpl, pre in marks:
            try:
                from .vision import SceneDetector
                self.replay_detectors.append(SceneDetector(name, {
                    "roi": roi, "template": tpl, "pre": pre, "threshold": 0.75, "search_pad": 24, "blur": 1.0}))
            except Exception as e:
                say("注意", f"メモリープレイヤーの目印 ({name}) を読み込めません: {e}")
        # ジャッジくんの旗 (試合の終わりの地図の画面)。左上の WIN/LOSE をワイプで隠していても勝ち負けが分かる
        self.judge_flag = None
        if m.get("judge_flag", True):
            try:
                from .judgeflag import JudgeFlag
                self.judge_flag = JudgeFlag()
            except Exception as e:
                say("注意", f"ジャッジくんの旗のお手本を読み込めません: {e}")
        self.flag_checked = 0.0
        self.flag_votes: list[tuple[float, str]] = []
        self.replay_checked = 0.0
        self.replay_seen = -1e9  # 最後にメモリープレイヤーだと決めた時刻
        # メモリープレイヤーの試合一覧・「再生しますか?」の画面 (画面の真ん中なのでワイプで隠れにくい)。
        # ボタン連打で一瞬しか映らないこともあるので、上の目印の補い
        self.replay_menus = []
        for name, roi, tpl, pre in (("一覧", [1220, 905, 200, 60], "templates/memory_player_list.png", "mask"),
                                    ("再生の確認", [800, 195, 320, 65], "templates/memory_player_confirm.png", "gray")):
            try:
                from .vision import SceneDetector
                self.replay_menus.append(SceneDetector(name, {"roi": roi, "template": tpl, "pre": pre,
                                                              "threshold": 0.8, "search_pad": 24}))
            except Exception as e:
                say("注意", f"メモリープレイヤーの画面のお手本 ({name}) を読み込めません: {e}")
        self.replay_menu_at = -1e9  # 最後にメモリープレイヤーの一覧・確認の画面を見た時刻
        # 「再生する!」を押すと約2秒暗転して、すぐ開始の画面になる。一覧から戻って本物の試合を始めるときは
        # ロビーとマッチングを通るので、この並び (一覧・確認 → 暗転 → 開始の画面) にはならない
        self.replay_dark_at = -1e9  # 一覧・確認の画面のすぐあとの暗転を、最後に見た時刻
        self.replay_hits: list[float] = []  # 目印を見た時刻 (20秒以内に3回見たらメモリープレイヤー)

    @staticmethod
    def _usual_weapons(cfg: dict) -> dict:
        """記録の CSV から、自分のブキを最近100試合ぶん数える (リザルト表が出なかった試合で、どの味方ランプが自分か決める用)"""
        col = next((h for h, k in cfg.get("columns", {}).items() if k == "weapon"), None)
        counts: dict = {}
        if not col:
            return counts
        try:
            from . import records
            hdr, rows = records.load()  # アプリの記録も録画の記録も (日時順)
        except OSError:
            return counts
        if col not in hdr:
            return counts
        i = hdr.index(col)
        for r in rows[-100:]:
            w = r[i] if i < len(r) else ""
            if w:
                counts[w] = counts.get(w, 0) + 1
        return counts

    # ---- 1フレーム処理 ----
    def feed(self, frame, now: float | None = None) -> str | None:
        now = time.time() if now is None else now
        self._now = now
        self._take_names(wait=0)
        if self._pending and (self._names is None or time.monotonic() - self._pending[3] > NAMES_WAIT):
            self._finish_pending()
        if self.close_after_names and self._names is None:
            # リザルト表は結果の画面の最後 (Xマッチは表が出ない)。名前を読み終わったら、もう待たずに確定する
            self._flush("リザルト表")
        scene = self._detect(frame, now)

        if self.active and scene is not self.active:
            # 1コマだけ見えなかったときは、まだ終わりにしない (Xパワーの画面は出てくる途中で
            # 一瞬外れることがあり、そこで確定すると数字が増える前の値になる。一度確定した画面は読み直さない)
            if scene is not None or now - self.active_seen_at >= 0.5:
                self._commit(now)
        if scene:
            self.active_seen_at = now
            if self.active is None:
                self.active, self.readings, self.seen, self.frames = scene, [], 0, []
                self.good_frame = None
                if scene.starts_match:
                    self._flush("次の試合が始まった")
                    self.match = {"datetime": self.clock(now).strftime("%Y-%m-%d %H:%M:%S"), "_t": now}
                    self.lamp_log = None
                    if now - self.replay_dark_at < 3:
                        self.match["_replay"] = True
                        say("リプレイ", "メモリープレイヤーで「再生する」→ 暗転 → すぐ開始の画面になったので、"
                                       "リプレイの試合です。記録しません")
            self.seen += 1
            votes = int(scene.spec.get("votes", self.votes))
            if self.seen > scene.settle_frames and len(self.readings) < votes:
                if not self.readings:
                    say("判定", f"{_SCENE_JA.get(scene.name, scene.name)} 判定中…")
                self.readings.append(scene.read(frame))
                self.best_frame = frame
                if any(v is not None for k, v in self.readings[-1].items() if not k.startswith("_")):
                    self.good_frame = frame
                if scene.rows:
                    self.frames.append(frame)
            if len(self.readings) >= votes:
                self._commit(now)

        if self.replay_menus and scene is None:
            try:
                # 一覧・確認の画面のすぐ (3秒以内) あとの暗転。暗転が続く間は時刻を更新する
                if now - self.replay_menu_at < 3 or now - self.replay_dark_at < 1:
                    import cv2
                    # 画面の真ん中だけで見る (隅のワイプやロード中のマークで明るさが変わらないように)
                    if (cv2.cvtColor(frame[270:810, 480:1440], cv2.COLOR_BGR2GRAY) < 30).mean() > 0.9:
                        self.replay_dark_at = now
                if any(d.detect(frame) for d in self.replay_menus):
                    if now - self.replay_menu_at > 30:
                        say("リプレイ", "メモリープレイヤーの一覧の画面です (このあと「再生する」で暗転してすぐ始まった試合は記録しません)")
                    self.replay_menu_at = now
                    m = self.match
                    if m and m.get("result") and not m.get("_replay")                             and not ({"personal", "scoreboard"} & m.get("_scenes", set())):
                        # 勝ち負けのあと、自分の成績もリザルト表も出ないまま一覧に戻った = 今見ていたのはリプレイ
                        # (本物の試合は、成績の画面を通ってロビーに戻る)
                        m["_replay"] = True
                        say("リプレイ", "勝ち負けのあと成績の画面を通らずにメモリープレイヤーの一覧に戻ったので、"
                                       "今の試合はリプレイでした。記録しません")
            except Exception:
                pass

        if self.replay_detectors and scene is None and now - self.replay_checked >= 1.0:
            self.replay_checked = now
            try:
                if any(d.detect(frame) for d in self.replay_detectors):
                    self.replay_hits = [t for t in self.replay_hits if now - t < 20] + [now]
                if len(self.replay_hits) >= 3 and now - self.replay_hits[-1] < 1.5:
                    # リプレイを続けて見たとき (前のリプレイから30秒以内) も、新しい試合なら知らせる
                    if now - self.replay_seen > 30 or (self.match and not self.match.get("_replay")):
                        say("リプレイ", "メモリープレイヤー (リプレイ) の画面です。リプレイの試合は記録しません")
                    self.replay_seen = now
                    if self.match:
                        self.match["_replay"] = True
            except Exception:
                pass

        if self.judge_flag and scene is None and now - self.flag_checked >= 0.25 \
                and now - self.committed_at.get("judge_flag", -1e9) > 60:
            self.flag_checked = now
            try:
                r = self.judge_flag.read(frame)
                if r:
                    self.flag_votes = [(t, v) for t, v in self.flag_votes if now - t < 10] + [(now, r)]
                    last = [v for _, v in self.flag_votes[-3:]]
                    if len(last) == 3 and len(set(last)) == 1:
                        self._flag_result(r, now)
            except Exception as e:  # 旗の読み取りの失敗で記録を止めない
                say("注意", f"ジャッジくんの旗を読めませんでした ({e})。この後は旗を使いません")
                self.judge_flag = None

        if scene is None and now - self.play_checked >= 2.0:
            # 試合中の画面 (上の時計とイカランプ) を見た最初の時刻 = 試合開始ごろ。
            # 開始画面 (ルール紹介) を見逃しても、試合の開始時刻を記録できるようにする
            self.play_checked = now
            try:
                from .lamps import in_match
                if in_match(frame):
                    if self.play_first is None or now - self.play_last > 60:
                        self.play_first = now
                    self.play_last = now
            except Exception:
                pass

        if self.use_lamps and scene is None and not self.match.get("result"):
            # 開始画面を見逃して試合がまだ無いときも読んでおく (あとで勝ち負けなどを読んで試合ができたら、その試合のランプになる)
            try:
                from .lamps import LampLog, LampReader
                if self.lamp_reader is None:
                    self.lamp_reader = LampReader()
                if self.lamp_log is not None and not self.match and self.lamp_log.t0 is not None and now - self.lamp_log.seen_at > 120:
                    self.lamp_log = None  # 試合の画面のあと、試合にならないまま2分たった (ロビーに戻った・観戦をやめた) → 捨てる
                    say("判断", "試合の画面のあと、勝ち負けが出ないまま2分たちました (ロビーに戻った・観戦をやめたなど)。読んだランプは使いません")
                if self.lamp_log is None:
                    # 開始の画面を見てすぐ (60秒以内) なら、最初に見る試合の画面は本当の開始直後
                    t = self.match.get("_t")
                    self.lamp_log = LampLog(fresh=t is not None and now - t < 60 and not self.match.get("result"))
                had = self.lamp_log.t0
                self.lamp_log.add(self.lamp_reader, frame, now)
                if had is None and self.lamp_log.t0 is not None:
                    say("試合中", "試合の画面です。イカランプで8人のブキを読んでいます"
                        + ("" if self.lamp_log.fresh else " (開始の画面を見ていないので、試合の途中かもしれません。ランプの大きさも探して読みます)"))
                    self._lamps_told = False
                    self._lamps_said = None  # 「8人のブキが分かりました」で出したブキ
                    self._lamps_early = not self.lamp_log.fresh  # 途中から見始めたときは、開始直後の仮読みは無い
                if not getattr(self, "_lamps_early", True) and now - self.lamp_log.t0 > START_SEC:
                    self._lamps_early = True
                    if not self._lamps_told:
                        left = sum(not self.lamp_log.decided(i) for i in range(8))
                        say("試合中", f"開始{int(START_SEC)}秒の仮読み: {self._lamp_slots()}"
                                     f"　(まだ決まっていない{left}人は、このあとも読みます)")
                if not getattr(self, "_lamps_told", True) and all(self.lamp_log.decided(i) for i in range(8)):
                    self._lamps_told = True
                    self._lamps_said = self._lamp_weapons()
                    say("試合中", f"8人のブキが分かりました: {self._lamps_said}")
                    self._said_weapons(self._lamp_sides())
            except Exception as e:  # ランプの読み取りの失敗で記録を止めない
                say("注意", f"イカランプを読めませんでした ({e})。この後はランプを使いません")
                self.use_lamps = False

        if self.match.get("result") and now - self.last_update > self.flush_after:
            self._flush("時間経過")
        return scene.name if scene else None

    def _detect(self, frame, now) -> SceneReader | None:
        for r in self.readers:  # 別の形 (表彰が無い成績の画面など) は、決まった画面のあと決まった秒数だけ探す
            if getattr(r, "variant_windows", None):
                r.detector.on = [not after or any(now - self.committed_at.get(a, -1e9) <= sec for a in after)
                                 for after, sec in r.variant_windows]
        if self.active and self.active.detector.detect(frame):
            return self.active
        for r in self.readers:
            if r is self.active:
                continue
            if now - self.committed_at.get(r.name, -1e9) < self.cooldown:
                continue
            if r.requires and self.reread_blocked.get(r.name):
                # 一度読んだ画面: 映ったままの間は読み直さない。5秒続けて消えたら、次に出たときにまた読む
                if r.detector.detect(frame):
                    self.gone_since.pop(r.name, None)
                elif now - self.gone_since.setdefault(r.name, now) >= 5:
                    self.reread_blocked[r.name] = False
                    self.gone_since.pop(r.name, None)
                continue
            if r.detector.detect(frame):
                return r
        return None

    def _commit(self, now):
        scene, readings = self.active, self.readings
        self.active, self.readings = None, []
        if scene is None or not readings:
            return
        values = last_stable(readings) if scene.spec.get("vote") == "last" else vote(readings)
        if scene.requires:
            self.reread_blocked[scene.name] = True  # 画面が消えるまで読み直さない
        if scene.rows and values.get("_self_row") is None:
            # 自分の行の矢印が無い = リザルト表ではない (よく似た別の画面)。なかったことにする
            say("判定", "リザルト表 判定やめ (自分の行の矢印が無い = よく似た別の画面でした)")
            return
        say("判定", f"{_SCENE_JA.get(scene.name, scene.name)} 判定完了")
        self.committed_at[scene.name] = now
        self._ensure_match(now)
        flag = self.match.get("_flag_result")
        if scene.name == "judge" and flag and values.get("result") and values["result"] != flag:
            say("注意", f"ジャッジくんの旗 ({flag}) と勝ち負けの字 ({values['result']}) が違います。字のほうを記録します")
        # 自分のキル・デスなどは「自分の成績の画面」の大きな字 (画面の真ん中) を優先する。
        # リザルト表の自分の行は右下のワイプなどで隠れて読み違えることがあるので、足りない所を埋めるだけにする
        from_personal = self.match.get("_from_personal", set())
        differ = []
        for k, v in values.items():
            if v is None:
                continue
            if scene.rows and k in from_personal and self.match.get(k) is not None:
                if self.match[k] != v and not k.startswith("_"):
                    differ.append(f"{k} {self.match[k]} (表では {v})")
                continue
            self.match[k] = v
        if scene.name == "personal":
            self.match["_from_personal"] = {k for k, v in values.items() if v is not None}
        if differ:
            say("注意", "リザルト表の自分の行が自分の成績の画面と違います。成績の画面のほうを使います: " + ", ".join(differ))
        self.match.setdefault("_scenes", set()).add(scene.name)
        if scene.rows and self.best_frame is not None:
            self._start_names(scene, list(self.frames or [self.best_frame]), values)
            self.close_after_names = True
        if scene.name == "personal" and self.best_frame is not None:
            self.match["_personal_frame"] = self.best_frame  # リザルト表が保存できなかった時のスクショ用 (メモリーに置くだけ)
        if scene.name in ("judge", "personal"):
            self.fast_until = now + self.fast_window  # このあと XP の画面が一瞬だけ出ることがある
        if scene.spec.get("keep_shot") and self.shot_dir:
            # XP の画面など: リザルト表のスクショとは別に、いつも保存する (数字が読めたコマ。読めなければ最後のコマ)
            img = self.good_frame if self.good_frame is not None else self.best_frame
            if img is not None:
                path = Path(self.shot_dir) / (self.clock(now).strftime("%Y%m%d_%H%M%S") + f"_{scene.name}.jpg")
                try:
                    imwrite(ROOT / path, img)
                    self.match.setdefault("_more_shots", []).append(str(path).replace("\\", "/"))
                except Exception as e:
                    say("注意", f"スクショを保存できません: {e}")
        # 試合の画面を見ていたのに、勝ち負けの画面もジャッジくんの旗も無いままリザルト表が出た = リザルトが出る無効試合
        # → 自分の行の位置から勝ち負けを決めない (間違った勝ち負けになる)。記録しない
        if scene.name == "scoreboard" and not self.match.get("result") and self._played() and now - self.play_last < 180:
            if not self.match.get("_draw"):
                say("判断", "勝ち負けの画面もジャッジくんの旗も無いままリザルト表が出ました。無効試合なので記録しません")
            self.match["_draw"] = True
        # 自分の行の位置から勝敗を補完 (勝ったチームが上4行)。試合の画面を見ていない (途中から見始めた) とき用
        if self.winner_on_top and values.get("_self_row") is not None and not self.match.get("result") and not self.match.get("_draw"):
            self.match["result"] = "WIN" if values["_self_row"] < 4 else "LOSE"
            say("判断", f"勝ち負けの画面を見逃したので、リザルト表の自分の行の位置 ({'上 = 勝ったチーム' if values['_self_row'] < 4 else '下 = 負けたチーム'}) から {self.match['result']} とします")
        if scene.save_screenshot and self.shot_dir and self.best_frame is not None:
            name = self.clock(now).strftime("%Y%m%d_%H%M%S") + f"_{scene.name}.jpg"
            path = Path(self.shot_dir) / name
            try:
                imwrite(ROOT / path, self.best_frame)
                self.match["screenshot"] = str(path).replace("\\", "/")
            except Exception as e:  # ディスクがいっぱいなど。記録は続ける
                say("注意", f"スクショを保存できません: {e}")
        self.last_update = now
        shown = {k: v for k, v in values.items() if not k.startswith("_")}
        self.status = f"{scene.name} を読んだ: {shown}"
        self._tell(scene.name, shown)

    def _ensure_match(self, now):
        """開始画面を見逃した試合: 試合中の画面を最初に見た時刻から開始時刻を出す (ルール紹介はその約10秒前)"""
        if self.match.get("datetime"):
            return  # (ログの覚え書き _said だけ入っていることがあるので、日時があるかで見る)
        start = now
        if self.play_first is not None and now - self.play_last < 120 and now - self.play_first < 900:
            start = self.play_first - 10
        self.match = {**self.match, "datetime": self.clock(start).strftime("%Y-%m-%d %H:%M:%S"), "_t": now}
        if now - self.replay_seen < 60:  # 開始画面なしで始まった試合の直前にリプレイの目印を見た
            self.match["_replay"] = True
        if start != now:
            say("判断", f"開始の画面を見逃しました。試合中の画面を最初に見た時刻から、開始を {self.clock(start):%H:%M:%S} ごろとします")
        else:
            say("判断", "開始の画面を見逃しました。開始時刻は今の時刻にします")

    def _flag_result(self, result: str, now):
        """ジャッジくんの旗で勝ち負けが分かった (左上の WIN/LOSE の字より先に出る)"""
        self.committed_at["judge_flag"] = now
        self.flag_votes = []
        self._ensure_match(now)
        if self.match.get("result"):
            return
        self.match["result"] = self.match["_flag_result"] = result
        side = "自分のチーム (左) 側のジャッジくん" if result == "WIN" else "相手のチーム (右) 側のコジャッジくん"
        say("試合終了", f"{result}　({side}が旗を上げたので)")
        self._said("result")
        self._after_end()
        self.fast_until = now + self.fast_window
        self.last_update = now
        self.status = f"ジャッジくんの旗: {result}"

    def _after_end(self):
        """試合が終わったときに1回だけ: ランプのブキの読みを終えたことと、次に待つ画面を書く"""
        if self.match.get("_end_told"):
            return
        self.match["_end_told"] = True
        got = self._lamp_weapons()
        if got:
            if got == getattr(self, "_lamps_said", None):
                say("試合終了", "ランプのブキの読みを終えました")
            else:
                say("試合終了", f"ランプのブキの読みを終えました: {got}")
            self._said_weapons(self._lamp_sides())
        say("待機", "結果の画面 (自分の成績・リザルト表など) を待っています")

    def _said(self, *keys):
        """これらの値をログに出した (確定のときは、ここから変わった所だけ書く)"""
        said = self.match.setdefault("_said", {})
        for k in keys:
            said[k] = self.match.get(k)

    def _said_weapons(self, sides: dict):
        self.match.setdefault("_said", {})["_weapons"] = sides

    def _lamp_sides(self, log=None) -> dict:
        """ランプで読めたブキ {'味方': [...], '敵': [...]} (並べ替え済み)"""
        log = log if log is not None else self.lamp_log
        if log is None:
            return {}
        return {nm: sorted(log.best(i) for i in rng if log.has(i) and log.best(i))
                for nm, rng in (("味方", range(0, 4)), ("敵", range(4, 8)))}

    def _tell(self, name: str, v: dict):
        """読んだ画面を、ログに分かりやすく書く"""
        m = self.match
        if name == "start":
            where = " / ".join(str(v[k]) for k in ("rule", "stage") if v.get(k))
            say("試合開始", f"試合が始まりました: {where or '(ルール・ステージは読めませんでした)'}")
            self._said("rule", "stage")
            who = _team_list(v, (("味方", ["name_ally1", "name_ally2", "name_ally3"]),
                                ("敵", ["name_enemy1", "name_enemy2", "name_enemy3", "name_enemy4"])))
            if who:
                say("試合開始", f"メンバー: {who}")
        elif name == "judge":
            if not (m.get("_flag_result") and m.get("_flag_result") == v.get("result")):  # 旗で同じ勝ち負けをもう出した
                say("試合終了", f"{v.get('result') or '勝ち負けは読めませんでした'}")
            self._said("result")
            self._after_end()
        elif name == "personal":
            say("結果", "自分の成績: " + _summary({**{k: m.get(k) for k in ("mode", "rule", "stage")}, **v, "result": None})
                .removeprefix("? / ") + (f" / 塗り {v['paint']}p" if v.get("paint") is not None else ""))
            self._said("mode", "rule", "stage", "weapon", "kill", "death", "special", "paint")
        elif name == "scoreboard":
            table = _sides(v, _WEAPONS)
            lamps = m.get("_said", {}).get("_weapons")
            if not any(table.values()):
                say("結果", "リザルト表のブキは読めませんでした")
            elif lamps and any(lamps.values()):
                diff = _side_diff(lamps, table)
                say("結果", "リザルト表のブキ: " + (" / ".join(diff) + " (ランプ → リザルト表)" if diff else "ランプの読みと同じでした"))
            else:
                say("結果", f"リザルト表のブキ: {_team_list(v, _WEAPONS)}")
            self._said_weapons(table)
            if "personal" not in m.get("_scenes", set()):  # 自分の成績の画面を見逃した: 自分の行の成績を出す
                say("結果", "自分の成績 (リザルト表の自分の行): " + _summary({**{k: m.get(k) for k in ("mode", "rule", "stage", "weapon")}, **{k: v.get(k) for k in ("kill", "death", "special")}, "result": None})
                    .removeprefix("? / ") + (f" / 塗り {v['paint']}p" if v.get("paint") is not None else ""))
                self._said("mode", "rule", "stage", "weapon", "kill", "death", "special", "paint")
        elif name in ("xpower", "xp_measure"):
            if v.get("xp") is not None:
                say("結果", f"Xパワー: {v['xp']}" + ("　(計測完了)" if name == "xp_measure" else ""))
                self._said("xp")
            else:
                say("結果", "Xパワー: 計測中 (まだ数字は出ません)")
        else:
            say(name, str(v))

    def _lamp_slots(self) -> str:
        """ランプ8つの今の読み (読めていない所は「?」、まだ1回しか読めていない所は「(?)」付き)"""
        log = self.lamp_log
        def one(i):
            w = log.best(i)
            return "?" if w is None else (w if log.decided(i) else f"{w}(?)")
        return " / ".join(f"{nm} " + ", ".join(one(i) for i in rng) for nm, rng in (("味方", range(0, 4)), ("敵", range(4, 8))))

    def _lamp_weapons(self) -> str:
        """試合中にイカランプで読めたブキ (左4つ = 味方、右4つ = 敵)"""
        log = self.lamp_log
        if log is None or not log.frames:
            return ""
        side = [[log.best(i) for i in rng if log.has(i)] for rng in (range(0, 4), range(4, 8))]
        return " / ".join(f"{nm} " + ", ".join(ws) for nm, ws in zip(("味方", "敵"), side) if ws)

    def _start_names(self, scene, frames, values):
        """知らない名前を1文字ずつ読む (1回 20〜40秒ほどかかる) のは裏のスレッドで。その間も次の画面 (XP・次の試合) を見られる"""
        self._take_names(wait=60)  # 前のがまだなら待つ (2つ同時には読まない。ふつうは終わっている)
        self._finish_pending()
        vals = dict(values)

        def work():
            try:
                scene.post_read(frames, vals)
            except Exception as e:  # 文字読み取りの失敗で記録を止めない
                say("注意", f"名前を読めませんでした: {e}")

        t = threading.Thread(target=work, daemon=True)
        t.start()
        self._names = (t, vals, dict(values), self.match)

    def _take_names(self, wait: float = 0):
        """裏の名前読みが終わっていたら、読めた名前を試合に書き込む (wait 秒まで待つ)"""
        if self._names is None:
            return
        t, vals, before, match = self._names
        t.join(wait if wait > 0 else 0.0)
        if t.is_alive():
            if wait > 0:
                say("注意", "名前を読むのに時間がかかりすぎたので、読めた分だけで記録します")
            else:
                return
        self._names = None
        got = {k: v for k, v in vals.items() if not k.startswith("_") and v not in (None, "") and v != before.get(k)}
        if not got:
            return
        match.update(got)
        say("結果", "名前を読みました: " + (_team_list(match, _SIDES) or "(読めた名前はありません)"))
        match.setdefault("_said", {})["_names"] = _sides(match, _SIDES)

    def _save_fallback_shots(self, m: dict, log):
        """リザルト表のスクショが無い試合: 自分の成績の画面と、ランプの編成が分かるコマを保存する"""
        if m.get("screenshot") or not self.shot_dir or m.get("_replay"):
            return
        try:
            stamp = datetime.strptime(m["datetime"], "%Y-%m-%d %H:%M:%S").strftime("%Y%m%d_%H%M%S")
        except Exception:
            stamp = self.clock(time.time()).strftime("%Y%m%d_%H%M%S")
        paths = []
        for kind, img in (("personal", m.get("_personal_frame")),
                          ("lamps", log.shot if log is not None else None)):
            if img is None:
                continue
            path = Path(self.shot_dir) / f"{stamp}_{kind}.jpg"
            try:
                imwrite(ROOT / path, img)
                paths.append(str(path).replace("\\", "/"))
            except Exception as e:
                say("注意", f"スクショを保存できません: {e}")
        if paths:
            m["screenshot"] = " ; ".join(paths)

    def _played(self) -> bool:
        """今の試合で、試合の画面を DRAW_MIN_PLAY 秒以上見た"""
        return self.play_first is not None and self.play_last - self.play_first >= DRAW_MIN_PLAY

    def _flush(self, reason: str):
        """今の試合を終わりにする。名前をまだ読んでいるときは、見張りを止めずに「名前待ち」にして先へ進む"""
        self.close_after_names = False
        if not self.match.get("result") and self._played() and not self.match.get("_draw") \
                and not self.match.get("_replay"):
            # 試合の画面を見ていたのに、勝ち負けが出ないまま終わった = 通信切断などの無効試合
            if reason == "終了":
                say("判断", "試合の途中でアプリを閉じたので、この試合は記録しません")
            else:
                say("判断", "試合の画面のあと、勝ち負けが出ないまま試合が終わりました (通信切断などの無効試合)。記録しません")
        m, log = self.match, self.lamp_log
        self.match, self.lamp_log, self.play_first = {}, None, None
        if m:
            m["_t_last"] = self.last_update  # この試合の画面を最後に読んだ時刻 (名前直しに使う)
        if self._names is not None and self._names[3] is m and m.get("result") and not m.get("_replay") and reason != "終了":
            self._take_names(wait=0)
        if self._names is not None and self._names[3] is m and m.get("result") and not m.get("_replay") and reason != "終了":
            self._finish_pending()  # 前の名前待ち (ふつうは無い) は、読めた分だけで記録する
            self._pending = (m, log, reason, time.monotonic())  # 待つ長さは本当の時間で (録画は速く流れるので)
            return
        self._take_names(wait=60 if reason == "終了" else 0)
        self._finish(m, log, reason)

    def _finish_pending(self):
        """名前待ちの試合を記録する (名前を読み終わっていなければ、読めた分だけで)"""
        if self._pending is None:
            return
        m, log, reason, _ = self._pending
        self._pending = None
        if self._names is not None and self._names[3] is m:
            self._take_names(wait=0.5)  # まだなら、読めた分だけで
        self._finish(m, log, reason)

    def _finish(self, m: dict, log, reason: str):
        """試合を確定して記録する"""
        if m.get("result"):
            self._save_fallback_shots(m, log)
            more = m.get("_more_shots")
            if more:
                m["screenshot"] = " ; ".join([s for s in [m.get("screenshot")] if s] + more)
        if m.get("result") and log is not None:
            log.wait()
            m["_lamp_pred"] = self._lamp_sides(log)  # ランプだけの読み (答え合わせ用)
            try:
                from .lamps import resolve
                for note in resolve(m, log, self.last_self_weapon, self.usual_weapons):
                    say("判断", note)
            except Exception as e:
                say("注意", f"イカランプのブキを使えませんでした: {e}")
        if m.get("weapon") and not m.get("_replay"):
            self.last_self_weapon = m["weapon"]
            self.usual_weapons[m["weapon"]] = self.usual_weapons.get(m["weapon"], 0) + 1
        if m.get("result") and m.get("_replay"):
            say("リプレイ", f"リプレイの試合だったので記録しませんでした ({m.get('datetime')} {_summary(m)})")
            self.status = "メモリープレイヤーの試合は記録しません"
        elif m.get("result"):
            if not ({"personal", "scoreboard"} & m.get("_scenes", set())):
                # 勝ち負けは出たのに、自分の画面もリザルト表の自分の行も読めなかった = たぶん観戦。印を付けて記録する
                m["mode"] = "観戦?" + (f" {m['mode']}" if m.get("mode") else "")
                say("注意", "自分の成績の画面が読めませんでした。観戦かもしれないので、モードに「観戦?」と付けて記録します")
            row = {k: v for k, v in m.items() if not k.startswith("_")}
            fixed = self.team.apply(row, m.get("_t_last", self.last_update))
            for note in fixed:
                say("判断", f"チームの人の名前を直しました: {note}")
            if fixed:  # 直した名前はもう書いたので、確定のときにもう一度は出さない
                m.setdefault("_said", {})["_names"] = _sides(row, _SIDES)
            why = {"リザルト表": "リザルト表を読み終えたので確定しました",
                   "次の試合が始まった": "次の試合が始まったので確定しました",
                   "時間経過": f"結果の画面が終わって{int(self.flush_after)}秒たったので確定しました",
                   "終了": "アプリを閉じるので確定しました"}.get(reason, reason)
            later = m is not self.match and bool(self.match)  # 名前待ちのあいだに次の試合が始まっていた
            say("試合確定", (f"{m.get('datetime', '')[11:16]} の試合: " if later else "") + f"{why}。記録します")
            for c in self._changes(m, row):
                say("試合確定", f"　{c}")
            self.last_flushed = m
            self.on_match(row)
            # 遊んでいる間に付けたラベルを次の試合から使えるように、辞書を読み込み直す
            for r in self.readers:
                r.reload_libraries()
            self.status = f"記録しました: {row.get('result')} {row.get('stage', '')}"
        if m.get("result") and reason != "終了" and not self.match:
            say("待機", "次の試合を待っています")

    def _changes(self, m: dict, row: dict) -> list[str]:
        """ログに出した値から、確定のときに変わった所 (出していなかった値も)"""
        said = m.get("_said", {})
        out = []
        for k, ja in _SAID_KEYS:
            now = row.get(k)
            if now in (None, "") or (k in said and said[k] == now):
                continue
            before = said.get(k)
            label = ja or "勝ち負け"
            out.append(f"{label}: {before} → {now}" if before not in (None, "") else f"{label}: {now}")
        for key, groups, ja in (("_names", _SIDES, "名前"), ("_weapons", _WEAPONS, "ブキ")):
            now = _sides(row, groups)
            if not any(now.values()):
                continue
            if key in said:
                out += [f"{ja}: {d}" for d in _side_diff(said[key], now)]
            else:
                out.append(f"{ja}: {_team_list(row, groups)}")
        return out

    def close(self):
        if self.active:
            self._commit(self._now if self._now is not None else time.time())
        if self._pending:
            self._take_names(wait=60)
            self._finish_pending()
        self._flush("終了")
