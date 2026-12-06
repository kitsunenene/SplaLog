// SplaLog 書き込み用スクリプト (v3: 統計タブ・グラフ・プルダウン・プラベの備考)
// スプレッドシートの「拡張機能 → Apps Script」に、これを丸ごと貼り付けて使います。
// 貼り替えたら「デプロイ → デプロイを管理 → ✏(編集) → バージョン: 新バージョン → デプロイ」(URLは変わりません)。
// TOKEN は config.yaml の google_sheets.token と同じ合言葉です (他人に教えないこと)。

const TOKEN = "ここに config.yaml の token と同じ文字列";

function doPost(e) {
  const body = JSON.parse(e.postData.contents);
  if (body.token !== TOKEN) {
    return ContentService.createTextOutput('error: bad token');
  }
  const lock = LockService.getScriptLock();
  lock.waitLock(30000);
  try {
    const ss = SpreadsheetApp.getActiveSpreadsheet();
    if (body.ops) {
      // 統計タブを作るための操作 (まとめて実行し、1つずつの結果を返す)
      const results = [];
      for (const op of body.ops) {
        try {
          results.push({ ok: true, result: runOp(ss, op) });
        } catch (err) {
          results.push({ ok: false, op: op.op, error: String(err) });
        }
      }
      SpreadsheetApp.flush();
      return ContentService.createTextOutput(JSON.stringify(results)).setMimeType(ContentService.MimeType.JSON);
    }
    // 1試合ぶんの行を書き足す (アプリからの通常の書き込み)
    let sheet = ss.getSheetByName(body.sheet);
    if (!sheet) sheet = ss.insertSheet(body.sheet);
    if (sheet.getLastRow() === 0) {
      sheet.appendRow(body.header);
      sheet.setFrozenRows(1);
      sheet.getRange(1, 1, 1, body.header.length).setFontWeight('bold');
    }
    if (body.row && body.row.length) sheet.appendRow(body.row);
    return ContentService.createTextOutput('ok');
  } finally {
    lock.releaseLock();
  }
}

function getSheet_(ss, name) {
  const s = ss.getSheetByName(name);
  if (!s) throw new Error('シートがありません: ' + name);
  return s;
}

function range_(ss, s, a1) {
  return a1.indexOf('!') >= 0 ? ss.getRange(a1) : s.getRange(a1);
}

