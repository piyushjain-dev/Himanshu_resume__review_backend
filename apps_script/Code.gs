/**
 * Google Apps Script for the Resume Review Portal backend.
 * Paste into the Google Sheet: Extensions -> Apps Script, then Deploy -> New deployment -> Web app
 * (Execute as: Me, Who has access: Anyone). Put the web app URL and SECRET in the backend's .env.
 *
 * The backend POSTs JSON, either
 *   { secret, action: 'upload', file: { name, mime, data(base64) } }  -> saves the resume in the Drive folder, returns its link
 *   { secret, tab, headers[], values[], unique?, file? }              -> adds (or updates) a row; file optional
 * Each tab (candidates / reviewers / meetings) and its header row are created on first use.
 */

const SECRET = 'CHANGE_ME';  // same long random value as SHEETS_WEBHOOK_SECRET in the backend .env
const FOLDER_ID = '1P10L1wjF6aiEhwLC4LAqjLj3LeZrnbdu';  // Drive folder for resumes (PDF / DOCX)
const TABS = ['candidates', 'reviewers', 'meetings'];

function doPost(e) {
  let body;
  try {
    body = JSON.parse(e.postData.contents);
  } catch (err) {
    return reply({ ok: false, error: 'bad json' });
  }
  if (SECRET === 'CHANGE_ME' || body.secret !== SECRET) return reply({ ok: false, error: 'unauthorized' });
  if (body.action === 'upload') {
    try {
      return reply({ ok: true, resume_url: saveFile(body.file) });
    } catch (err) {
      return reply({ ok: false, error: String(err) });
    }
  }
  if (TABS.indexOf(body.tab) < 0) return reply({ ok: false, error: 'unknown tab' });

  const lock = LockService.getScriptLock();
  lock.waitLock(30000);
  try {
    const sheet = getTab(body.tab, body.headers);
    const values = body.values.slice();
    let resumeUrl = '';
    if (body.file) {
      resumeUrl = saveFile(body.file);
      for (let i = 0; i < values.length; i++) if (values[i] === '{{resume}}') values[i] = resumeUrl;
    }
    const row = existingRow(sheet, body.headers, body.unique, values);
    if (row) sheet.getRange(row, 1, 1, values.length).setValues([values]);
    else sheet.appendRow(values);
    return reply({ ok: true, resume_url: resumeUrl });
  } catch (err) {
    return reply({ ok: false, error: String(err) });
  } finally {
    lock.releaseLock();
  }
}

function saveFile(file) {
  const blob = Utilities.newBlob(Utilities.base64Decode(file.data), file.mime || 'application/pdf', file.name);
  return DriveApp.getFolderById(FOLDER_ID).createFile(blob).getUrl();
}

function getTab(name, headers) {
  const book = SpreadsheetApp.getActiveSpreadsheet();
  let sheet = book.getSheetByName(name);
  if (!sheet) sheet = book.insertSheet(name);
  const current = sheet.getLastRow() === 0 ? [] : sheet.getRange(1, 1, 1, sheet.getLastColumn()).getValues()[0];
  if (current.join('|') !== headers.join('|')) {  // empty tab, or the form's fields changed
    sheet.getRange(1, 1, 1, headers.length).setValues([headers]).setFontWeight('bold');
    sheet.setFrozenRows(1);
  }
  return sheet;
}

function existingRow(sheet, headers, unique, values) {
  if (!unique || sheet.getLastRow() < 2) return 0;
  const col = headers.indexOf(unique);
  if (col < 0 || !values[col]) return 0;
  const found = sheet.getRange(2, col + 1, sheet.getLastRow() - 1, 1)
    .createTextFinder(values[col]).matchEntireCell(true).findNext();
  return found ? found.getRow() : 0;
}

function reply(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}

/** Run once from the editor (select setup -> Run) to create the three tabs and grant Drive access. */
function setup() {
  const book = SpreadsheetApp.getActiveSpreadsheet();
  TABS.forEach(function (t) { if (!book.getSheetByName(t)) book.insertSheet(t); });
  const first = book.getSheets()[0];
  if (TABS.indexOf(first.getName()) < 0 && first.getLastRow() === 0) book.deleteSheet(first);
  DriveApp.getFolderById(FOLDER_ID).getName();
}
