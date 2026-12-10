"""スプレッドシートに統計ダッシュボードを作り直す (Apps Script の ops を使う)。
使い方: python tools/dashboard.py [--src 試合記録] [--only タブ名の一部 ...] [--cleanup]
  --src     集計元のシート (今後の試合 = 試合記録。確認用に 過去の録画 も指定できる)
  --only    名前にその文字を含むタブだけ作り直す (例: --only プラベ InkWave)
  --cleanup 古いタブを消し、全記録 → 過去の録画 に名前を変えて、手元の CSV で書き直す

できるもの
  _計算 / _計算X   集計しやすい形にそろえた隠しシート (_計算X は過去の録画の Xマッチ・プラベも含む)
  📊ダッシュボード 📊Xマッチ 📊ルール・ステージ 📊ブキ 📊時間帯・曜日 📊シーズンの歩み 🤝プラベ 🌊InkWave①②

式の中の「C」は、その表が集計に使う計算シートの参照 ('_計算'! か '_計算X'!)。
"""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sheets import ARCHIVE, call, config, sheet_names, upload_archive  # noqa: E402

N = 3000  # 何行目まで見るか (1シーズン100試合で約7年分)
GREEN, RED, BLUE, PURPLE = "#43a047", "#e53935", "#1e88e5", "#8e24aa"
RULE_COLORS = {"ガチエリア": "#43a047", "ガチヤグラ": "#1e88e5", "ガチホコバトル": "#fb8c00", "ガチアサリ": "#8e24aa"}
RULES = ["ガチエリア", "ガチヤグラ", "ガチホコバトル", "ガチアサリ"]
MODES = ["Xマッチ", "バンカラマッチ(チャレンジ)", "バンカラマッチ(オープン)", "レギュラーマッチ", "イベントマッチ", "フェスマッチ", "プライベートマッチ"]
PRIV = '"プライベートマッチ"'


def ref(sheet):
    return f"'{sheet}'!"


def q(s):  # 式の中の文字列
    return '"' + s.replace('"', '""') + '"'


def col_letter(i):  # 1 -> A
    s = ""
    while i:
        i, m = divmod(i - 1, 26)
        s = chr(65 + m) + s
    return s


def a1(r, c):
    return f"{col_letter(c)}{r}"


# ==================================================================
# 計算シート
#  _計算  (試合記録だけ) / _計算X (過去の録画の Xマッチ・プラベ + 試合記録)
#  A 日時 B モード C ルール D ステージ E 勝敗 F キル G デス H SP I 塗り J 自分ブキ K XP
#  L 勝ち(1/0) M 新しい順の番号 N シーズン O 古い順の番号 P 時(0-23) Q 曜日(1=月)
#  R モードごとの新しい順 S 直近20試合の勝率 T プラベ会の始まり U 会の番号 V プラベ以外の新しい順
#  W..AK 自分・味方・敵の名前とブキ (元シートの J..Y)
#  _計算X だけ: AL..AW (下の calcx_extra)、AY 予定の WAVE の何戦目。どちらも AX = シーズン一覧 (各タブのプルダウンの候補)
# ==================================================================
CALC, CALCX = "_計算", "_計算X"
C_LIVE, CX = ref(CALC), ref(CALCX)
SRC_COLS = list("ABCDEFGHI") + ["R", "AA"]          # → 計算シートの A..K
COPY_SRC = list("JKLMNOPQ") + list("STUVWXY")       # → 計算シートの W..AK
CMAP = {c: col_letter(23 + k) for k, c in enumerate(COPY_SRC)}  # J->W ... Y->AK
CALC_HDR = ["日時", "モード", "ルール", "ステージ", "勝敗", "キル", "デス", "SP", "塗り", "自分ブキ", "XP", "勝ち", "新しい順", "シーズン",
            "古い順", "時", "曜日", "モード内の新しい順", "直近20の勝率", "プラベ会の始まり", "プラベ会の番号", "プラベ以外の新しい順",
            "自分", "味方1", "味方2", "味方3", "敵1", "敵2", "敵3", "敵4", "味方1ブキ", "味方2ブキ", "味方3ブキ", "敵1ブキ", "敵2ブキ", "敵3ブキ", "敵4ブキ"]
CALCX_HDR = CALC_HDR + ["会の種類", "inkWave開催", "WAVEの始まり", "WAVE", "何戦目", "30分の枠", "会(表)", "会の種類(表)", "会の開始", "開催の基準日", "開催番号", "予定のWAVE"]
def _team():
    from sheets import config
    try:
        return config().get("team") or {}
    except Exception:
        return {}


_T = _team()
TEAM_TAG = str(_T.get("tag") or "")  # config.yaml の team: tag (チームのタグ)
_SEP = str(_T.get("sep", "_") if _T.get("sep") is not None else "_")
_AFTER = str(_T.get("tag_pos", "前")) in ("後", "後ろ", "after", "suffix")


def _ink_tag():
    """チームの人の名前を探すシートの式の型 (* は何でも)。読み間違いで字が増えることもあるので、名前に近い側のタグの2字で緩く探す"""
    if not TEAM_TAG:
        return "*_*"
    sep = _SEP.replace("~", "~~").replace("*", "~*").replace("?", "~?")
    if _AFTER:
        return f"*{sep}{TEAM_TAG[:2]}*" if sep else f"*{TEAM_TAG[-2:]}"
    return f"*{TEAM_TAG[-2:]}{sep}*" if sep else f"{TEAM_TAG[:2]}*"


INK_TAG = _ink_tag()
SES = 500  # 会の表の行数

# ---- inkWave の予定表 (library/inkwave.json) ----
SCHED = "_inkWave予定"  # 予定の WAVE を1行ずつ並べた隠しシート: A 開催 B 日付 C 何日目 D WAVE E 始まり F 30分の枠 (_計算X の AQ と同じ数)
SCHED_N = 2000


def load_schedule():
    """予定表を読んで、日付の入った開催ごとに [(開催名, [(日付, 何日目, WAVE, 始まりの datetime), ...]), ...] を返す"""
    import datetime as dt
    p = Path(os.environ.get("SPLALOG_INKWAVE") or Path(__file__).resolve().parent.parent / "library" / "inkwave.json")  # 試す時は別の予定表を指定できる
    try:
        events = json.loads(p.read_text(encoding="utf-8")).get("events", [])
    except Exception as e:
        print("inkWave の予定表を読めませんでした:", e)
        return []
    out = []
    for ev in events:
        if not (ev.get("from") and ev.get("to")):
            continue
        d, end = dt.date.fromisoformat(ev["from"]), dt.date.fromisoformat(ev["to"])
        skip, days = set(ev.get("skip") or []), ev.get("days") or {}
        waves, n = [], 0
        while d <= end:
            times = days.get("月火水木金土日"[d.weekday()]) or []
            if times and d.isoformat() not in skip:
                n += 1
                for k, hm in enumerate(sorted(times), 1):
                    h, m = (int(x) for x in hm.split(":"))
                    assert m in (0, 30), f"WAVE の始まりは 00 分か 30 分にしてください: {hm}"
                    waves.append((d, n, k, dt.datetime(d.year, d.month, d.day, h, m)))
            d += dt.timedelta(days=1)
        if waves:
            out.append((str(ev.get("name") or f"開催{len(out) + 1}"), waves))
    return out


def slot_key(t):
    """datetime → _計算X の AQ (30分の枠) と同じ数。枠は WAVE の始まりの 5 分前から 25 分後まで"""
    import datetime as dt
    serial = (t - dt.datetime(1899, 12, 30)).total_seconds() / 86400
    return round(serial * 48) - 1


SCHEDULE = load_schedule()


def season_of(t):  # 日時 t (式) → "2026春" など。シーズンは 3/6/9/12 月の 9:00 に切り替わる
    t9 = f"{t}-TIME(9,0,0)"
    return f'YEAR({t9})-(MONTH({t9})<3)&CHOOSE(IF(MONTH({t9})<3,4,INT(MONTH({t9})/3)),"春","夏","秋","冬")'


CUR_SEASON = season_of("NOW()")


def calc_formulas(Cr, copy):
    """計算シートの各列の式。A..K と W..AK は元シートから写し、残りはこのシート自身の列から計算する"""
    E, A = f"{Cr}E2:E{N}", f"{Cr}A2:A{N}"
    valid = f'{E}<>""'
    f = [copy(c) for c in SRC_COLS]
    f += [
        f'=ARRAYFORMULA(IF({E}="WIN",1,IF({E}="LOSE",0,"")))',                       # L 勝ち
        f'=ARRAYFORMULA(IF({valid},COUNTIF({E},"?*")-ROW({E})+2,""))',              # M 新しい順
        f'=ARRAYFORMULA(IF({valid},{season_of(A)},""))',                            # N シーズン
        f'=ARRAYFORMULA(IF({valid},ROW({E})-1,""))',                                # O 古い順
        f'=ARRAYFORMULA(IF({valid},HOUR({A}),""))',                                 # P 時
        f'=ARRAYFORMULA(IF({valid},WEEKDAY({A},2),""))',                            # Q 曜日
        # R モードごとの新しい順
        f'=ARRAYFORMULA(IF({Cr}O2:O{N}="","",COUNTIFS({Cr}B2:B{N},{Cr}B2:B{N},{Cr}O2:O{N},">="&{Cr}O2:O{N})))',
        # S 直近20試合の勝率 (累計の差で計算)
        (f'=ARRAYFORMULA(LET(l,{Cr}L2:L{N},c,SCAN(0,l,LAMBDA(a,x,a+N(x))),g,SCAN(0,l,LAMBDA(a,x,a+IF(ISNUMBER(x),1,0))),'
         f'pc,XLOOKUP(g-20,g,c,0),IF(ISNUMBER(l),ROUND(100*(c-pc)/IF(g<20,g,20),1),"")))'),
        # T プラベの「会」の始まり (前のプラベから40分以上あくか、間に別のモードが入ったら次の会)
        f'=ARRAYFORMULA(IF({Cr}B2:B{N}={PRIV},IF((({Cr}B1:B{N - 1}<>{PRIV})*({Cr}B1:B{N - 1}<>""))+(IFERROR(({Cr}A2:A{N}-{Cr}A1:A{N - 1})*1440,999)>40)>0,1,0),""))',
        # U 会の番号
        f'=ARRAYFORMULA(IF({Cr}T2:T{N}="","",SCAN(0,{Cr}T2:T{N},LAMBDA(a,x,a+N(x)))))',
        # V プラベ以外の中での新しい順
        (f'=ARRAYFORMULA(IF(({Cr}O2:O{N}<>"")*({Cr}B2:B{N}<>"プライベートマッチ"),'
         f'COUNTIFS({Cr}B2:B{N},"<>プライベートマッチ",{Cr}O2:O{N},">="&{Cr}O2:O{N}),""))'),
    ]
    f += [copy(c) for c in COPY_SRC]
    assert len(f) == len(CALC_HDR)
    return f


