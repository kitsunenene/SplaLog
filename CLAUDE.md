# SplaLog の作業メモ (AI 向け)

- 読み取り・記録の流れ (`splalog/` の中) を直したら、`python tools/regress.py` を流して、正しい記録と同じになるかを確かめる。
  - 録画と正しい記録は `test_video/regress.json` (git に入れない)。ランプの一致数も出る。
  - わざと結果が変わる直しのときは、違いを1つずつ確かめてから `--update` で保存し直す。
- 試しに流すときは、辞書・名簿を書き換えない (`SPLALOG_NO_LEARN=1`)・スクショを残さない (`cfg["screenshot_dir"] = ""`)。
- `config.yaml`・`apps_script.gs`・フォント (`BlitzMain.otf` など) は git に入れない。人の名前を公開の所に書かない。
