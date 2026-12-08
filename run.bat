@echo off
cd /d %~dp0
setlocal EnableDelayedExpansion
rem 下の ( ) の中は全部読んでから動くので、git pull でこのファイルが新しくなっても大丈夫
(
  set OLD=
  for /f %%h in ('git rev-parse HEAD 2^>nul') do set OLD=%%h
  echo 【更新】SplaLog を最新にしています…
  git -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=10 pull --ff-only -q
  if errorlevel 1 (
    echo 【更新】最新にできませんでした ^(ネットにつながっていない・SplaLog のファイルを書き換えている など^)。今のまま起動します
  ) else (
    set NEW=
    for /f %%h in ('git rev-parse HEAD 2^>nul') do set NEW=%%h
    if "!OLD!"=="!NEW!" (
      echo 【更新】もう最新です
    ) else (
      echo 【更新】新しくしました
      git log --oneline --no-decorate !OLD!..!NEW!
      git diff --quiet !OLD! !NEW! -- requirements.txt
      if errorlevel 1 (
        echo 【更新】必要な部品が変わったので入れ直します…
        .venv\Scripts\python -m pip install -q -r requirements.txt
      )
    )
  )
  call .venv\Scripts\activate.bat
  python app.py %*
  pause
  exit /b
)