def live_ok(S):
    """試合記録の行のうち集計に使うもの: 勝敗があり、観戦 (モードが「観戦?」で始まる) ではない"""
    return f'({S}E2:E{N}<>"")*(LEFT({S}B2:B{N},3)<>"観戦?")'


def copy_live(S):
    def copy(c):  # 試合記録 の列を写す (観戦は除いて詰める)
        return f'=IFERROR(ARRAYFORMULA(FILTER({S}{c}2:{c}{N},{live_ok(S)})),"")'
    return copy


def copy_mixed(S, ARC):
    def copy(c):  # 過去の録画 (Xマッチ・プラベだけ) の後ろに 試合記録 (観戦は除く) をつなげる
        cond = (f'VSTACK((({ARC}B2:B{N}="Xマッチ")+({ARC}B2:B{N}="プライベートマッチ"))*({ARC}E2:E{N}<>""),'
                f'{live_ok(S)})')
        return f'=IFERROR(ARRAYFORMULA(FILTER(VSTACK({ARC}{c}2:{c}{N},{S}{c}2:{c}{N}),{cond})),"")'
    return copy


def xr(c, a=2, b=N):  # _計算X の列
    return f"{CX}{c}{a}:{c}{b}"


def calcx_extra():
    """_計算X だけの列: AL 会の種類 / AM inkWave の開催番号 / AN WAVE の始まり / AO WAVE番号 / AP WAVE の何戦目 / AQ 30分の枠
                       AR.. 会の表 (AR 会の番号 AS 種類 AT 始まった日時 AU 開催の基準日 AV 開催番号)"""
    U, O = xr("U"), xr("O")
    ses = lambda c: xr(c, 2, SES)  # noqa: E731
    # 会の種類: チームタグがいて ルールが2種類以上 (か1試合だけ) → inkWave、
    #          タグがいるか 味方の上位3人で75%以上 → 対抗戦、それ以外 → ランダム対抗戦
    kind = (f'MAP({ses("AR")},LAMBDA(i,IF(i="","",IF(COUNTIFS({U},i,{xr("AW")},">0")>0,"inkWave",LET(g,COUNTIF({U},i),'
            f'tg,COUNTIFS({U},i,{xr("W")},"{INK_TAG}")+COUNTIFS({U},i,{xr("X")},"{INK_TAG}"),'
            f'rv,COUNTUNIQUE(FILTER({xr("C")},{U}=i)),'
            f'nm,TOCOL(FILTER({{{xr("X")},{xr("Y")},{xr("Z")}}},{U}=i),1),nf,FILTER(nm,nm<>"",ISERROR(FIND("?",nm))),'
            f'u,UNIQUE(nf),c,ARRAYFORMULA(MMULT(--(u=TRANSPOSE(nf)),SEQUENCE(ROWS(nf),1,1,0))),'
            f'top,SUM(ARRAY_CONSTRAIN(SORT(c,1,FALSE),3,1)),'
            f'IF(AND(tg>0,OR(rv>=2,g<=1)),"inkWave",IF(OR(tg>0,IFERROR(top/ROWS(nf),0)>=0.75),"対抗戦","ランダム対抗戦")))))))')
    return [
        # AL: 会の種類。ただし inkWave の会でも、同じ30分の枠に同じルールが2回あれば (3本勝負ではルールが被らない)
        #     WAVE の後の練習試合なので「対抗戦」にする。予定表の日の会で、予定の WAVE の外の試合も「対抗戦」
        (f'=ARRAYFORMULA(IF({U}="","",LET(ty,IFERROR(VLOOKUP({U},{CX}AR2:AS{SES},2,FALSE),""),'
         f'IF((ty="inkWave")*((COUNTIFS({xr("U")},{U},{xr("AQ")},{xr("AQ")},{xr("C")},{xr("C")})>1)'
         f'+({xr("AW")}="")*(COUNTIFS({xr("U")},{U},{xr("AW")},">0")>0))>0,"対抗戦",ty))))'),
        f'=ARRAYFORMULA(IF({xr("AL")}<>"inkWave","",IFERROR(VLOOKUP({U},{CX}AR2:AV{SES},5,FALSE),"")))',          # AM
        # AN: WAVE の始まり。inkWave は 30分ごと (xx:00 / xx:30 ごろ) に WAVE が始まるので、:25 と :55 を境にした30分の枠で区切る
        (f'=ARRAYFORMULA(IF({xr("AL")}<>"inkWave","",IF(({U}<>{xr("U", 1, N - 1)})+'
         f'(IFERROR(INT(({xr("A")}-25/1440)*48)<>INT(({xr("A", 1, N - 1)}-25/1440)*48),TRUE))>0,1,0)))'),
        f'=ARRAYFORMULA(IF({xr("AN")}="","",COUNTIFS({xr("AM")},{xr("AM")},{xr("AN")},1,{O},"<="&{O})))',          # AO
        f'=ARRAYFORMULA(IF({xr("AO")}="","",COUNTIFS({xr("AM")},{xr("AM")},{xr("AO")},{xr("AO")},{O},"<="&{O})))',  # AP
        f'=ARRAYFORMULA(IF({U}="","",INT(({xr("A")}-25/1440)*48)))',                                               # AQ
        f'=IFERROR(UNIQUE(FILTER({U},{U}<>"")),"")',                                                               # AR
        "=" + kind,                                                                                                 # AS
        f'=MAP({ses("AR")},LAMBDA(i,IF(i="","",MINIFS({xr("A")},{U},i))))',                                         # AT
        (f'=MAP({ses("AR")},{ses("AS")},{ses("AT")},LAMBDA(i,ty,st,IF(ty<>"inkWave","",'
         f'MINIFS({ses("AT")},{ses("AS")},"inkWave",{ses("AT")},">="&(st-35),{ses("AT")},"<="&st))))'),           # AU
        f'=MAP({ses("AU")},LAMBDA(k,IF(k="","",MATCH(k,SORT(UNIQUE(FILTER({ses("AU")},{ses("AU")}<>""))),0))))',   # AV
        # AW: 予定表の WAVE (_inkWave予定 の何番目の行か)。30分の枠 (AQ) が予定の WAVE と同じなら
        f'=ARRAYFORMULA(IF({xr("AQ")}="","",IFERROR(MATCH({xr("AQ")},{ref(SCHED)}$F$2:$F${SCHED_N},0),"")))',
    ]


def sched_battle_no():
    """AY: 予定の WAVE の中で何戦目か (inkWave の試合だけ)"""
    AW, AL = xr("AW"), xr("AL")
    return f'=ARRAYFORMULA(IF(({AW}="")+({AL}<>"inkWave"),"",COUNTIFS({AW},{AW},{AL},"inkWave",{xr("O")},"<="&{xr("O")})))'


# ==================================================================
# 集計の部品 (C = 計算シートの参照)
#  条件 (crit) は COUNTIFS の後ろに付ける ',範囲,条件,範囲,条件' の形
# ==================================================================
CUR = "$C$2"  # 各タブの C2 = 集計するシーズン (B2 のプルダウンが「今のシーズン」なら今のシーズン)


def cc(C, c):  # 元シートの列 c を、計算シートの同じ中身の列で
    return f"{C}{CMAP[c]}2:{CMAP[c]}{N}"


def periods(C):
    """(見出し, 期間)。「直近50戦」は その条件 (ルール・ステージ・時間帯など) に当てはまる試合のうち新しい50戦"""
    return [("直近50戦", 50), ("直近100戦", 100), ("シーズン", f',{C}N2:N{N},{CUR}'), ("全期間", "")]


def _split_args(s):
    """',範囲,条件,範囲,条件' → [範囲, 条件, ...] (" の中の , は分けない)"""
    out, cur, inq = [], "", False
    for ch in s:
        if ch == '"':
            inq = not inq
        if ch == "," and not inq:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    out.append(cur)
    return out[1:] if s.startswith(",") else out


def crit_bool(C, crit):
    """条件 → FILTER で使える 1/0 の配列の式"""
    a = _split_args(crit) if crit else []
    terms = [f'({C}O2:O{N}<>"")']
    for rng, cr in zip(a[0::2], a[1::2]):
        if cr.startswith('"<>'):
            terms.append(f'({rng}<>"{cr[3:]})')
        elif cr.startswith('"<') or cr.startswith('">'):
            raise ValueError("比べる条件は使えません: " + cr)
        else:
            terms.append(f"({rng}={cr})")
    return "*".join(terms)


def recent(C, crit, n):
    """その条件に当てはまる試合のうち、新しい n 戦だけにする条件 (古い順の番号 O がしきい値以上)"""
    thr = f'IFERROR(LARGE(FILTER({C}O2:O{N},{crit_bool(C, crit)}),{n}),0)'
    return f'{crit},{C}O2:O{N},">="&{thr}'


def apply_period(C, crit, pc):
    return recent(C, crit, pc) if isinstance(pc, int) else crit + pc


def wl(C, crit):
    """(勝ち数, 試合数) の式"""
    return f'COUNTIFS({C}L2:L{N},1{crit})', f'(COUNTIFS({C}L2:L{N},1{crit})+COUNTIFS({C}L2:L{N},0{crit}))'


def rate(w, t):
    return f'IF({t}=0,"",ROUND(100*{w}/{t},1))'


def cells_for(C, crit, kd=True):
    """[試合, 勝率] (+ 平均キル, 平均デス)"""
    w, t = wl(C, crit)
    out = [f"={t}", f"={rate(w, t)}"]
    if kd:
        out += [f'=IFERROR(ROUND(AVERAGEIFS({C}F2:F{N},{C}L2:L{N},"<>"{crit}),1),"")',
                f'=IFERROR(ROUND(AVERAGEIFS({C}G2:G{N},{C}L2:L{N},"<>"{crit}),1),"")']
    return out


def keyed_table(C, cols, base, label, n=100, limit=50, short=False):
    """cols (計算シートの列の範囲) に出てくる名前ごとに: [名前, 直近n戦の試合, 勝率%, 全期間の試合, 勝率%] (全期間の多い順)
    直近n戦 = その名前が出た試合のうち新しい n 戦。short=True なら [名前, 直近n戦の試合, 勝率%] だけ"""
    o, w = f"{C}O2:O{N}", f"{C}L2:L{N}"
    b = f'({o}<>"")*({w}<>"")*{base}'
    keys = ";".join(f'IF({b},{c},"")' for c in cols)
    hit = "+".join(f"({c}=x)" for c in cols)
    body = (f'LET(k,TOCOL({{{keys}}},1),u,UNIQUE(FILTER(k,k<>"",ISERROR(FIND("?",k)))),'
            f'h,LAMBDA(x,(({hit})>0)*{b}),'
            f'tot,MAP(u,LAMBDA(x,SUM(h(x)))),'
            f'aw,MAP(u,LAMBDA(x,SUM(h(x)*({w}=1)))),'
            f'th,MAP(u,LAMBDA(x,IFERROR(LARGE(FILTER({o},h(x)),{n}),0))),'
            f'rt,MAP(u,th,LAMBDA(x,t,SUM(h(x)*({o}>=t)))),'
            f'rw,MAP(u,th,LAMBDA(x,t,SUM(h(x)*({o}>=t)*({w}=1)))),'
            f'tbl,SORT(HSTACK(u,rt,ROUND(100*rw/rt,1),tot,ROUND(100*aw/tot,1)),4,FALSE),'
            f'res,ARRAY_CONSTRAIN(tbl,{limit},5),')
    if short:
        body += f'VSTACK({{{q(label)},"直近{n}戦 試合","勝率%"}},CHOOSECOLS(res,1,2,3)))'
    else:
        body += f'VSTACK({{{q(label)},"直近{n}戦 試合","直近{n}戦 勝率%","全期間 試合","全期間 勝率%"}},res))'
    return f'=IFERROR(ARRAYFORMULA({body}),"")'