function runOp(ss, op) {
  let s;
  switch (op.op) {
    case 'list':
      return ss.getSheets().map(x => x.getName());
    case 'delete':
      s = ss.getSheetByName(op.name);
      if (s) ss.deleteSheet(s);
      return true;
    case 'rename':
      getSheet_(ss, op.name).setName(op.to);
      return true;
    case 'reset':  // 作り直す (無ければ作る)。グラフ・書式・中身を全部消す
      s = ss.getSheetByName(op.name);
      if (!s) {
        s = ss.insertSheet(op.name);
      } else {
        s.getCharts().forEach(c => s.removeChart(c));
        s.clear();
        s.clearConditionalFormatRules();
        s.setFrozenRows(0);
        s.setFrozenColumns(0);
        s.getRange(1, 1, s.getMaxRows(), s.getMaxColumns()).breakApart();
      }
      if (op.rows && s.getMaxRows() < op.rows) s.insertRowsAfter(s.getMaxRows(), op.rows - s.getMaxRows());
      if (op.cols && s.getMaxColumns() < op.cols) s.insertColumnsAfter(s.getMaxColumns(), op.cols - s.getMaxColumns());
      if (op.tabColor) s.setTabColor(op.tabColor);
      if (op.index != null) {
        ss.setActiveSheet(s);
        ss.moveActiveSheet(op.index + 1);
      }
      s.setHiddenGridlines(!!op.noGrid);
      return true;
    case 'move':
      s = getSheet_(ss, op.name);
      ss.setActiveSheet(s);
      ss.moveActiveSheet(op.index + 1);
      return true;
    case 'hide':
      getSheet_(ss, op.name).hideSheet();
      return true;
    case 'values': {
      s = getSheet_(ss, op.sheet);
      const v = op.values;
      s.getRange(op.row, op.col, v.length, v[0].length).setValues(v);
      return true;
    }
    case 'format': {
      s = getSheet_(ss, op.sheet);
      const r = s.getRange(op.a1);
      if (op.merge) r.merge();
      if (op.bold != null) r.setFontWeight(op.bold ? 'bold' : 'normal');
      if (op.bg) r.setBackground(op.bg);
      if (op.color) r.setFontColor(op.color);
      if (op.size) r.setFontSize(op.size);
      if (op.numfmt) r.setNumberFormat(op.numfmt);
      if (op.align) r.setHorizontalAlignment(op.align);
      if (op.valign) r.setVerticalAlignment(op.valign);
      if (op.wrap != null) r.setWrap(op.wrap);
      if (op.border) r.setBorder(true, true, true, true, true, true, op.border, SpreadsheetApp.BorderStyle.SOLID);
      return true;
    }
    case 'widths':
      s = getSheet_(ss, op.sheet);
      op.widths.forEach((w, i) => { if (w) s.setColumnWidth(op.col + i, w); });
      return true;
    case 'height':
      getSheet_(ss, op.sheet).setRowHeights(op.row, op.n || 1, op.h);
      return true;
    case 'freeze':
      s = getSheet_(ss, op.sheet);
      s.setFrozenRows(op.rows || 0);
      s.setFrozenColumns(op.cols || 0);
      return true;
    case 'gradient': {  // 数値の大きさで色をつける (勝率など)
      s = getSheet_(ss, op.sheet);
      const T = SpreadsheetApp.InterpolationType.NUMBER;
      const rule = SpreadsheetApp.newConditionalFormatRule()
        .setGradientMinpointWithValue(op.minColor || '#f4a7a3', T, String(op.min))
        .setGradientMidpointWithValue(op.midColor || '#ffffff', T, String(op.mid))
        .setGradientMaxpointWithValue(op.maxColor || '#9bd39f', T, String(op.max))
        .setRanges([s.getRange(op.a1)]).build();
      const rules = s.getConditionalFormatRules();
      rules.push(rule);
      s.setConditionalFormatRules(rules);
      return true;
    }
    case 'textColor': {  // 文字が一致したら色をつける (WIN / LOSE など)
      s = getSheet_(ss, op.sheet);
      const rule = SpreadsheetApp.newConditionalFormatRule().whenTextEqualTo(op.text)
        .setFontColor(op.color).setBold(true).setRanges([s.getRange(op.a1)]).build();
      const rules = s.getConditionalFormatRules();
      rules.push(rule);
      s.setConditionalFormatRules(rules);
      return true;
    }
    case 'chart': {
      s = getSheet_(ss, op.sheet);
      let b = s.newChart().setChartType(Charts.ChartType[op.type]);
      op.ranges.forEach(a => { b = b.addRange(range_(ss, s, a)); });
      b = b.setPosition(op.row, op.col, op.dx || 0, op.dy || 0);
      if (op.headers != null) b = b.setNumHeaders(op.headers);
      if (op.transpose) b = b.setTransposeRowsAndColumns(true);
      const o = op.options || {};
      for (const k in o) b = b.setOption(k, o[k]);
      s.insertChart(b.build());
      return true;
    }
    case 'validate': {  // プルダウン (list: 候補の範囲 'シート'!A2:A40 / values: 候補の配列)
      s = getSheet_(ss, op.sheet);
      let b = SpreadsheetApp.newDataValidation().setAllowInvalid(false);
      b = op.list ? b.requireValueInRange(ss.getRange(op.list), true) : b.requireValueInList(op.values, true);
      s.getRange(op.a1).setDataValidation(b.build());
      return true;
    }
    case 'ensure':  // シートが無ければ作る (あれば何もしない = 中身を消さない)
      s = ss.getSheetByName(op.name);
      if (!s) {
        s = ss.insertSheet(op.name);
        if (op.header) {
          s.getRange(1, 1, 1, op.header.length).setValues([op.header]).setFontWeight('bold');
          s.setFrozenRows(1);
        }
        if (op.tabColor) s.setTabColor(op.tabColor);
      }
      if (op.index != null) {
        ss.setActiveSheet(s);
        ss.moveActiveSheet(op.index + 1);
      }
      return true;
    case 'get':
      return getSheet_(ss, op.sheet).getRange(op.a1).getDisplayValues();
    case 'formulas':
      return getSheet_(ss, op.sheet).getRange(op.a1).getFormulas();
    default:
      throw new Error('知らない操作: ' + op.op);
  }
}

