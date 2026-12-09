# SplaLog — スプラトゥーン戦績 自動記録

OBS の仮想カメラ映像を画像認識して、1試合ごとに
**日時・モード・ルール・ステージ・勝敗・ブキ・キル/アシスト/デス/スペシャル・ウデマエ・XP**
を Google スプレッドシート（と手元の CSV）に追記します。配信中でも録画中でも動きます。

## しくみ

```
OBS ──仮想カメラ──▶ app.py ──▶ 画面判定 ──▶ 項目読み取り ──▶ 試合ごとにまとめる ──▶ Sheets / CSV
                               (目印画像)     (ラベル辞書 / 数字OCR)
```

- **画面判定**: 「試合開始」「WIN/LOSE」「リザルト表」など、画面ごとに決まった位置の目印をお手本画像と照合。
- **ラベル項目**（ルール・ステージ・ブキ・勝敗・ウデマエ）: 見た目の辞書と照合。
  初めて見るものは `unknown/` に保存されるので、`calibrate.py label` で一度名前を付ければ次からは自動。
  → ゲームのアップデートで新ブキ・新ステージが増えても、ラベルを付けるだけで対応できます。
- **数字項目**（キル・デス・スペシャル・XP）: 内蔵OCR（RapidOCR、pip だけで入ります）。
- **自分の行**: リザルト表で自分の行だけ色が違うのを利用。勝ったチームが上4行なので、勝敗の確認にも使います。
- 各画面は数フレーム読んで多数決 → 誤認識に強い。リザルト画面のスクショも `アカウント/<名前>/shots/` に保存。

> ゲームの画像は同梱していません。目印もアイコンも、あなたのキャプチャから登録します。

### いまの設定 (profile.json、録画 2026-03-18 から登録済み)

| 画面 | 読むもの | 備考 |
|---|---|---|
| 試合開始 (中央に「ルール」) | 試合開始・ルール・ステージ・メンバー8人 (左=味方/右=敵) | 名札全体の見た目で人を覚える |
| 試合終了 (左上の WIN!/LOSE...) | 勝敗 | リザルトをスキップしても必ず出る |
| リザルト表 | キル/デス/スペシャル/塗り・名前・モード等 | 試合終了の直後に出る (ゲームではあとから同じリザルト表を開き直せないので、リザルト表だけ映っても本物の試合として記録する)。0.25秒で飛ばしても1枚読めれば反映 |

`config.yaml` の `my_name` に自分の名前 (ラベル付けで付けた名前) を入れると、試合開始画面の味方一覧から自分が除かれます。

---

## 1. インストール

**はじめての方は [使い始める手順.md](使い始める手順.md) を上から順にやってください。** ソフトの入れ方からスプレッドシートの作り方まで、PC に詳しくなくても分かるように書いてあります。

置き場所は、自分のユーザーのフォルダの中 (`C:\Users\あなたのユーザー名\splalog`) がおすすめです。

```powershell
git clone https://github.com/kitsunenene/SplaLog.git "$HOME\splalog"
cd "$HOME\splalog"
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

- ユーザー名に日本語やスペースが入っている時は、`C:\splalog` に置いてください (画像を読む部品が、日本語やスペースの入った場所だとうまく動かないことがあります)。
- 深すぎるフォルダも避けてください。文字読みの部品が「ファイル名が長すぎます」で読み込めません。

## 2. OBS

1. いつも通りキャプチャボードの映像をシーンに入れる（1920×1080 推奨）
2. 「仮想カメラ開始」を押す
3. カメラ番号を確認: `python app.py --list-devices`（OBS Virtual Camera の番号を `config.yaml` の `capture.device` に。`auto` でも可）

> 仮想カメラにはOBSのシーン全体が出ます。ゲーム画面の上にコメント欄などを重ねる場合は、
> 仮想カメラの出力を「ソース」にしてゲーム映像だけを出すか、重ねる位置を認識に使う場所から外してください。

## 3. Google スプレッドシート（初回だけ・5分）

スプレッドシートに付いている Apps Script を使います。Google Cloud の設定は要りません。

1. 記録したいスプレッドシートを開く → メニュー **拡張機能 → Apps Script**
2. 最初からある `function myFunction() {}` を全部消して、このフォルダの **`apps_script.gs` の中身を丸ごと貼り付け** → 保存 (Ctrl+S)。`apps_script.gs` が無ければ `apps_script.example.gs` をコピーして作り、`TOKEN` を `config.yaml` の `token` と同じ文字列にする
3. 右上 **デプロイ → 新しいデプロイ** → 歯車マーク →「**ウェブアプリ**」を選ぶ
   - 次のユーザーとして実行: **自分**
   - アクセスできるユーザー: **全員**
4. **デプロイ** → 「アクセスを承認」→ 自分のGoogleアカウントを選ぶ
   - 「このアプリは Google で確認されていません」と出たら「詳細」→「(安全ではないページ) に移動」→「許可」
     （自分で貼ったスクリプトなので大丈夫です）
5. 表示された **ウェブアプリのURL**（`https://script.google.com/macros/s/…/exec`）をコピーして、
   `config.yaml` の `apps_script_url` に貼る