# ==================================================================
# タブ: ops (Apps Script への命令) をためて、最後にまとめて送る
# ==================================================================
class Tab:
    def __init__(self, name, color, index, calc=C_LIVE, rows=400, cols=30, grid=False):
        self.name, self.C = name, calc
        self.ops = [{"op": "reset", "name": name, "tabColor": color, "index": index, "rows": rows, "cols": cols, "noGrid": not grid}]

    def op(self, kind, **k):
        self.ops.append({"op": kind, "sheet": self.name, **k})

    def put(self, r, c, rows):
        w = max(len(x) for x in rows)
        self.op("values", row=r, col=c, values=[list(x) + [""] * (w - len(x)) for x in rows])

    def fmt(self, rng, **k):
        self.op("format", a1=rng, **k)

    def grad(self, rng, lo=30, mid=50, hi=70):
        self.op("gradient", a1=rng, min=lo, mid=mid, max=hi)

    def color_text(self, rng, text, color):
        self.op("textColor", a1=rng, text=text, color=color)

    def widths(self, col, ws):
        self.op("widths", col=col, widths=ws)

    def chart(self, kind, ranges, r, c, w, h, title, dx=None, headers=1, **opt):
        o = {"title": title, "width": w, "height": h, "legend": opt.pop("legend", "bottom"),
             "titleTextStyle": {"fontSize": 16, "bold": True}, "fontName": "Arial"}
        o.update(opt)
        self.op("chart", type=kind, ranges=ranges, row=r, col=c, headers=headers, options=o)
        if dx:
            self.ops[-1]["dx"] = dx

    def title(self, text):
        """1行目に題、2行目に「集計するシーズン」(B2 のプルダウン → C2 に実際のシーズン)"""
        self.put(1, 1, [[text], ["集計するシーズン →", "今のシーズン", f'=IF(B2="今のシーズン",{CUR_SEASON},B2)',
                                 "← B2 のプルダウン (▼) で前のシーズンも見られます"]])
        self.fmt("A1:L1", merge=True, size=18, bold=True, bg="#263238", color="#ffffff")
        self.fmt("A2", bold=True, align="right"); self.fmt("B2", bg="#fff9c4", bold=True, size=12, align="center")
        self.fmt("C2", bold=True, size=12, color="#e65100", align="center"); self.fmt("D2", color="#757575")
        self.op("validate", a1="B2", list=f"{self.C[:-1]}!$AX$2:$AX$40")

    def table(self, r, c, label, rows, kd=True):
        """rows: [(表示名, 条件)] → 期間ごとに 試合/勝率(/平均キル/平均デス) を並べた表。戻り値: 次の行"""
        ps = periods(self.C)
        per = 4 if kd else 2
        h1 = [label] + sum([[p] + [""] * (per - 1) for p, _ in ps], [])
        h2 = [""] + sum([(["試合", "勝率%", "キル", "デス"] if kd else ["試合", "勝率%"]) for _ in ps], [])
        body = [[name] + sum([cells_for(self.C, apply_period(self.C, cr, pc), kd) for _, pc in ps], []) for name, cr in rows]
        self.put(r, c, [h1, h2] + body)
        w, last = 1 + per * len(ps), r + 1 + len(body)
        self.fmt(f"{a1(r, c)}:{a1(r + 1, c + w - 1)}", bold=True, bg="#37474f", color="#ffffff", align="center")
        for i in range(len(ps)):
            self.fmt(f"{a1(r, c + 1 + i * per)}:{a1(r, c + per + i * per)}", merge=True)
            rc = f"{a1(r + 2, c + 2 + i * per)}:{a1(last, c + 2 + i * per)}"
            self.grad(rc)
            self.fmt(rc, bold=True)
        self.fmt(f"{a1(r + 2, c)}:{a1(last, c)}", bold=True, bg="#eceff1")
        self.fmt(f"{a1(r, c)}:{a1(last, c + w - 1)}", border="#b0bec5", align="center")
        self.fmt(f"{a1(r + 2, c)}:{a1(last, c)}", align="left")
        return last + 2

    def send(self):
        print(self.name, len(self.ops), "操作", flush=True)
        for i in range(0, len(self.ops), 60):
            part = self.ops[i:i + 60]
            for op, res in zip(part, call(part, quiet=True)):
                if not res.get("ok"):
                    print("  失敗:", res.get("error"), json.dumps(op, ensure_ascii=False)[:200], flush=True)


# ---- 試合の一覧 (プラベ・InkWave) ----
MATCH_HDR = ["日時", "ルール", "ステージ", "勝敗", "キル", "デス", "SP", "塗り", "自分のブキ", "味方1", "味方2", "味方3", "敵1", "敵2", "敵3", "敵4"]


def who(nc, wc):  # "名前 (ブキ)"
    return f'IF({xr(nc)}="","",{xr(nc)}&IF({xr(wc)}="",""," ("&{xr(wc)}&")"))'


def match_cols():
    return [f'TEXT({xr("A")},"yyyy/mm/dd(ddd) hh:mm")', f'SUBSTITUTE({xr("C")},"ガチ","")', xr("D"), xr("E"), xr("F"), xr("G"), xr("H"), xr("I"), xr("J"),
            who("X", "AE"), who("Y", "AF"), who("Z", "AG"), who("AA", "AH"), who("AB", "AI"), who("AC", "AJ"), who("AD", "AK")]


def style_match_list(t, r, ncol):
    t.fmt(f"{a1(r, 1)}:{a1(r, ncol)}", bold=True, bg="#37474f", color="#ffffff", align="center")
    body = f"{a1(r + 1, 1)}:{a1(r + 1200, ncol)}"
    t.fmt(body, size=9)
    t.color_text(body, "WIN", GREEN)
    t.color_text(body, "LOSE", RED)


# ==================================================================
# 各タブ
# ==================================================================
def calc_tab(name, hdr, forms):
    t = Tab(name, "#9e9e9e", None, rows=N, cols=52, grid=True)
    t.put(1, 1, [hdr, forms])
    C = ref(name)  # AX: 記録のあるシーズン (新しい順)。各タブの「集計するシーズン」のプルダウンの候補
    t.put(1, 50, [["シーズン一覧"], ["今のシーズン"],
                  [f'=IFERROR(LET(u,UNIQUE(FILTER({C}N2:N{N},{C}N2:N{N}<>"")),SORT(u,MAP(u,LAMBDA(x,MINIFS({C}A2:A{N},{C}N2:N{N},x))),FALSE)),"")']])
    t.fmt("A1:AY1", bold=True, bg="#eeeeee")
    t.fmt(f"AT2:AU{N}", numfmt="yyyy/mm/dd hh:mm")
    t.fmt(f"A2:A{N}", numfmt="yyyy/mm/dd hh:mm")
    t.ops.append({"op": "freeze", "sheet": name, "rows": 1})
    t.ops.append({"op": "hide", "name": name})
    return t


def calcx_tab(S, ARC):
    t = calc_tab(CALCX, CALCX_HDR, calc_formulas(CX, copy_mixed(S, ARC)) + calcx_extra())
    t.put(1, 51, [["予定の何戦目"], [sched_battle_no()]])
    return t


def dashboard_tab():
    t = Tab("📊ダッシュボード", "#43a047", 0)
    C = t.C
    t.title("📊 ダッシュボード (全モード)")
    t.widths(1, [190] + [62] * 16)
    nxt = t.table(4, 1, "全体", [("全モード", "")])
    t.fmt(f"A{nxt}", bold=True)
    nxt = t.table(nxt + 1, 1, "モード別 (直近50戦 = そのモードの新しい50戦)", [(m, f',{C}B2:B{N},{q(m)}') for m in MODES])
    # グラフ: 直近20試合の勝率の推移 (表は右の方に置く)
    t.put(4, 20, [["試合", "直近20試合の勝率(%)", "50%"],
                  [f'=ARRAYFORMULA(IF({C}O2:O{N}="","",{C}O2:O{N}))', f'=ARRAYFORMULA(IF({C}O2:O{N}="","",{C}S2:S{N}))',
                   f'=ARRAYFORMULA(IF({C}O2:O{N}="","",50))']])
    t.chart("LINE", [f"T4:V{N}"], nxt + 1, 1, 1100, 420, "勝率の推移 (直近20試合ずつ)",
            colors=[GREEN, "#9e9e9e"], vAxis={"minValue": 0, "maxValue": 100, "title": "%"}, hAxis={"title": "試合 (古い → 新しい)"},
            series={1: {"lineDashStyle": [4, 4], "lineWidth": 1}}, lineWidth=3, curveType="function")
    # グラフ: モード別の勝率 (直近100 / シーズン)
    def mode_rate(m, extra):
        w, tt = wl(C, f',{C}B2:B{N},{q(m)}{extra}')
        return f'=IFERROR(ROUND(100*{w}/{tt},1),0)'
    t.put(4, 24, [["モード", "直近100戦の勝率(%)", "シーズンの勝率(%)"]] +
          [[m, mode_rate(m, f',{C}R2:R{N},"<=100"'), mode_rate(m, f',{C}N2:N{N},{CUR}')] for m in MODES])
    t.chart("COLUMN", [f"X4:Z{4 + len(MODES)}"], nxt + 23, 1, 1100, 380, "モード別の勝率",
            colors=[BLUE, "#90caf9"], vAxis={"minValue": 0, "maxValue": 100, "title": "%"})
    return t


