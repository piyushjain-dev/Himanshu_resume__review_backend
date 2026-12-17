/**
 * Google Apps Script for the Resume Review Portal backend.
 * Paste into the Google Sheet: Extensions -> Apps Script, then Deploy -> New deployment -> Web app
 * (Execute as: Me, Who has access: Anyone). Put the web app URL and SECRET in the backend's .env.
 *
 * The backend POSTs JSON, either
 *   { secret, action: 'upload', file: { name, mime, data(base64) } }  -> saves the resume in the Drive folder, returns its link
 *   { secret, tab, headers[], values[], unique?, file? }              -> adds (or updates) a row; file optional
 *   { secret, action: 'list', tab }                                   -> all rows of a public tab (only 'reviews')
 * Each tab (candidates / reviewers / meetings / reviews) and its header row are created on first use.
 * In the reviews tab the Status column is a checkbox: untick it to hide that review from the website.
 */

const SECRET = 'CHANGE_ME';  // same long random value as SHEETS_WEBHOOK_SECRET in the backend .env
const FOLDER_ID = '1P10L1wjF6aiEhwLC4LAqjLj3LeZrnbdu';  // Drive folder for resumes (PDF / DOCX)
const TABS = ['candidates', 'reviewers', 'meetings', 'reviews'];
const READABLE_TABS = ['reviews'];  // the only tab the website may read back (it is shown publicly)

function doPost(e) {
  let body;
  try {
    body = JSON.parse(e.postData.contents);
  } catch (err) {
    return reply({ ok: false, error: 'bad json' });
  }
  if (SECRET === 'CHANGE_ME' || body.secret !== SECRET) return reply({ ok: false, error: 'unauthorized' });
  if (body.action === 'upload') {
    const uploadLock = LockService.getScriptLock();
    uploadLock.waitLock(30000);  // two uploads of the same file at once must not both save it
    try {
      return reply({ ok: true, resume_url: saveFile(body.file) });
    } catch (err) {
      return reply({ ok: false, error: String(err) });
    } finally {
      uploadLock.releaseLock();
    }
  }
  if (body.action === 'list') {
    if (READABLE_TABS.indexOf(body.tab) < 0) return reply({ ok: false, error: 'tab not readable' });
    const sheet = SpreadsheetApp.getActiveSpreadsheet().getSheetByName(body.tab);
    if (!sheet || sheet.getLastRow() < 1) return reply({ ok: true, headers: [], rows: [] });
    const values = sheet.getRange(1, 1, sheet.getLastRow(), sheet.getLastColumn()).getDisplayValues();
    return reply({ ok: true, headers: values[0], rows: values.slice(1) });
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
    let row = existingRow(sheet, body.headers, body.unique, values);
    if (row) sheet.getRange(row, 1, 1, values.length).setValues([values]);
    else { sheet.appendRow(values); row = sheet.getLastRow(); }
    const status = body.tab === 'reviews' ? body.headers.indexOf('Status') : -1;
    if (status >= 0) {  // a tick box to show / hide the review on the website (meetings keep their text Status)
      const box = sheet.getRange(row, status + 1);
      const on = String(values[status]).toUpperCase() === 'TRUE';
      box.insertCheckboxes();
      box.setValue(on);
    }
    return reply({ ok: true, resume_url: resumeUrl });
  } catch (err) {
    return reply({ ok: false, error: String(err) });
  } finally {
    lock.releaseLock();
  }
}

/**
 * Saves a resume in the Drive folder and returns its link. The same file (same bytes, whatever its name) is
 * saved only once: the backend sends its SHA-256, and the script remembers which Drive file each one went to
 * (Script Properties), so uploading it again returns the existing file's link.
 */
function saveFile(file) {
  const hash = /^[0-9a-f]{64}$/.test(file.sha256 || '') ? file.sha256 : '';
  const props = PropertiesService.getScriptProperties();
  if (hash) {
    const id = props.getProperty('resume_' + hash);
    if (id) {
      try {
        const existing = DriveApp.getFileById(id);
        if (!existing.isTrashed()) return existing.getUrl();
      } catch (err) { /* deleted for good: save it again below */ }
    }
  }
  const blob = Utilities.newBlob(Utilities.base64Decode(file.data), file.mime || 'application/pdf', file.name);
  const saved = DriveApp.getFolderById(FOLDER_ID).createFile(blob);
  if (hash) props.setProperty('resume_' + hash, saved.getId());
  return saved.getUrl();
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

/** Run once from the editor (select setup -> Run) to create the tabs and grant Drive access. */
function setup() {
  const book = SpreadsheetApp.getActiveSpreadsheet();
  TABS.forEach(function (t) { if (!book.getSheetByName(t)) book.insertSheet(t); });
  const first = book.getSheets()[0];
  if (TABS.indexOf(first.getName()) < 0 && first.getLastRow() === 0) book.deleteSheet(first);
  DriveApp.getFolderById(FOLDER_ID).getName();
}