6. 確認: `python app.py --test-sheets` → 「接続OK」と出て、シート「戦績」に見出し行ができれば完了
   - これまでCSVにたまった記録を送るなら `python app.py --upload-csv`

> URLを知っている人は書き込みを試せますが、`token`（合言葉）が合わない送信はスクリプトが拒否します。
> URL と token は人に見せないでください。

Sheets に繋がらなくても `アカウント/<名前>/records.csv` には必ず残ります。
列の並びや見出し名は `config.yaml` の `columns` で変更できます。

## 4. 初回セットアップ（画面の登録）

最初に1回だけ「画面のどこに何があるか」を教えます。15分ほどです。

### 4-1. スクショを集める

```powershell
python calibrate.py snap
```

映像が出るので、**S キー**で次の画面を保存（`snaps/` に入ります）:

| 画面 | タイミング |
|---|---|
| 試合開始 | 開始直後、ルール名とステージ名が表示されているとき |
| WIN / LOSE | 試合終了後の勝敗が大きく出るとき（勝ち・負け両方あると安心）|
| リザルト表 | 8人分の成績一覧 |
| (任意) XP / ウデマエ | Xマッチ・バンカラマッチの結果でXPやウデマエが出る画面 |

### 4-2. 画面と項目を登録

各コマンドで画像が開くので、マウスで範囲をドラッグ → Enter。

```powershell
# 試合開始画面: 目印 + ルール名 + ステージ名  (ゲーム映像の上の白文字なので --pre white)
python calibrate.py scene start snaps\開始.png --starts-match --pre white
python calibrate.py field start rule  snaps\開始.png --kind label --choices rule  --pre white
python calibrate.py field start stage snaps\開始.png --kind label --choices stage --pre white

# 勝敗画面: 目印 (WIN/LOSE どちらにも出る部分) + 勝敗の文字
python calibrate.py scene judge snaps\勝ち.png
python calibrate.py field judge result snaps\勝ち.png --kind label --choices result

# リザルト表: 目印 → 8行の位置 → 自分の行の色 → 各列 (どれか1行の上で囲む)
python calibrate.py scene scoreboard snaps\リザルト.png --save-shot
python calibrate.py rows scoreboard snaps\リザルト.png
python calibrate.py selfcolor scoreboard snaps\リザルト.png
python calibrate.py column scoreboard weapon  snaps\リザルト.png --kind label
python calibrate.py column scoreboard kill    snaps\リザルト.png --kind number --parse pair --names kill assist
python calibrate.py column scoreboard death   snaps\リザルト.png --kind number
python calibrate.py column scoreboard special snaps\リザルト.png --kind number

# (任意) XP・ウデマエ・モード
python calibrate.py scene xp snaps\XP.png
python calibrate.py field xp xp snaps\XP.png --kind number
python calibrate.py field xp udemae snaps\XP.png --kind label --choices udemae
```

- 目印は「その画面にしか出ない、毎回同じ見た目の部分」を選ぶのがコツ（ロゴ・見出し文字など）。
- キルの欄が「キル+アシスト(アシスト)」のように数字2つなら `--parse pair`、1つだけなら外します。
- 項目名を変えたら `config.yaml` の `columns` も合わせてください。

### 4-3. 確認

```powershell
python calibrate.py test snaps\リザルト.png
```