def xmatch_tab():
    t = Tab("📊Xマッチ", "#00897b", 1, calc=CX)  # 過去の録画の Xマッチも含めて集計する
    C = t.C
    t.title("🏆 Xマッチ (シーズンごと・過去の録画のXマッチも含む)")
    t.widths(1, [150] + [70] * 12)
    X = f',{C}B2:B{N},"Xマッチ"'
    xc = f'{X},{C}N2:N{N},{CUR}'

    def xps(rule):  # このシーズンのそのルールの XP (計測順)
        return f'FILTER({C}K2:K{N},{C}B2:B{N}="Xマッチ",{C}N2:N{N}={CUR},{C}C2:C{N}={q(rule)},{C}K2:K{N}<>"")'
    # ルールごとの XP (このシーズン)
    rows = [["ルール", "シーズンの試合", "勝率%", "今のXP", "最高XP", "最低XP", "計測回数", "直近50戦 勝率%", "直近100戦 勝率%"]]
    for r_ in RULES:
        w, tt = wl(C, f'{xc},{C}C2:C{N},{q(r_)}')
        xf = xps(r_)
        rr = f',{C}B2:B{N},"Xマッチ",{C}C2:C{N},{q(r_)}'
        w50, t50 = wl(C, recent(C, rr, 50))
        w100, t100 = wl(C, recent(C, rr, 100))
        rows.append([r_, f"={tt}", f"={rate(w, tt)}",
                     f'=IFERROR(INDEX({xf},ROWS({xf})),"")', f'=IFERROR(MAX({xf}),"")', f'=IFERROR(MIN({xf}),"")',
                     f'=IFERROR(ROWS({xf}),0)', f"={rate(w50, t50)}", f"={rate(w100, t100)}"])
    w, tt = wl(C, xc)
    rows.append(["全ルール", f"={tt}", f"={rate(w, tt)}", "", "", "", "", "", ""])
    t.put(4, 1, rows)
    t.fmt("A4:I4", bold=True, bg="#004d40", color="#ffffff", align="center", wrap=True)
    t.fmt("A5:A9", bold=True, bg="#e0f2f1")
    t.fmt("D5:D8", bold=True, size=14, color="#00695c")
    t.fmt("A4:I9", border="#b2dfdb", align="center")
    for rng in ("C5:C9", "H5:H8", "I5:I8"):
        t.grad(rng)
    # XP の推移 (このシーズン): ルールごとに大きな折れ線 (SPARKLINE は縦軸が自動で XP の範囲に合う)
    for k, r_ in enumerate(RULES):
        r0, c0 = 11 + (k // 2) * 19, 1 + (k % 2) * 9
        xf, color = xps(r_), RULE_COLORS[r_]
        t.put(r0, c0, [[f'="{r_} のXP (このシーズン)   今 "&IFERROR(TEXT(INDEX({xf},ROWS({xf})),"0.0"),"-")&"  /  計測 "&IFERROR(ROWS({xf}),0)&" 回"']])
        t.fmt(f"{a1(r0, c0)}:{a1(r0, c0 + 7)}", merge=True, bold=True, size=13, bg=color, color="#ffffff")
        t.put(r0 + 1, c0, [[f'=IFERROR(TEXT(MAX({xf}),"0.0"),"")']])
        t.put(r0 + 16, c0, [[f'=IFERROR(TEXT(MIN({xf}),"0.0"),"")']])
        t.fmt(f"{a1(r0 + 1, c0)}:{a1(r0 + 16, c0)}", color="#616161", align="right", bg="#fafafa")
        t.fmt(f"{a1(r0 + 1, c0)}", valign="top"); t.fmt(f"{a1(r0 + 16, c0)}", valign="bottom")
        t.put(r0 + 1, c0 + 1, [[f'=IFERROR(IF(ROWS({xf})<2,"(2回以上計測すると線が出ます)",SPARKLINE({xf},{{"charttype","line";"color","{color}";"linewidth",3}})),"(まだ計測なし)")']])
        t.fmt(f"{a1(r0 + 1, c0 + 1)}:{a1(r0 + 16, c0 + 7)}", merge=True, align="center", valign="middle", color="#9e9e9e", bg="#fafafa",
              border="#e0e0e0")
        t.put(r0 + 17, c0 + 1, [["← 古い計測"] + [""] * 5 + ["新しい計測 →"]])
        t.fmt(f"{a1(r0 + 17, c0 + 1)}:{a1(r0 + 17, c0 + 7)}", color="#9e9e9e", size=9)
        t.fmt(f"{a1(r0 + 17, c0 + 7)}", align="right")
    # シーズンごとの最高XP: A52 からシーズン (Xマッチをした季節、古い順) が並び、その行ごとに集計する
    NS = 30
    t.put(50, 1, [["シーズンごとの最高XP"], ["シーズン"] + RULES + ["X試合", "X勝率%"]])
    lines = []
    for k in range(NS):
        nm = f"$A{52 + k}"
        w, tt = wl(C, f'{X},{C}N2:N{N},{nm}')
        lines.append([f'=IF({nm}="","",IFERROR(MAXIFS({C}K2:K{N},{C}B2:B{N},"Xマッチ",{C}N2:N{N},{nm},{C}C2:C{N},{q(r_)}),""))' for r_ in RULES]
                     + [f'=IF({nm}="","",{tt})', f'=IF({nm}="","",{rate(w, tt)})'])
    t.put(52, 2, lines)
    t.put(52, 1, [[f'=IFERROR(UNIQUE(FILTER({C}N2:N{N},{C}B2:B{N}="Xマッチ")),"")']])
    t.fmt("A50", bold=True, size=13)
    t.fmt("A51:G51", bold=True, bg="#004d40", color="#ffffff", align="center")
    t.fmt(f"A51:G{51 + NS}", border="#b2dfdb", align="center")
    t.fmt(f"B52:E{51 + NS}", numfmt="0.0;;")
    t.grad(f"G52:G{51 + NS}")
    return t


def rules_tab():
    t = Tab("📊ルール・ステージ", "#fb8c00", 2)
    C = t.C
    t.title("🗺 ルール・ステージ別 (プライベートマッチを除く)")
    t.widths(1, [190] + [62] * 16)
    NP = f',{C}B2:B{N},"<>プライベートマッチ"'
    rules_all = RULES + ["ナワバリバトル"]
    nxt = t.table(4, 1, "ルール", [(r_, f'{NP},{C}C2:C{N},{q(r_)}') for r_ in rules_all])
    # ステージ: 登場した全ステージ (遊んだ回数の多い順) を AD 列に並べ、その行ごとに集計する
    u = f'UNIQUE(FILTER({C}D2:D{N},{C}D2:D{N}<>"",{C}B2:B{N}<>"プライベートマッチ"))'
    t.put(nxt, 1, [["ステージ (遊んだ多い順)"]])
    srow, NST = nxt + 2, 40
    ps = periods(C)
    h1 = ["ステージ"] + sum([[p, "", "", ""] for p, _ in ps], [])
    h2 = [""] + ["試合", "勝率%", "キル", "デス"] * len(ps)
    lines = []
    for i in range(NST):
        r = srow + 1 + i
        nm = f"$AD{r}"
        line = [f'=IF(LEN(AD{r})=0,"",AD{r})']
        for _, pc in ps:
            cr = apply_period(C, f'{NP},{C}D2:D{N},{nm}', pc)
            line += [f'=IF({nm}="","",{x[1:]})' for x in cells_for(C, cr)]
        lines.append(line)
    t.put(srow - 1, 1, [h1, h2] + lines)
    t.put(srow + 1, 30, [[f'=IFERROR(SORT({u},COUNTIFS({C}D2:D{N},{u},{C}B2:B{N},"<>プライベートマッチ"),FALSE),"")']])
    t.fmt(f"A{srow - 1}:Q{srow}", bold=True, bg="#37474f", color="#ffffff", align="center")
    for i in range(4):
        t.fmt(f"{a1(srow - 1, 2 + i * 4)}:{a1(srow - 1, 5 + i * 4)}", merge=True)
        t.grad(f"{a1(srow + 1, 3 + i * 4)}:{a1(srow + NST, 3 + i * 4)}")
        t.fmt(f"{a1(srow + 1, 3 + i * 4)}:{a1(srow + NST, 3 + i * 4)}", bold=True)
    t.fmt(f"A{srow + 1}:A{srow + NST}", bold=True, bg="#fff3e0")
    t.fmt(f"A{srow - 1}:Q{srow + NST}", align="center")
    t.fmt(f"A{srow + 1}:A{srow + NST}", align="left")
    t.fmt("AD:AE", color="#ffffff")
    # グラフ: ルール別の勝率 (直近100 / シーズン / 全期間)
    t.put(4, 20, [["ルール", "直近100戦", "シーズン", "全期間"]] +
          [[r_, f"=IFERROR(VALUE(G{6 + i}),0)", f"=IFERROR(VALUE(K{6 + i}),0)", f"=IFERROR(VALUE(O{6 + i}),0)"] for i, r_ in enumerate(rules_all)])
    t.chart("COLUMN", [f"T4:W{4 + len(rules_all)}"], 4, 18, 760, 380, "ルール別の勝率 (%)",
            colors=["#1e88e5", "#43a047", "#bdbdbd"], vAxis={"minValue": 0, "maxValue": 100})
    t.chart("BAR", [f"A{srow + 1}:A{srow + 25}", f"G{srow + 1}:G{srow + 25}"], srow, 18, 760, 700,
            "ステージ別の勝率 (直近100戦, %)", headers=0, colors=["#fb8c00"], legend="none", hAxis={"minValue": 0, "maxValue": 100})
    return t


def weapons_tab():
    t = Tab("📊ブキ", "#8e24aa", 3)
    C = t.C
    t.title("🔫 ブキ (プライベートマッチを除く)")
    t.widths(1, [190] + [62] * 8 + [30, 190] + [62] * 8)
    np_ = f'({C}B2:B{N}<>"プライベートマッチ")'

    def matchup(cols, side):  # そのブキがいた試合のうち新しい100戦
        return keyed_table(C, [cc(C, c) for c in cols], np_, f"{side}のブキ", limit=40, short=True)
    t.put(4, 1, [["自分のブキ"]])
    t.put(5, 1, [[keyed_table(C, [f"{C}J2:J{N}"], np_, "ブキ", limit=25)]])
    t.fmt("A4", bold=True, size=13); t.fmt("A5:E5", bold=True, bg="#4a148c", color="#ffffff", align="center", wrap=True)
    t.fmt("C6:C30", numfmt="0.0"); t.fmt("E6:E30", numfmt="0.0")
    t.grad("C6:C30"); t.grad("E6:E30")
    t.put(32, 1, [["敵にいたブキとの相性 (そのブキがいた直近100戦)"] + [""] * 9 + ["味方にいたブキ (そのブキがいた直近100戦)"],
                  [matchup("VWXY", "敵")] + [""] * 9 + [matchup("STU", "味方")]])
    t.fmt("A32:K32", bold=True, size=13)
    t.fmt("A33:C33", bold=True, bg="#4a148c", color="#ffffff", align="center")
    t.fmt("K33:M33", bold=True, bg="#4a148c", color="#ffffff", align="center")
    t.fmt("C34:C80", numfmt="0.0"); t.fmt("M34:M80", numfmt="0.0")
    t.grad("C34:C80"); t.grad("M34:M80")
    t.chart("BAR", ["A33:A53", "C33:C53"], 32, 5, 560, 640, "敵のブキ別の勝率 (よく当たる20種, %)", headers=1,
            colors=[RED], legend="none", hAxis={"minValue": 0, "maxValue": 100})
    return t


def time_tab():
    t = Tab("📊時間帯・曜日", "#1e88e5", 4)
    C = t.C
    t.title("🕒 時間帯・曜日 (プライベートマッチを除く)")
    t.widths(1, [110] + [62] * 16)
    NP = f',{C}B2:B{N},"<>プライベートマッチ"'
    nxt = t.table(4, 1, "時間帯", [(f"{h}時台", f'{NP},{C}P2:P{N},{h}') for h in range(24)], kd=False)
    t.table(nxt, 1, "曜日", [(f"{d}曜日", f'{NP},{C}Q2:Q{N},{i}') for i, d in enumerate("月火水木金土日", 1)], kd=False)
    # グラフ: 時間帯ごとの試合数と勝率
    t.put(4, 20, [["時間帯", "試合 (シーズン)", "勝率% (シーズン)", "試合 (全期間)", "勝率% (全期間)"]] +
          [[f"{h}時", f"=IFERROR(VALUE(F{6 + h}),0)", f"=IFERROR(VALUE(G{6 + h}),)", f"=IFERROR(VALUE(H{6 + h}),0)", f"=IFERROR(VALUE(I{6 + h}),)"] for h in range(24)])
    t.chart("COMBO", ["T4:T28", "W4:X28"], 4, 12, 900, 420, "時間帯ごとの試合数と勝率 (全期間)",
            seriesType="bars", series={0: {"targetAxisIndex": 0, "color": "#90caf9"}, 1: {"type": "line", "targetAxisIndex": 1, "color": GREEN, "lineWidth": 3, "pointSize": 6}},
            vAxes={0: {"title": "試合数"}, 1: {"title": "勝率%", "minValue": 0, "maxValue": 100}})
    return t


def seasons_tab():
    t = Tab("📊シーズンの歩み", "#6d4c41", 5)
    C = t.C
    t.put(1, 1, [["📅 シーズンごとの成績"]])
    t.fmt("A1:L1", merge=True, size=18, bold=True, bg="#263238", color="#ffffff")
    seasons = [f"{y}{s}" for y in range(2026, 2030) for s in "春夏秋冬"]
    hdr = ["シーズン", "試合", "勝率%", "キル", "デス", "X 試合", "X 勝率%", "バンカラ 試合", "バンカラ 勝率%", "レギュラー 試合", "レギュラー 勝率%"]
    rows = []
    for sn in seasons:
        sc = f',{C}N2:N{N},{q(sn)}'
        line = [sn] + cells_for(C, sc + f',{C}B2:B{N},"<>プライベートマッチ"')
        for m in ('"Xマッチ"', '"バンカラ*"', '"レギュラーマッチ"'):
            line += cells_for(C, sc + f',{C}B2:B{N},{m}', kd=False)
        rows.append(line)
    t.put(3, 1, [hdr] + rows)
    t.put(2, 1, [["プライベートマッチを除いた成績です"]])
    last = 3 + len(seasons)
    t.fmt("A3:K3", bold=True, bg="#4e342e", color="#ffffff", align="center", wrap=True)
    t.fmt(f"A3:K{last}", border="#d7ccc8", align="center")
    for c in "CGIK":
        t.grad(f"{c}4:{c}{last}")
    t.widths(1, [110] + [75] * 10)
    t.put(3, 20, [["シーズン", "全体", "Xマッチ", "バンカラ"]] +
          [[sn, f"=IFERROR(VALUE(C{4 + i}),)", f"=IFERROR(VALUE(G{4 + i}),)", f"=IFERROR(VALUE(I{4 + i}),)"] for i, sn in enumerate(seasons)])
    t.chart("LINE", [f"T3:W{last}"], last + 3, 1, 1000, 420, "シーズンごとの勝率 (%)",
            colors=["#424242", "#00897b", "#fb8c00"], lineWidth=3, pointSize=7, interpolateNulls=False,
            vAxis={"minValue": 0, "maxValue": 100})
    return t


MEMO_SHEET = "📝備考"  # 🤝プラベ の C列 (備考) に書いた内容をしまうシート。apps_script.gs の onEdit と合わせる


def private_tab():
    t = Tab("🤝プラベ", "#d81b60", 6, calc=CX, rows=1400)  # 過去の録画のプラベも含めて集計する
    C = t.C
    t.put(1, 1, [["🤝 プライベートマッチ (対抗戦・ランダム対抗戦 / inkWave は別タブ・過去の録画も含む)"],
                 ["続けて遊んだプラベを1つの「会」にまとめています (前のプラベから40分以上あくか、間に別のモードが入ったら次の会)。"
                  "味方3人がほぼ同じなら「対抗戦」、入れ替わっていれば「ランダム対抗戦」。名前の後の数字は、その会で一緒/相手だった試合数。下の方に全試合の一覧があります。"
                  "　✏ 会の一覧のいちばん右「備考」(黄色の列) に、そのまま書き込めます (例: XP27)。書いた備考は「📝備考」シートにしまわれ、会の並びが変わってもその会についていきます。"]])
    t.fmt("A1:X1", merge=True, size=18, bold=True, bg="#263238", color="#ffffff")
    t.fmt("A2:X2", merge=True, color="#616161", wrap=True)
    # --- 会の一覧 (row 19〜): Z列 に会の番号 (新しい順) を並べ、その行ごとに MAP で集計する ---
    U, A_, L_ = f"{C}U2:U{N}", f"{C}A2:A{N}", f"{C}L2:L{N}"
    NS = 60
    last = 19 + NS

    def m(body):
        return f'=MAP(Z20:Z{last},LAMBDA(i,IF(i="","",{body})))'

    def names(cols, k):  # その会によくいた人 上位 k 人 "名前(試合数)"
        arr = ",".join(cc(C, c) for c in cols)
        return (f'IFERROR(LET(n,TOCOL(FILTER({{{arr}}},{U}=i),1),'
                f'nf,FILTER(n,ISERROR(FIND("?",n)),n<>""),u,UNIQUE(nf),c,ARRAYFORMULA(MMULT(--(u=TRANSPOSE(nf)),SEQUENCE(ROWS(nf),1,1,0))),'
                f's,SORT(HSTACK(u,c),2,FALSE),TEXTJOIN(" / ",TRUE,BYROW(ARRAY_CONSTRAIN(s,{k},2),LAMBDA(r,INDEX(r,1,1)&"("&INDEX(r,1,2)&")")))),"")')
    games, win = f"COUNTIFS({U},i)", f"COUNTIFS({U},i,{L_},1)"
    # C列 備考: ここに書くと Apps Script (onEdit) が「📝備考」シートにしまい、この式で表示する (会の並びが変わってもその会についていく)
    memo = f"""=VSTACK("備考",MAP(A20:A79,D20:D79,LAMBDA(d,tm,IF(d="","",IFERROR(VLOOKUP(LEFT(d,10)&" "&LEFT(tm,5),'{MEMO_SHEET}'!A:B,2,FALSE),"")))))"""
    hdr = ["日付", "種類", memo, "時間 (最初〜最後の試合)", "試合", "勝", "負", "勝率%", "ルール", "味方によくいた人", "相手によくいた人", "キル", "デス"]
    body = [m(f'TEXT(MINIFS({A_},{U},i),"yyyy/mm/dd(ddd)")'),
            m(f'VLOOKUP(i,{C}AR2:AS{SES},2,FALSE)'),
            "",
            m(f'TEXT(MINIFS({A_},{U},i),"hh:mm")&" 〜 "&TEXT(MAXIFS({A_},{U},i),"hh:mm")'),
            m(games), m(win), m(f"COUNTIFS({U},i,{L_},0)"), m(f"ROUND(100*{win}/{games},1)"),
            m(f'SUBSTITUTE(TEXTJOIN("・",TRUE,UNIQUE(FILTER({C}C2:C{N},{U}=i))),"ガチ","")'),
            m(names("KLM", 3)), m(names("NOPQ", 4)),
            m(f"ROUND(AVERAGEIFS({C}F2:F{N},{U},i),1)"), m(f"ROUND(AVERAGEIFS({C}G2:G{N},{U},i),1)")]
    t.ops[1:1] = [{"op": "ensure", "name": MEMO_SHEET, "header": ["会 (日付 開始時刻)", "備考", "種類"], "tabColor": "#d81b60"},
                  {"op": "hide", "name": MEMO_SHEET}]  # しまう場所なので隠しておく (消すと備考が消える)
    t.put(19, 1, [hdr, body])
    t.put(20, 26, [[f'=IFERROR(ARRAY_CONSTRAIN(SORT(UNIQUE(FILTER({U},{U}<>"",{xr("AL")}<>"inkWave")),1,FALSE),{NS},1),"")']])
    t.fmt("Z:Z", color="#ffffff")
    t.fmt("A19:M19", bold=True, bg="#880e4f", color="#ffffff", align="center", wrap=True)
    t.fmt(f"A20:M{last}", align="center"); t.fmt(f"J20:K{last}", align="left", wrap=True)
    t.fmt(f"C20:C{last}", bg="#fffde7", wrap=True, color="#4e342e", bold=True, align="left")
    t.fmt(f"A20:A{last}", bold=True)
    t.color_text(f"B20:B{last}", "対抗戦", "#1565c0")
    t.color_text(f"B20:B{last}", "ランダム対抗戦", "#6a1b9a")
    t.grad(f"H20:H{last}")
    t.widths(1, [130, 110, 180, 120, 50, 40, 40, 60, 120, 300, 340, 50, 50])
    # グラフ: よく組んだ人 / よく戦った人 (試合数・上位12人)。下の「人ごと」の表 (N列・T列) から
    t.chart("BAR", ["N19:N31", "Q19:Q31"], 3, 1, 600, 330, "よく組んだ人 (試合数・inkWave以外)", colors=["#d81b60"], legend="none")
    t.chart("BAR", ["T19:T31", "W19:W31"], 3, 1, 600, 330, "よく戦った人 (試合数・inkWave以外)", dx=620, colors=["#1565c0"], legend="none")
    # --- 人ごと (inkWave 以外のプラベ): 組んだ / 戦った。その人がいた試合のうち新しい100戦 ---
    pv = f'({C}B2:B{N}="プライベートマッチ")*({xr("AL")}<>"inkWave")'

    def person(cols, lab):
        return keyed_table(C, [cc(C, c) for c in cols], pv, lab, limit=50)
    t.put(18, 14, [["人ごと (inkWave 以外のプラベ)"], [person("KLM", "味方として組んだ人")] + [""] * 5 + [person("NOPQ", "相手として戦った人")]])
    t.fmt("N18", bold=True, size=13)
    t.fmt("N19:R19", bold=True, bg="#880e4f", color="#ffffff", align="center", wrap=True)
    t.fmt("T19:X19", bold=True, bg="#880e4f", color="#ffffff", align="center", wrap=True)
    t.fmt("O20:R70", align="center", numfmt="0.#"); t.fmt("U20:X70", align="center", numfmt="0.#")
    t.grad("P20:P70"); t.grad("R20:R70"); t.grad("V20:V70"); t.grad("X20:X70")
    t.widths(14, [150, 60, 60, 60, 60, 20, 150, 60, 60, 60, 60])
    # --- 全試合の一覧 (新しい順) ---
    R0 = 21 + NS
    t.put(R0, 1, [["全試合 (新しい順)"], ["会の種類"] + MATCH_HDR])
    cols = [xr("AL")] + match_cols()
    t.put(R0 + 2, 1, [[f'=IFERROR(SORT(FILTER(HSTACK({",".join(cols)},{xr("O")}),{C}B2:B{N}="プライベートマッチ",{xr("AL")}<>"inkWave"),{len(cols) + 1},FALSE),"")']])
    t.fmt(f"A{R0}", bold=True, size=13)
    style_match_list(t, R0 + 1, len(cols))
    t.fmt(f"R{R0 + 2}:R{R0 + 1500}", color="#ffffff")  # 並べ替え用の番号を隠す
    t.ops.append({"op": "freeze", "sheet": t.name, "rows": 0})
    return t


INK_TABS = 2  # inkWave の開催の数 (開催ごとに1タブ)


def inkwave_tab(ev):
    t = Tab(f"🌊InkWave{'①②③④⑤⑥⑦⑧⑨'[ev - 1]}", "#0277bd", 6 + ev, calc=CX, rows=1400)
    E = "$B$2"  # 開催番号
    AM, AO, AP, L_, A_ = xr("AM"), xr("AO"), xr("AP"), xr("L"), xr("A")
    ev_c = f'{AM},{E}'
    t.put(1, 1, [[f"🌊 inkWave 第{ev}回 (チーム: {TEAM_TAG})"],
                 ["開催 →", ev, f'=IF(COUNTIF({AM},{E})=0,"(まだ記録なし)",TEXT(MINIFS({A_},{AM},{E}),"yyyy/m/d(ddd)")&" 〜 "&TEXT(MAXIFS({A_},{AM},{E}),"m/d(ddd)")'
                                 f'&"   遊んだ日 "&COUNTUNIQUE(FILTER(INT({A_}),{AM}={E}))&"日")'],
                 ["inkWave: 固定チームのリーグ戦 (約4週間)。1 WAVE = 3本勝負で必ず3回戦う。1戦目は運営指定ルール、2戦目・3戦目はそれぞれのチームが選んだルール (ルール・ステージは被らない)。"
                  "WAVE は録画から自動でまとめています (相手が変わったら次の WAVE)。録画が欠けた WAVE は結果が ? になります。"]])
    t.fmt("A1:P1", merge=True, size=18, bold=True, bg="#01579b", color="#ffffff")
    t.fmt("A2", bold=True, align="right"); t.fmt("B2", bg="#fff9c4", bold=True, size=12, align="center"); t.fmt("C2:P2", merge=True, bold=True, color="#01579b")
    t.fmt("A3:P3", merge=True, color="#616161", wrap=True, size=9)
    t.ops.append({"op": "height", "sheet": t.name, "row": 3, "h": 34})
    # --- WAVE の一覧 (row 22〜) ---
    WR, NW = 22, 48
    waves = f'SEQUENCE(MAX(1,IFERROR(MAXIFS({AO},{AM},{E}),0)))'

    def wm(body):
        return f'=IFERROR(MAP({waves},LAMBDA(w,IF(COUNTIFS({ev_c},{AO},w)=0,"",{body}))),"")'

    def battle(k):
        return (f'IFERROR(LET(r,FILTER(HSTACK({xr("C")},{xr("D")},{xr("E")}),{AM}={E},{AO}=w,{AP}={k}),'
                f'SUBSTITUTE(INDEX(r,1,1),"ガチ","")&" / "&INDEX(r,1,2)&"  "&IF(INDEX(r,1,3)="WIN","○","×")),"(録画なし)")')
    wins, loses = f'COUNTIFS({ev_c},{AO},w,{L_},1)', f'COUNTIFS({ev_c},{AO},w,{L_},0)'
    opp = f'TEXTJOIN("・",TRUE,UNIQUE(TOCOL(FILTER(HSTACK({xr("AA")},{xr("AB")},{xr("AC")},{xr("AD")}),{AM}={E},{AO}=w),1)))'
    mem = f'TEXTJOIN("・",TRUE,UNIQUE(TOCOL(ARRAYFORMULA(REGEXREPLACE(FILTER(HSTACK({xr("X")},{xr("Y")},{xr("Z")}),{AM}={E},{AO}=w),"^.*?[_.]","")),1)))'
    t.put(WR - 1, 1, [["WAVE の結果 (古い順)"], ["WAVE", "日時", "結果", "スコア", "1戦目 (指定ルール)", "2戦目", "3戦目", "相手 (名前)", "味方 (自分以外)"],
                      [f'=IFERROR({waves},"")',
                       wm(f'TEXT(MINIFS({A_},{ev_c},{AO},w),"m/d(ddd) hh:mm")'),
                       wm(f'IF({wins}>=2,"WIN",IF({loses}>=2,"LOSE","?"))'),
                       wm(f'{wins}&" - "&{loses}'),
                       wm(battle(1)), wm(battle(2)), wm(battle(3)), wm(opp), wm(mem)]])
    t.fmt(f"A{WR - 1}", bold=True, size=13)
    t.fmt(f"A{WR}:I{WR}", bold=True, bg="#01579b", color="#ffffff", align="center")
    t.fmt(f"A{WR + 1}:G{WR + NW}", align="center"); t.fmt(f"H{WR + 1}:I{WR + NW}", wrap=True, size=9)
    t.color_text(f"C{WR + 1}:C{WR + NW}", "WIN", GREEN)
    t.color_text(f"C{WR + 1}:C{WR + NW}", "LOSE", RED)
    # --- まとめ (row 5) ---
    wl_rng = f"C{WR + 1}:C{WR + NW}"
    bw, bt = f'COUNTIFS({ev_c},{L_},1)', f'(COUNTIFS({ev_c},{L_},1)+COUNTIFS({ev_c},{L_},0))'
    t.put(5, 1, [["WAVE", "WAVE 勝", "WAVE 負", "WAVE 勝率%", "バトル", "勝", "負", "バトル勝率%", "平均キル", "平均デス", "結果不明の WAVE"],
                 [f'=COUNTIF({wl_rng},"?*")', f'=COUNTIF({wl_rng},"WIN")', f'=COUNTIF({wl_rng},"LOSE")',
                  '=IFERROR(ROUND(100*B6/(B6+C6),1),"")', f"={bt}", f"={bw}", f'=COUNTIFS({ev_c},{L_},0)',
                  '=IFERROR(ROUND(100*F6/E6,1),"")', f'=IFERROR(ROUND(AVERAGEIFS({xr("F")},{ev_c}),1),"")',
                  f'=IFERROR(ROUND(AVERAGEIFS({xr("G")},{ev_c}),1),"")', f'=COUNTIF({wl_rng},"?")']])
    t.fmt("A5:K5", bold=True, bg="#0277bd", color="#ffffff", align="center", wrap=True)
    t.fmt("A6:K6", bold=True, size=16, align="center", border="#b3e5fc")
    t.grad("D6"); t.grad("H6")
    # --- ルール別 (row 8) ---
    rrows = [["ルール", "バトル", "勝率%", "1戦目 (指定)", "勝率%", "2・3戦目 (選択)", "勝率%"]]
    for r_ in RULES + ["ナワバリバトル"]:
        base = f'{ev_c},{xr("C")},{q(r_)}'

        def wr(extra=""):
            w_, t_ = f'COUNTIFS({base}{extra},{L_},1)', f'(COUNTIFS({base}{extra},{L_},1)+COUNTIFS({base}{extra},{L_},0))'
            return [f"={t_}", f"={rate(w_, t_)}"]
        rrows.append([r_.replace("ガチ", "")] + wr() + wr(f',{AP},1') + wr(f',{AP},">=2"'))
    t.put(8, 1, rrows)
    t.fmt("A8:G8", bold=True, bg="#0277bd", color="#ffffff", align="center", wrap=True)
    t.fmt("A9:G13", align="center", border="#b3e5fc"); t.fmt("A9:A13", bold=True, bg="#e1f5fe")
    for rng in ("C9:C13", "E9:E13", "G9:G13"):
        t.grad(rng)
    # --- ステージ別 (row 8, 右) ---
    t.put(8, 9, [[f'=IFERROR(QUERY({{{xr("D")},{L_},{AM}}},"select Col1, count(Col1), avg(Col2)*100 where Col3 = "&{E}&" and Col1 <> \'\' '
                  f'group by Col1 order by count(Col1) desc label Col1 \'ステージ\', count(Col1) \'バトル\', avg(Col2)*100 \'勝率%\'",0),"")']])
    t.fmt("I8:K8", bold=True, bg="#0277bd", color="#ffffff", align="center")
    t.fmt("I9:K16", align="center"); t.fmt("K9:K16", numfmt="0.#"); t.grad("K9:K16")
    # --- メンバー別 (row 8, 右端) ---
    memq = ";".join(f'REGEXREPLACE({xr(c)},"^.*?[_.]",""),{L_},{AM}' for c in ("W", "X", "Y", "Z"))
    t.put(8, 13, [[f'=IFERROR(ARRAYFORMULA(QUERY({{{memq}}},"select Col1, count(Col1), avg(Col2)*100 where Col3 = "&{E}&" and Col1 <> \'\' and not Col1 contains \'?\' '
                   f'group by Col1 order by count(Col1) desc label Col1 \'出場メンバー\', count(Col1) \'出場\', avg(Col2)*100 \'勝率%\'",0)),"")']])
    t.fmt("M8:O8", bold=True, bg="#0277bd", color="#ffffff", align="center")
    t.fmt("M9:O18", align="center"); t.fmt("O9:O18", numfmt="0.#"); t.grad("O9:O18")
    # --- 全バトル (古い順) ---
    R0 = WR + NW + 3
    t.put(R0, 1, [["全バトル (古い順)"], ["WAVE", "何戦目"] + MATCH_HDR])
    cols = [xr("AO"), xr("AP")] + match_cols()
    t.put(R0 + 2, 1, [[f'=IFERROR(SORT(FILTER(HSTACK({",".join(cols)},{xr("O")}),{AM}={E}),{len(cols) + 1},TRUE),"")']])
    t.fmt(f"A{R0}", bold=True, size=13)
    style_match_list(t, R0 + 1, len(cols))
    t.fmt(f"{a1(R0 + 2, len(cols) + 1)}:{a1(R0 + 1300, len(cols) + 1)}", color="#ffffff")
    t.widths(1, [60, 125, 130, 70, 190, 190, 190, 300, 230, 150, 60, 60, 150, 60, 60, 150, 150, 150])
    t.ops.append({"op": "freeze", "sheet": t.name, "rows": 0})
    return t


# ==================================================================
def cleanup(src):
    """古いタブを消し、全記録 → 過去の録画 に名前を変えて、手元の CSV で書き直す"""
    names = sheet_names()
    print("今あるタブ:", names)
    ops = []
    if "全記録" in names and ARCHIVE not in names:
        ops.append({"op": "rename", "name": "全記録", "to": ARCHIVE})
    if src not in names:
        ops.append({"op": "reset", "name": src})
    keep = {"全記録", ARCHIVE, src}
    ops += [{"op": "delete", "name": n} for n in names if n not in keep]  # 記録のシートを残してから消す (0枚にはできない)
    call(ops)
    upload_archive()
    print("整理しました:", sheet_names())

def sched_tab():
    """_inkWave予定: 予定表 (library/inkwave.json) の WAVE を1行ずつ並べた隠しシート"""
    t = Tab(SCHED, "#9e9e9e", None, rows=SCHED_N, cols=6, grid=True)
    rows = [["開催", "日付", "何日目", "WAVE", "始まり", "30分の枠"]]
    for name, waves in SCHEDULE:
        for d, n, k, st in waves:
            rows.append([name, f"=DATE({d.year},{d.month},{d.day})", n, k,
                         f"=DATE({st.year},{st.month},{st.day})+TIME({st.hour},{st.minute},0)", slot_key(st)])
    assert len(rows) <= SCHED_N
    t.put(1, 1, rows)
    t.fmt("A1:F1", bold=True, bg="#eeeeee")
    t.fmt(f"B2:B{SCHED_N}", numfmt="yyyy/mm/dd(ddd)")
    t.fmt(f"E2:E{SCHED_N}", numfmt="yyyy/mm/dd hh:mm")
    t.ops.append({"op": "move", "name": SCHED, "index": max(0, len(sheet_names()) - 1)})  # 新しく作ると今のタブの隣に入るので、いちばん後ろへ
    t.ops.append({"op": "hide", "name": SCHED})
    return t


def sched_range(i):
    """i 番目の開催の、_inkWave予定 の中の行の範囲 (データの何番目から何番目か。1 から数える)"""
    lo = 1 + sum(len(w) for _, w in SCHEDULE[:i])
    return lo, lo + len(SCHEDULE[i][1]) - 1


def inkwave_sched_tab(i):
    """予定表のある開催のタブ。予定の WAVE を全部並べて、試合が無い WAVE は「不参加?」にする"""
    name, waves = SCHEDULE[i]
    lo, hi = sched_range(i)
    NW = hi - lo + 1
    t = Tab(f"🌊InkWave {name}", "#0277bd", 6 + INK_TABS + i + 1, calc=CX, rows=NW + 1400)
    AW, AL, AY, L_ = xr("AW"), xr("AL"), xr("AY"), xr("L")
    SD = lambda c: f"{ref(SCHED)}${c}$2:${c}${SCHED_N}"  # noqa: E731
    ev_c = f'{AW},">={lo}",{AW},"<={hi}",{AL},"inkWave"'  # COUNTIFS の条件: この開催の inkWave の試合
    inev = f'(ISNUMBER({AW})*({AW}>={lo})*({AW}<={hi})*({AL}="inkWave"))'  # 同じ条件の 1/0 の列
    d0, d1 = waves[0][0], waves[-1][0]
    t.put(1, 1, [[f"🌊 inkWave {name} (チーム: {TEAM_TAG})"],
                 ["予定 →", f"{d0:%Y/%m/%d} 〜 {d1:%m/%d}  {waves[-1][1]}日 / {NW} WAVE",
                  f'="今日までの WAVE "&COUNTIFS({SD("E")},"<="&NOW(),{SD("A")},{q(name)})&"  (参加 "&(COUNTIF(C{24}:C{23 + NW},"?*")-COUNTIF(C{24}:C{23 + NW},"不参加?"))&")"'],
                 ["予定表 (library/inkwave.json) の時間帯にやったプラベを inkWave の試合にしています。WAVE の始まりの5分前から25分後までに始まった試合を、その WAVE の試合に数えます。"
                  "同じ WAVE で同じルールを2回やったら練習試合として外します。試合が無い WAVE は「不参加?」(自分が出ていないだけか、録画が無かっただけかもしれません)。"]])
    t.fmt("A1:P1", merge=True, size=18, bold=True, bg="#01579b", color="#ffffff")
    t.fmt("A2", bold=True, align="right"); t.fmt("B2", bold=True, color="#01579b"); t.fmt("C2:P2", merge=True, bold=True, color="#01579b")
    t.fmt("A3:P3", merge=True, color="#616161", wrap=True, size=9)
    t.ops.append({"op": "height", "sheet": t.name, "row": 3, "h": 34})
    # --- WAVE の一覧 (row 23〜): 予定の WAVE を全部 (まだ来ていない WAVE は空) ---
    WR = 23
    ks = f"SEQUENCE({NW},1,{lo})"

    def wm(body):
        return f'=IFERROR(MAP({ks},LAMBDA(k,IF(INDEX({SD("E")},k)>NOW(),"",{body}))),"")'

    def battle(j):
        return (f'IFERROR(LET(r,FILTER(HSTACK({xr("C")},{xr("D")},{xr("E")}),{AW}=k,{AY}={j}),'
                f'SUBSTITUTE(INDEX(r,1,1),"ガチ","")&" / "&INDEX(r,1,2)&"  "&IF(INDEX(r,1,3)="WIN","○","×")),"")')
    n_, wins, loses = f'COUNTIFS({AW},k,{AL},"inkWave")', f'COUNTIFS({AW},k,{AL},"inkWave",{L_},1)', f'COUNTIFS({AW},k,{AL},"inkWave",{L_},0)'
    opp = f'TEXTJOIN("・",TRUE,UNIQUE(TOCOL(FILTER(HSTACK({xr("AA")},{xr("AB")},{xr("AC")},{xr("AD")}),{AW}=k,{AL}="inkWave"),1)))'
    mem = f'TEXTJOIN("・",TRUE,UNIQUE(TOCOL(ARRAYFORMULA(REGEXREPLACE(FILTER(HSTACK({xr("X")},{xr("Y")},{xr("Z")}),{AW}=k,{AL}="inkWave"),"^.*?[_.]","")),1)))'
    t.put(WR - 1, 1, [["WAVE の結果 (予定の順)"], ["日目-WAVE", "日時", "結果", "スコア", "1戦目 (指定ルール)", "2戦目", "3戦目", "相手 (名前)", "味方 (自分以外)"],
                      [f'=MAP({ks},LAMBDA(k,INDEX({SD("C")},k)&"-"&INDEX({SD("D")},k)))',
                       f'=MAP({ks},LAMBDA(k,TEXT(INDEX({SD("E")},k),"m/d(ddd) hh:mm")))',
                       wm(f'IF({n_}=0,"不参加?",IF({wins}>=2,"WIN",IF({loses}>=2,"LOSE","?")))'),
                       wm(f'IF({n_}=0,"",{wins}&" - "&{loses})'),
                       wm(battle(1)), wm(battle(2)), wm(battle(3)), wm(f'IF({n_}=0,"",{opp})'), wm(f'IF({n_}=0,"",{mem})')]])
    t.fmt(f"A{WR - 1}", bold=True, size=13)
    t.fmt(f"A{WR}:I{WR}", bold=True, bg="#01579b", color="#ffffff", align="center")
    t.fmt(f"A{WR + 1}:G{WR + NW}", align="center"); t.fmt(f"H{WR + 1}:I{WR + NW}", wrap=True, size=9)
    t.color_text(f"C{WR + 1}:C{WR + NW}", "WIN", GREEN)
    t.color_text(f"C{WR + 1}:C{WR + NW}", "LOSE", RED)
    t.color_text(f"C{WR + 1}:C{WR + NW}", "不参加?", "#9e9e9e")
    # --- まとめ (row 5) ---
    wl_rng = f"C{WR + 1}:C{WR + NW}"
    bw, bt = f'COUNTIFS({ev_c},{L_},1)', f'(COUNTIFS({ev_c},{L_},1)+COUNTIFS({ev_c},{L_},0))'
    t.put(5, 1, [["参加した WAVE", "WAVE 勝", "WAVE 負", "WAVE 勝率%", "バトル", "勝", "負", "バトル勝率%", "平均キル", "平均デス", "結果不明の WAVE", "不参加? の WAVE"],
                 [f'=COUNTIF({wl_rng},"?*")-L6', f'=COUNTIF({wl_rng},"WIN")', f'=COUNTIF({wl_rng},"LOSE")',
                  '=IFERROR(ROUND(100*B6/(B6+C6),1),"")', f"={bt}", f"={bw}", f'=COUNTIFS({ev_c},{L_},0)',
                  '=IFERROR(ROUND(100*F6/E6,1),"")', f'=IFERROR(ROUND(AVERAGEIFS({xr("F")},{ev_c}),1),"")',
                  f'=IFERROR(ROUND(AVERAGEIFS({xr("G")},{ev_c}),1),"")', f'=COUNTIF({wl_rng},"?")', f'=COUNTIF({wl_rng},"不参加?")']])
    t.fmt("A5:L5", bold=True, bg="#0277bd", color="#ffffff", align="center", wrap=True)
    t.fmt("A6:L6", bold=True, size=16, align="center", border="#b3e5fc")
    t.grad("D6"); t.grad("H6")
    # --- ルール別 (row 8) ---
    rrows = [["ルール", "バトル", "勝率%", "1戦目 (指定)", "勝率%", "2・3戦目 (選択)", "勝率%"]]
    for r_ in RULES + ["ナワバリバトル"]:
        base = f'{ev_c},{xr("C")},{q(r_)}'

        def wr(extra=""):
            w_, t_ = f'COUNTIFS({base}{extra},{L_},1)', f'(COUNTIFS({base}{extra},{L_},1)+COUNTIFS({base}{extra},{L_},0))'
            return [f"={t_}", f"={rate(w_, t_)}"]
        rrows.append([r_.replace("ガチ", "")] + wr() + wr(f',{AY},1') + wr(f',{AY},">=2"'))
    t.put(8, 1, rrows)
    t.fmt("A8:G8", bold=True, bg="#0277bd", color="#ffffff", align="center", wrap=True)
    t.fmt("A9:G13", align="center", border="#b3e5fc"); t.fmt("A9:A13", bold=True, bg="#e1f5fe")
    for rng in ("C9:C13", "E9:E13", "G9:G13"):
        t.grad(rng)
    # --- ステージ別 (row 8, 右) ---
    t.put(8, 9, [[f'=IFERROR(QUERY(ARRAYFORMULA({{{xr("D")},{L_},{inev}}}),"select Col1, count(Col1), avg(Col2)*100 where Col3 = 1 and Col1 <> \'\' '
                  f'group by Col1 order by count(Col1) desc label Col1 \'ステージ\', count(Col1) \'バトル\', avg(Col2)*100 \'勝率%\'",0),"")']])
    t.fmt("I8:K8", bold=True, bg="#0277bd", color="#ffffff", align="center")
    t.fmt("I9:K16", align="center"); t.fmt("K9:K16", numfmt="0.#"); t.grad("K9:K16")
    # --- メンバー別 (row 8, 右端) ---
    memq = ";".join(f'REGEXREPLACE({xr(c)},"^.*?[_.]",""),{L_},{inev}' for c in ("W", "X", "Y", "Z"))
    t.put(8, 13, [[f'=IFERROR(ARRAYFORMULA(QUERY({{{memq}}},"select Col1, count(Col1), avg(Col2)*100 where Col3 = 1 and Col1 <> \'\' and not Col1 contains \'?\' '
                   f'group by Col1 order by count(Col1) desc label Col1 \'出場メンバー\', count(Col1) \'出場\', avg(Col2)*100 \'勝率%\'",0)),"")']])
    t.fmt("M8:O8", bold=True, bg="#0277bd", color="#ffffff", align="center")
    t.fmt("M9:O18", align="center"); t.fmt("O9:O18", numfmt="0.#"); t.grad("O9:O18")
    # --- 全バトル (古い順) ---
    R0 = WR + NW + 3
    t.put(R0, 1, [["全バトル (古い順)"], ["日目-WAVE", "何戦目"] + MATCH_HDR])
    wv = f'ARRAYFORMULA(IFERROR(VLOOKUP({AW},HSTACK(SEQUENCE({SCHED_N - 1}),{SD("C")}&"-"&{SD("D")}),2,FALSE),""))'
    cols = [wv, AY] + match_cols()
    t.put(R0 + 2, 1, [[f'=IFERROR(SORT(FILTER(HSTACK({",".join(cols)},{xr("O")}),{inev}=1),{len(cols) + 1},TRUE),"")']])
    t.fmt(f"A{R0}", bold=True, size=13)
    style_match_list(t, R0 + 1, len(cols))
    t.fmt(f"{col_letter(len(cols) + 1)}{R0 + 2}:{col_letter(len(cols) + 1)}{R0 + 1500}", color="#ffffff")  # 並べ替え用の番号を隠す
    t.ops.append({"op": "freeze", "sheet": t.name, "rows": 0})
    return t


def build_tabs(src="試合記録", only=None):
    """作るタブを順に並べて返す (only: 名前にその字を含むタブだけ)"""
    def want(name):
        return not only or any(o in name for o in only)

    S, ARC = ref(src), ref(ARCHIVE)
    builders = [
        (CALC, lambda: calc_tab(CALC, CALC_HDR, calc_formulas(C_LIVE, copy_live(S)))),
        (SCHED, sched_tab),  # _計算X の式が参照するので先に作る
        (CALCX, lambda: calcx_tab(S, ARC)),
        ("ダッシュボード", dashboard_tab),
        ("Xマッチ", xmatch_tab),
        ("ルール", rules_tab),
        ("ブキ", weapons_tab),
        ("時間", time_tab),
        ("シーズン", seasons_tab),
        ("プラベ", private_tab),
    ]
    tabs = [build() for key, build in builders if want(key) or (key == SCHED and (want(CALCX) or want("InkWave")))]
    for ev in range(1, INK_TABS + 1):
        name = f"🌊InkWave{'①②③④⑤⑥⑦⑧⑨'[ev - 1]}"
        if want("InkWave") or want(name):
            tabs.append(inkwave_tab(ev))
    for i, (name, _) in enumerate(SCHEDULE):
        if want("InkWave") or want(name):
            tabs.append(inkwave_sched_tab(i))
    return tabs


# ==================================================================
# ⚙設定: 統計のタブの自動更新 (アプリの起動時に、新しい版になったタブを作り直す)
# ==================================================================
SETTINGS = "⚙設定"
M_ON = "変わったタブを作り直す"
M_OFF = "しない"
A_YES, A_NO, A_NOW = "する", "しない", "次の起動で作り直す"
ROW0 = 7          # タブの表の1行目 (見出しは6行目)
MAX_TABS = 40


def tab_hash(t):
    """タブの中身 (式・書式) の版。並べ替え (move) は数えない"""
    import hashlib
    ops = [o for o in t.ops if o.get("op") != "move"]
    return hashlib.sha1(json.dumps(ops, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:10]


def read_settings(names):
    """⚙設定 を読む (無ければ作る)。(自動更新, 全部作り直すか, {タブ: [自動, 状態, 作った日時, 版]})"""
    if SETTINGS not in names:
        t = Tab(SETTINGS, "#757575", None, rows=ROW0 + MAX_TABS + 5, cols=8)
        t.put(1, 1, [["⚙ このスプレッドシートの設定 (SplaLog)"], [""],
                     ["統計のタブの自動更新", M_ON, "SplaLog を起動した時に、新しい版になった統計のタブを作り直します (作り直したタブに自分で書き込んだ所は消えます)。"
                      "自分で書き込んで残したいタブは、下の表の「自動で作り直す」を「しない」にしてください。「しない」にすると、どのタブも自動では作り直しません。"],
                     ["次の起動で全部作り直す", A_NO, "「する」にすると、次の起動で全部のタブを作り直して、「しない」に戻ります。"
                      "試合記録・過去の録画・📝備考 (プラベの備考) は消えません。"]])
        t.put(6, 1, [["タブ", "自動で作り直す", "状態", "最後に作り直した日時", "版"]])
        t.fmt("A1:E1", merge=True, size=16, bold=True, bg="#424242", color="#ffffff")
        t.fmt("A3:A4", bold=True, align="right"); t.fmt("B3:B4", bg="#fff9c4", bold=True)
        t.fmt("C3:E3", merge=True, wrap=True, size=9, color="#616161"); t.fmt("C4:E4", merge=True, wrap=True, size=9, color="#616161")
        t.fmt("A6:E6", bold=True, bg="#616161", color="#ffffff", align="center")
        t.fmt(f"B{ROW0}:B{ROW0 + MAX_TABS}", bg="#fff9c4", align="center")
        t.fmt(f"E{ROW0}:E{ROW0 + MAX_TABS}", color="#9e9e9e", size=8)
        t.op("validate", a1="B3", values=[M_ON, M_OFF])
        t.op("validate", a1="B4", values=[A_NO, "する"])
        t.op("validate", a1=f"B{ROW0}:B{ROW0 + MAX_TABS}", values=[A_YES, A_NO, A_NOW])
        t.ops.append({"op": "height", "sheet": SETTINGS, "row": 3, "h": 48})
        t.ops.append({"op": "height", "sheet": SETTINGS, "row": 4, "h": 34})
        t.op("widths", col=1, widths=[190, 170, 330, 150, 90])
        t.ops.append({"op": "move", "name": SETTINGS, "index": len(names)})
        t.send()
    res = call([{"op": "get", "sheet": SETTINGS, "a1": "B3:B4"},
                {"op": "get", "sheet": SETTINGS, "a1": f"A{ROW0}:E{ROW0 + MAX_TABS}"}], quiet=True)
    (mode,), (full,) = res[0]["result"]
    rows = {r[0]: list(r[1:]) for r in res[1]["result"] if r[0]}
    return mode or M_ON, full == "する", rows


def write_settings(rows, order, full_done=False):
    vals = [[n] + rows[n] for n in order][:MAX_TABS]
    vals += [[""] * 5] * (MAX_TABS + 1 - len(vals))
    ops = [{"op": "values", "sheet": SETTINGS, "row": ROW0, "col": 1, "values": vals}]
    if full_done:
        ops.append({"op": "values", "sheet": SETTINGS, "row": 4, "col": 2, "values": [[A_NO]]})
    call(ops, quiet=True)


def now_text():
    import datetime as dt
    return dt.datetime.now().strftime("%Y/%m/%d %H:%M")


def fix_header(log):
    """試合記録の見出しの行に、新しく増えた列の名前を書き足す (今ある見出しが同じ並びの時だけ)"""
    cfg = config()
    sheet = (cfg.get("google_sheets") or {}).get("worksheet") or "試合記録"
    want = list((cfg.get("columns") or {}).keys())
    r = call([{"op": "get", "sheet": sheet, "a1": "1:1"}], quiet=True)[0]
    if not r.get("ok") or not want:
        return
    have = [c for c in (r["result"] or [[]])[0]]
    while have and not have[-1]:
        have.pop()
    if have and len(have) < len(want) and have == want[:len(have)]:
        call([{"op": "values", "sheet": sheet, "row": 1, "col": 1, "values": [want]}], quiet=True)
        log(f"スプシの「{sheet}」の見出しに {'・'.join(want[len(have):])} を書き足しました")


def auto_update(log=print):
    """アプリの起動時に呼ぶ: ⚙設定 に合わせて、新しい版になったタブを作り直す"""
    names = sheet_names()
    mode, full, rows = read_settings(names)
    if mode == M_OFF and not full:
        log("スプシの統計のタブの自動更新はオフです (⚙設定)")
        return
    fix_header(log)
    tabs = build_tabs()
    done, kept = [], []
    for t in tabs:
        h = tab_hash(t)
        auto, _, built, ver = ((rows.get(t.name) or []) + [""] * 4)[:4]
        auto = auto or A_YES
        changed = h != ver or t.name not in names
        if full or auto == A_NOW or (changed and auto == A_YES):
            t.send()
            rows[t.name] = [A_YES if auto == A_NOW else auto, "最新 (" + ("作り直しました" if ver else "作りました") + ")", now_text(), h]
            done.append(t.name)
        elif changed:
            rows[t.name] = [auto, "新しい版があります (自動で作り直さない設定)", built, ver]
            kept.append(t.name)
        else:
            rows[t.name] = [auto, "最新", built, ver]
    write_settings(rows, [t.name for t in tabs], full_done=full)
    if done:
        log(f"スプシの統計のタブを新しい版にしました: {'・'.join(done)}")
    if kept:
        log(f"スプシの統計のタブに新しい版がありますが、「しない」の設定なので作り直していません (⚙設定): {'・'.join(kept)}")


def record_built(tabs):
    """手で作り直した時も ⚙設定 の版を書いておく (次の起動でもう一度作り直さないように)"""
    names = sheet_names()
    _, _, rows = read_settings(names)
    for t in tabs:
        auto = (rows.get(t.name) or [A_YES])[0] or A_YES
        rows[t.name] = [A_YES if auto == A_NOW else auto, "最新 (作り直しました)", now_text(), tab_hash(t)]
    order = [t.name for t in build_tabs()]
    write_settings(rows, order + [n for n in rows if n not in order])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default="試合記録")
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--cleanup", action="store_true")
    ap.add_argument("--auto", action="store_true", help="アプリの起動時と同じ自動更新を試す (⚙設定 に合わせて、変わったタブだけ)")
    args = ap.parse_args()
    if args.auto:
        return auto_update()
    if args.cleanup:
        cleanup(args.src)
    tabs = build_tabs(args.src, args.only)
    for t in tabs:
        t.send()
    if args.src == "試合記録":
        record_built(tabs)
    print("完了", sheet_names())


if __name__ == "__main__":
    main()