// 動作確認用: ブラウザでウェブアプリのURLを開くと表示される
function doGet() {
  return ContentService.createTextOutput('SplaLog OK v3');
}

// ---- プラベの備考 ----
// 「🤝プラベ」の会の一覧の C列 (備考) に書くと、その会の備考として「📝備考」シートにしまう。
// (備考の列は式で並べているので、書いた字はすぐ消えて、しまった備考が式から表示される。会の並びが変わっても備考はその会についていく)
const MEMO_TAB = '🤝プラベ', MEMO_COL = 3, MEMO_ROW0 = 20, MEMO_ROW1 = 79, MEMO_SHEET = '📝備考';

function onEdit(e) {
  const rg = e.range, s = rg.getSheet();
  if (s.getName() !== MEMO_TAB) return;
  const c0 = rg.getColumn(), r0 = rg.getRow();
  if (c0 > MEMO_COL || c0 + rg.getNumColumns() - 1 < MEMO_COL) return;
  if (r0 + rg.getNumRows() - 1 < MEMO_ROW0 - 1 || r0 > MEMO_ROW1) return;  // 見出し (19行目) を書き換えたときも式に戻す
  const ss = e.source;
  let memo = ss.getSheetByName(MEMO_SHEET);
  if (!memo) {
    memo = ss.insertSheet(MEMO_SHEET);
    memo.getRange(1, 1, 1, 3).setValues([['会 (日付 開始時刻)', '備考', '種類']]).setFontWeight('bold');
    memo.setFrozenRows(1);
  }
  const vals = s.getRange(r0, MEMO_COL, rg.getNumRows(), 1).getValues();
  for (let i = 0; i < vals.length; i++) {
    const r = r0 + i;
    if (r < MEMO_ROW0 || r > MEMO_ROW1) continue;
    const d = String(s.getRange(r, 1).getDisplayValue()), tm = String(s.getRange(r, 4).getDisplayValue());
    const kind = String(s.getRange(r, 2).getDisplayValue());
    const v = vals[i][0];
    if (d && tm) setMemo_(memo, d.slice(0, 10) + ' ' + tm.slice(0, 5), v === '' || v == null ? '' : String(v), kind);
  }
  s.getRange(r0, MEMO_COL, rg.getNumRows(), 1).clearContent();  // 式の表示に戻す
  if (r0 <= MEMO_ROW0 - 1) s.getRange(MEMO_ROW0 - 1, MEMO_COL).setFormula(memoFormula_());
}

function setMemo_(memo, key, text, kind) {
  const n = memo.getLastRow();
  const keys = n > 1 ? memo.getRange(2, 1, n - 1, 1).getDisplayValues().map(x => x[0]) : [];
  const i = keys.indexOf(key);
  if (i >= 0) {
    if (text) memo.getRange(i + 2, 2, 1, 2).setValues([[text, kind]]);
    else memo.deleteRow(i + 2);
  } else if (text) {
    memo.appendRow(["'" + key, text, kind]);
  }
}

function memoFormula_() {
  return `=VSTACK("備考",MAP(A20:A79,D20:D79,LAMBDA(d,tm,IF(d="","",IFERROR(VLOOKUP(LEFT(d,10)&" "&LEFT(tm,5),'📝備考'!A:B,2,FALSE),"")))))`;
}