一致度と読み取り結果が表示され、枠を描いた画像が `snaps/test_result.png` にできます。
検出されないときは目印を選び直すか、`profile.json` の `threshold` を下げます（0.6〜0.85）。

## 5. 使う

```powershell
python app.py --preview     # 最初は認識の様子を見ながら (S=スクショ, Q=終了)
python app.py               # ふだん (run.bat をダブルクリックでも可)
python app.py --video 録画.mp4 --no-sheets   # 録画ファイルでテスト
```

### 最初の数試合は「覚えさせ期間」

ルール・ステージ・ブキ・勝敗は、最初は名前を知らないので空欄になります（勝敗は自分の行の位置から補完されます）。
数試合やったら:

```powershell
python calibrate.py label
```

画像が出るので番号（候補一覧）か名前を入力。一度付ければ以後は自動で埋まります。
ステージ・ブキは出会うたびに少しずつ増やしていけばOKです。

## 設定 (`config.yaml`)

| 項目 | 意味 |
|---|---|
| `match.flush_after_sec` | 勝敗が出てから何秒で試合を確定して書き込むか |
| `match.votes_per_scene` | 1画面あたり何フレーム読んで多数決するか |
| `match.winner_on_top` | リザルト表の上4行=勝ちチームとして勝敗を補完 |
| `team` | プラベのチーム (タグとメンバー)。名前の読み間違いを書き込む前に直す |
| `choices` | ラベル付けで選べる候補（新ステージ追加時はここに足す） |

## ファイル

| パス | 中身 |
|---|---|
| `app.py` | 本体 |
| `calibrate.py` | 登録・ラベル付け・テスト |
| `profile.json` | 登録した位置情報（calibrate が書く） |
| `templates/` | 画面判定のお手本 |
| `library/` | ラベル辞書（ブキ・ステージなど、ゲーム共通のお手本。全アカウントで使う） |
| `unknown/` | ラベル待ち（種類ごとに300枚まで。ラベルを付けて減らせばまた保存する） |
| `アカウント/<名前>/` | アカウントごとのもの: 全記録 `records.csv` (最後の列「記録元」: アプリ = その場で記録 → シート「試合記録」/ 録画 = あとで録画から足した → シート「過去の録画」)、名簿 `roster.json`、名前のお手本と字の辞書 `library/`、スクショ `shots/`、録画の読み取り結果 `reads/`。どのアカウントかは `config.yaml` の `account:` |
| `apps_script.gs` | スプレッドシートに貼る Apps Script (秘密の TOKEN 入り。git には入れず、空にした `apps_script.example.gs` を入れてある) |
| `config.yaml` | 設定 (URL・合言葉入り。git には入れず、空にした `config.example.yaml` を入れてある) |
| `tools/dashboard.py` | 統計のタブを作り直す (`--only プラベ` などで一部だけ) |
| `tools/archive.py` | 全記録の手入れ: 録画の読み取り・YouTube のダウンロード・他の人の視点の試合を足す・名前の直し・「過去の録画」へ書き込み |
| `tools/sheets.py` | tools から Apps Script に送る共通部品 |
| `tools/profile_otherpov.json` | 他の人の視点 (配信のオーバーレイ付き) の動画を読むときの設定 |
| `tools/regress.py` | 録画を使った答え合わせ。コードを直したら流して、前と同じ記録になるか見る (録画と正しい記録は `test_video/regress.json`。git には入れない) |
| `資料/` | 仕組みの説明（`仕組みの説明.html`）と、調べた時のレポート |
| `_片付け/` | もう使っていないファイル。消してはいないので、`片付けた一覧.md` を見て元の場所に戻せば元通り |

## 変更の記録 (git)

アプリのリポジトリには、コード・画面判定・ゲーム共通のお手本 (`library/`) だけを入れています (みんな共通)。一人ひとりの記録・名簿・名前のお手本・スクショ (`アカウント/`) と、秘密の入る `config.yaml`・`apps_script.gs` は入れていません。記録は各自が `アカウント/` を自分の非公開リポジトリに送ってバックアップします (手順は [使い始める手順.md](使い始める手順.md) の 11)。

新しい PC で使い始める時や、PC もスプレッドシートも全部なくした時は [使い始める手順.md](使い始める手順.md) を見てください。
