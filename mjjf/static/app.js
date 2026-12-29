'use strict';

const element = (id) => document.getElementById(id);
const seats = [...'东南西北'];
const scoreInputs = [];
const cumulativeInputs = [];
const form = element('result-form');
const handOptions = [];
const sheetPreview = element('sheet-preview');
const headerPreview = element('header-preview');
const video = element('camera');
const cameraStatus = element('scan-status');
const sampler = document.createElement('canvas');
sampler.width = 120;
sampler.height = 90;
const sampleContext = sampler.getContext('2d', {willReadFrequently: true});
const frame = element('captured-frame');
const photoPreview = element('photo-preview');
let pendingPhoto = null;
const penaltyPreview = new Image();
const keepPhoto = element('keep-photo');
let page = 'scan';
let source = null;
let editingRecord = null;
let roster = new Map();
let stream = null;
let cameraTimer = null;
let scanAbort = null;
let retryPhoto = null;
let retryTimer = null;
let cornerPhoto = null;
let cornerImage = null;
let cornerPoints = [];
let acquisition = 0;
const maximumPhotoBytes = 5 * 1024 * 1024;
const maximumLocalPhotoBytes = 30 * 1024 * 1024;
const scanDeadline = 30000;
const uploadPhotoTypes = new Map([['jpg', 'image/jpeg'], ['jpeg', 'image/jpeg'], ['png', 'image/png'],
  ['webp', 'image/webp'], ['heic', 'image/heic'], ['heif', 'image/heif']]);
let pendingRanks = 0;
let rankVersion = null;
let rankTimer = null;
let selectedRankTable = '';
let saving = false;
let revealIncomplete = false;
let showAllIssues = false;
let reviewIssues = [];
let captureFile = null;
let captureUrl = null;
const competitionMode = location.pathname === '/submit/';
const methodNames = {'score-digits': 'FY3', 'gpt-6.3-astra': 'GPT‑6.3 Astra', 'gpt-6.2-sol': 'GPT‑6.2 Sol'};
let fy3Only = false;
let comparison = null;
const competitionToken = competitionMode ? location.hash.slice(1) : '';
let competitionSession = null;
let competitionTable = null;
let tableConflict = null;
let pendingSubmission = null;
const draftPrefix = 'mjjf-score-draft-v1:';
const draftDuration = 12 * 60 * 60 * 1000;
const receiptDeadline = 10000;
let draftKey = null;
let unreadDraftPenalties = new Set();

function message(target, text, tone = '') {
  if (target.textContent !== text) target.textContent = text;
  target.classList.toggle('error', tone === 'error');
  target.classList.toggle('success', tone === 'success');
}

function show(next) {
  if (competitionMode && (!competitionTable || next === 'ranking')) return;
  if (page === 'scan' && next !== 'scan') stopCamera();
  page = next;
  for (const name of ['scan', 'review', 'ranking']) {
    element(`page-${name}`).hidden = next !== name;
    const control = document.querySelector(`[data-page="${name}"]`);
    if (next === name) control.setAttribute('aria-current', 'page');
    else control.removeAttribute('aria-current');
  }
  window.scrollTo(0, 0);
  clearTimeout(rankTimer);
  if (next === 'ranking') refreshRanks();
}

function node(tag, text, className) {
  const item = document.createElement(tag);
  if (text !== undefined) item.textContent = text;
  if (className) item.className = className;
  return item;
}

function field(id, label, options = {}) {
  const input = document.createElement('input');
  input.id = id;
  input.setAttribute('aria-label', label);
  input.autocomplete = 'off';
  for (const [name, value] of Object.entries(options)) input.setAttribute(name, value);
  return input;
}

function labeled(label, input) {
  const wrapper = node('label', label);
  wrapper.append(input);
  return wrapper;
}

function valueOf(input) {
  const raw = input.value.normalize('NFKC').replace(/^[−–—]/, '-').trim();
  if (!/^[+-]?\d+$/.test(raw)) return null;
  const value = Number(raw);
  return Number.isSafeInteger(value) ? value : null;
}

function penaltyOf(input) {
  const raw = input.value.normalize('NFKC').replace(/^[−–—]/, '-').trim();
  if (!raw) return null;
  if (!/^[+-]?\d{1,4}(?:\.\d{1,2})?$/.test(raw) || Math.abs(Number(raw)) > 9999) return NaN;
  return Math.abs(Math.round(Number(raw) * 100));
}

function signed(value) {
  return value > 0 ? `+${value}` : String(value);
}

for (const key of ['round', 'table']) {
  element(key).addEventListener('focus', () => focusSource('header', key));
}

for (const [index, seat] of seats.entries()) {
  const box = node('div', undefined, 'seat-box');
  const code = field(`code-${index}`, `${seat}家选手编号`, {maxlength: '24', list: 'roster', placeholder: '选填'});
  const name = field(`name-${index}`, `${seat}家姓名`, {maxlength: '40', placeholder: '选填'});
  code.addEventListener('focus', () => focusSource('header', 'playerCodes', index));
  code.addEventListener('change', () => {
    const known = roster.get(code.value.trim().toUpperCase());
    if (known && !name.value.trim()) name.value = known;
  });
  box.append(node('b', `${seat}家`), labeled('编号', code), labeled('姓名', name));
  element('seat-fields').append(box);
}

function addScoreRow(label, callback, bodyId = 'score-rows', rowClass = '') {
  const row = document.createElement('tr');
  if (rowClass) row.className = rowClass;
  const head = node('th', label);
  head.scope = 'row';
  row.append(head);
  const cells = seats.map((seat, index) => {
    const column = document.createElement('td');
    const item = callback(seat, index);
    column.append(item);
    row.append(column);
    return item;
  });
  element(bodyId).append(row);
  return cells;
}

for (let hand = 0; hand < 8; hand += 1) {
  const choice = node('label', undefined, 'choice');
  const toggle = node('input');
  toggle.type = 'checkbox';
  toggle.defaultChecked = true;
  choice.append(toggle, `第 ${hand + 1} 副`);
  element('hand-options').append(choice);
  handOptions.push(toggle);
  scoreInputs.push(addScoreRow(`第 ${hand + 1} 副`, (seat, index) => {
    const input = field(`hand-${hand}-${index}`, `第 ${hand + 1} 副${seat}家副分`);
    input.addEventListener('focus', () => focusSource('hands', hand, index));
    return input;
  }));
  cumulativeInputs.push(addScoreRow('累计', (seat, index) => {
    const input = field(`cumulative-${hand}-${index}`, `第 ${hand + 1} 副${seat}家纸表累计副分`);
    if (hand === 0) input.placeholder = '可留空';
    input.addEventListener('focus', () => focusSource('cumulative', hand, index));
    return input;
  }, 'score-rows', 'cumulative-row'));
}
const paperTotals = addScoreRow('纸表总副分', (seat, index) => {
  const input = field(`paper-${index}`, `${seat}家纸表总副分`);
  input.addEventListener('focus', () => focusSource('totals', 0, index));
  return input;
});
const penaltyInputs = Array.from({length: 3}, (item, row) => addScoreRow(`第 ${row + 1} 条`, (seat, index) => {
  const input = field(`penalty-${row}-${index}`, `${seat}家第 ${row + 1} 条判罚扣分`, {placeholder: '空白'});
  input.addEventListener('focus', () => focusSource('penalties', row, index));
  return input;
}, 'penalty-rows'));
const scoreTotals = addScoreRow('副分合计', () => node('output', '—'), 'summary-rows');
const penaltyTotals = addScoreRow('扣减合计', () => node('output', '—'), 'summary-rows');
const adjustedTotals = addScoreRow('总副分', () => node('output', '—'), 'summary-rows');
const localRanks = addScoreRow('本桌名次', () => node('output', '—'), 'summary-rows');
const localPoints = addScoreRow('盘分', () => node('output', '—'), 'summary-rows');

function loadSource(scan) {
  source = scan;
  element('source-card').hidden = !scan;
  element('review-layout').classList.toggle('with-image', Boolean(scan));
  element('cell-preview').hidden = true;
  if (scan) sheetPreview.src = scan.preview;
  else sheetPreview.removeAttribute('src');
  if (scan?.penaltyPreview) penaltyPreview.src = scan.penaltyPreview;
  else penaltyPreview.removeAttribute('src');
  headerPreview.hidden = !scan?.header?.preview;
  if (!headerPreview.hidden) headerPreview.src = scan.header.preview;
  else headerPreview.removeAttribute('src');
  message(element('image-detail'), scan ? '点选成绩格，查看对应纸表。' : '');
  const penaltyHint = element('penalty-hint');
  penaltyHint.hidden = !scan || Boolean(scan.penalties);
  if (!penaltyHint.hidden) message(penaltyHint, '未读到判罚区，请对照原表核对。', 'error');
}

function focusSource(kind, row, seat) {
  const isHeader = kind === 'header';
  const image = isHeader ? headerPreview : kind === 'penalties' && source?.penaltyPreview ? penaltyPreview : sheetPreview;
  if (!source || !image.complete || !image.naturalWidth) return;
  const cell = isHeader ? (row === 'playerCodes' ? source.header?.playerCodes?.[seat] : source.header?.[row])
    : (kind === 'totals' ? source.totals[seat] : source[kind]?.[kind === 'penalties' ? row : source.handNumbers.indexOf(row + 1)]?.[seat]);
  const detail = element('cell-preview');
  if (!cell?.box) {
    detail.hidden = true;
    message(element('image-detail'), '未定位该格，请在完整纸表上核对。', 'error');
    return;
  }
  const context = detail.getContext('2d');
  const [left, top, width, height] = cell.box;
  const scale = Math.min(detail.width / width, detail.height / height);
  context.fillStyle = '#ffffff';
  context.fillRect(0, 0, detail.width, detail.height);
  context.drawImage(image, left, top, width, height, (detail.width - scale * width) / 2,
    (detail.height - scale * height) / 2, scale * width, scale * height);
  detail.hidden = false;
  if (isHeader) {
    const label = {round: '局次', table: '桌号', playerCodes: `${seats[seat]}家选手编号`}[row];
    message(element('image-detail'), `${label} · ${cell.value ?? (cell.ink ? '未读清' : '空白')}`);
    return;
  }
  const captions = {hands: `第 ${row + 1} 副副分`, cumulative: `第 ${row + 1} 副累计`, totals: '纸表总副分', penalties: `第 ${row + 1} 条判罚`};
  const reading = cell.value === null ? (cell.ink === false ? '疑似空白' : '未读出') : `识别建议 ${signed(cell.value)}`;
  message(element('image-detail'), `${seats[seat]}家 · ${captions[kind]} · ${reading}`);
}

function screenshotFlag(input, cell) {
  const flagged = Boolean(cell) && !input.dataset.touched && cell.ink !== false && (cell.value === null || cell.confidence < .76);
  input.classList.toggle('flagged', flagged);
  return flagged ? 1 : 0;
}

function markInvalid(input, invalid) {
  input.classList.toggle('mismatch', invalid);
  if (invalid) input.setAttribute('aria-invalid', 'true');
  else input.removeAttribute('aria-invalid');
}

function gotoIssues() {
  const heading = element('error-heading');
  element('error-panel').scrollIntoView({block: 'start'});
  heading.focus({preventScroll: true});
}

function renderIssues(issues, force = false) {
  if (!force && JSON.stringify(issues) === JSON.stringify(reviewIssues)) return;
  reviewIssues = issues;
  element('error-panel').hidden = issues.length === 0;
  element('go-errors').hidden = issues.length === 0;
  element('error-heading').textContent = `需要核对 ${issues.length} 项`;
  element('toggle-errors').hidden = issues.length <= 5;
  element('toggle-errors').textContent = showAllIssues ? '收起部分提示' : `查看全部 ${issues.length} 项`;
  element('toggle-errors').setAttribute('aria-expanded', String(showAllIssues));
  const visible = showAllIssues ? issues : issues.slice(0, 5);
  element('error-list').replaceChildren(...visible.map(({title, detail, inputId}) => {
    const row = document.createElement('li');
    const button = node('button');
    button.type = 'button';
    button.append(node('strong', title), node('span', detail));
    button.addEventListener('click', () => {
      const target = element(inputId);
      target.scrollIntoView({block: 'center'});
      target.focus({preventScroll: true});
    });
    row.append(button);
    return row;
  }));
}

function updateChecks() {
  const handNumbers = handOptions.flatMap((input, index) => input.checked ? [index + 1] : []);
  const handCount = handNumbers.length;
  element('hand-count').textContent = `实打 ${handCount} 副 · 调整`;
  for (const rows of [scoreInputs, cumulativeInputs]) {
    rows.forEach((row, index) => { row[0].closest('tr').hidden = !handOptions[index].checked; });
  }
  const countWarning = element('hand-count-warning');
  const omitted = handOptions.flatMap((input, index) => !input.checked && (source?.handNumbers.includes(index + 1) ||
    [...scoreInputs[index], ...cumulativeInputs[index]].some((field) => field.value.trim())) ? [index + 1] : []);
  countWarning.hidden = handCount > 0 && !omitted.length;
  if (!countWarning.hidden) message(countWarning, handCount ? `第 ${omitted.join('、')} 副已排除，请核对原表。` : '未找到有笔迹的成绩行，请核对原表。', 'error');
  const hands = handNumbers.map((number) => scoreInputs[number - 1].map(valueOf));
  const cumulative = handNumbers.map((number) => cumulativeInputs[number - 1].map(valueOf));
  // 空格按实打末副累计取值。用占位值显示，方便调整副数、改累计和恢复草稿时重新取值。
  const last = cumulative[handCount - 1];
  const fromLast = [];
  const paper = paperTotals.map((input, seat) => {
    input.placeholder = '';
    if (input.value.trim()) return valueOf(input);
    const value = last?.[seat];
    if (value == null || Math.abs(value) > 9999) return null;
    fromLast.push(seat);
    input.placeholder = signed(value);
    return value;
  });
  const totalHint = element('paper-total-hint');
  totalHint.hidden = !fromLast.length;
  totalHint.textContent = fromLast.length
    ? `${fromLast.length === 4 ? '四家' : fromLast.map(i => seats[i]).join('、') + '家'}总副分留空，已采用第 ${handNumbers[handCount - 1]} 副累计。`
    : '';
  const penalties = penaltyInputs.map((row) => row.map(penaltyOf));
  const totals = Array(4).fill(handCount ? 0 : null);
  const penaltyPending = Boolean(source && !source.penalties && !element('penalties-reviewed').checked);
  const deductions = Array(4).fill(penaltyPending ? null : 0);
  const nonzero = [];
  const unbalancedCumulative = [];
  const cumulativeMismatch = [];
  const totalMismatch = [];
  let paperMissing = false;
  const issues = [];
  const incomplete = [];
  const recordIssue = (target, title, detail) => ({inputId: target.id, title, detail});
  const canShowEmpty = Boolean(source) || revealIncomplete;
  const computed = hands.map((row, hand) => row.map((score, seat) => {
    const throughHand = hands.slice(0, hand + 1).map((prior) => prior[seat]);
    return throughHand.every((value) => value !== null && Math.abs(value) <= 999)
      ? throughHand.reduce((sum, value) => sum + value, 0) : null;
  }));
  let flagged = 0;
  let blanks = 0;
  let invalidPenalty = 0;
  for (const [hand, scores] of hands.entries()) {
    const handNumber = handNumbers[hand];
    const scoreRow = scoreInputs[handNumber - 1];
    const runningRow = cumulativeInputs[handNumber - 1];
    const sourceRow = source?.handNumbers.indexOf(handNumber);
    const running = cumulative[hand];
    const positive = scores.reduce((sum, value) => value > 0 ? sum + value : sum, 0);
    const negative = scores.reduce((sum, value) => value < 0 ? sum - value : sum, 0);
    const scoreMismatch = scores.every((value) => value !== null) && positive !== negative;
    const runningMismatch = running.every((value) => value !== null) && running.reduce((sum, value) => sum + value, 0) !== 0;
    scoreRow[0].closest('tr').classList.toggle('balance-error', scoreMismatch);
    runningRow[0].closest('tr').classList.toggle('balance-error', runningMismatch);
    if (scoreMismatch) nonzero.push(`${handNumber}（+${positive} / −${negative}）`);
    if (runningMismatch) unbalancedCumulative.push(handNumber);
    let mismatched = false;
    const checkedScores = [];
    const checkedTotals = [];
    for (const [seat, value] of scores.entries()) {
      const badScore = value === null || Math.abs(value) > 999;
      const optionalBlank = handNumber === 1 && !runningRow[seat].value.trim();
      const badCumulative = !optionalBlank && (running[seat] === null || Math.abs(running[seat]) > 9999);
      totals[seat] = badScore || totals[seat] === null ? null : totals[seat] + value;
      const hasCumulative = !optionalBlank && !badCumulative;
      const crossMismatch = hasCumulative && totals[seat] !== null && running[seat] !== totals[seat];
      if (crossMismatch) mismatched = true;
      if (badScore) blanks += 1;
      if (badCumulative) blanks += 1;
      const scoreInput = scoreRow[seat];
      const cumulativeInput = runningRow[seat];
      const caption = `第 ${handNumber} 副 · ${seats[seat]}家`;
      const afterBlankFirst = hand > 0 && handNumbers[hand - 1] === 1 &&
        !cumulativeInputs[0][seat].value.trim();
      const previous = hand === 0 ? 0 : afterBlankFirst ? computed[hand - 1][seat] : cumulative[hand - 1][seat];
      const localConflicts = !badScore && hasCumulative && previous !== null && previous + value !== running[seat];
      const firstDrift = crossMismatch && (hand === 0 || previous === computed[hand - 1][seat]);
      if (localConflicts) {
        const firstCaption = hand === 0 ? '起始累计' : afterBlankFirst ? '第 1 副副分' : `第 ${handNumbers[hand - 1]} 副累计`;
        const detail = `副分填 ${signed(value)}；${firstCaption} ${signed(previous)} 到本副累计 ${signed(running[seat])} 的差值是 ${signed(running[seat] - previous)}。`;
        const drift = crossMismatch ? ` 按当前已录副分逐项加总，本副累计应为 ${signed(totals[seat])}。` : '';
        issues.push(recordIssue(scoreInput, `${caption} · 副分与累计对不上`, detail + drift));
        checkedScores.push(scoreInput);
        checkedTotals.push(cumulativeInput);
      } else if (firstDrift) {
        issues.push(recordIssue(cumulativeInput, `${caption} · 累计副分不符`, `当前 ${signed(running[seat])}，按已录逐副加总应为 ${signed(totals[seat])}。请核对累计和前面的副分。`));
        checkedTotals.push(cumulativeInput);
      }
      if (badScore && (canShowEmpty || scoreInput.value.trim())) {
        incomplete.push(recordIssue(scoreInput, `${caption} · 副分${value === null && !scoreInput.value.trim() ? '未填写' : '无效'}`, '请对照纸表录入整数，零分请明确填 0。'));
      }
      if (badCumulative && (canShowEmpty || cumulativeInput.value.trim())) {
        incomplete.push(recordIssue(cumulativeInput, `${caption} · 累计副分${running[seat] === null && !cumulativeInput.value.trim() ? '未填写' : '无效'}`, '请照纸表填写累计副分，不要照抄系统计算值。'));
      }
      flagged += screenshotFlag(scoreInput, source?.hands[sourceRow]?.[seat]);
      flagged += screenshotFlag(cumulativeInput, optionalBlank && !source?.cumulative[sourceRow]?.[seat]?.ink
        ? null : source?.cumulative[sourceRow]?.[seat]);
      markInvalid(scoreInput, localConflicts || (badScore && (canShowEmpty || Boolean(scoreInput.value.trim()))));
      markInvalid(cumulativeInput, localConflicts || firstDrift || (badCumulative && (canShowEmpty || Boolean(cumulativeInput.value.trim()))));
    }
    if (scoreMismatch) {
      const target = checkedScores[0] || scoreRow.find((input) => input.classList.contains('flagged')) || scoreRow[0];
      issues.push(recordIssue(target, `第 ${handNumber} 副 · 四家副分不平衡`, `正分共 ${positive}，负分绝对值共 ${negative}。单靠合计无法确定哪家有错。`));
    }
    if (runningMismatch && !checkedTotals.length) {
      const sum = running.reduce((total, value) => total + value, 0);
      const target = runningRow.find((input) => input.classList.contains('flagged')) || runningRow[0];
      issues.push(recordIssue(target, `第 ${handNumber} 副 · 四家累计不平衡`, `纸表累计合计为 ${signed(sum)}，应为 0。请从这副起检查红色行和橙色格。`));
    }
    if (mismatched) cumulativeMismatch.push(handNumber);
  }
  for (const [row, values] of penalties.entries()) {
    for (const [seat, value] of values.entries()) {
      const guess = source?.penalties?.[row]?.[seat];
      const input = penaltyInputs[row][seat];
      const invalid = Number.isNaN(value) || (value === null && (unreadDraftPenalties.has(input.id) || guess?.ink && guess.value === null));
      if (invalid) invalidPenalty += 1;
      deductions[seat] = deductions[seat] === null || invalid ? null : deductions[seat] + (value ?? 0);
      flagged += screenshotFlag(input, guess);
      markInvalid(input, Boolean(invalid));
      if (invalid) issues.push(recordIssue(input, `${seats[seat]}家 · 第 ${row + 1} 条判罚不清楚`, '请对照纸表填写扣分；若确认没有扣分，填 0。'));
    }
  }
  const adjusted = totals.map((total, seat) => total === null || deductions[seat] === null ? null : total * 100 - deductions[seat]);
  const allAdjusted = adjusted.every((value) => value !== null);
  const basePoints = [4, 3, 2, 1];
  for (const [seat, total] of totals.entries()) {
    const validPaper = paper[seat] !== null && Math.abs(paper[seat]) <= 9999;
    const entered = Boolean(paperTotals[seat].value.trim());
    // 末副累计缺失时提示该格即可。只打了首副且累计也留空时，需补一个总分来源。
    const needsPaper = !validPaper && (entered || handNumbers[handCount - 1] === 1);
    if (needsPaper) paperMissing = true;
    // 引用的累计已在上面逐副核对，不重复报一次总分不符。
    const mismatch = !fromLast.includes(seat) && total !== null && validPaper && total !== paper[seat];
    if (mismatch) {
      totalMismatch.push(seats[seat]);
      issues.push(recordIssue(paperTotals[seat], `${seats[seat]}家 · 本局总副分不符`, `纸表是 ${signed(paper[seat])}，${handCount} 副合计是 ${signed(total)}。`));
    } else if (needsPaper && (canShowEmpty || entered)) {
      incomplete.push(recordIssue(paperTotals[seat], `${seats[seat]}家 · 本局总副分未填或无效`, '请核对总副分。若纸表留空，请填写最后一副的累计副分。'));
    }
    flagged += screenshotFlag(paperTotals[seat], source?.totals[seat]);
    markInvalid(paperTotals[seat], mismatch || (needsPaper && (canShowEmpty || entered)));
    scoreTotals[seat].value = total === null ? '—' : signed(total);
    penaltyTotals[seat].value = deductions[seat] === null ? '—' : String(deductions[seat] / 100);
    adjustedTotals[seat].value = adjusted[seat] === null ? '—' : signed(adjusted[seat] / 100);
    const rank = allAdjusted ? 1 + adjusted.filter((value) => value > adjusted[seat]).length : null;
    const tied = allAdjusted ? adjusted.filter((value) => value === adjusted[seat]).length : 0;
    localRanks[seat].value = rank === null ? '—' : `${rank}${tied > 1 ? '（并列）' : ''}`;
    localPoints[seat].value = rank === null ? '—' : String(basePoints.slice(rank - 1, rank - 1 + tied).reduce((sum, value) => sum + value, 0) / tied);
  }
  const alerts = [];
  if (blanks) alerts.push(`${blanks} 个副分或累计未填写／格式不对`);
  if (paperMissing) alerts.push('请核对纸表总副分或末副累计');
  if (nonzero.length) alerts.push(`逐副正负不相抵：${nonzero.join('、')}`);
  if (unbalancedCumulative.length) alerts.push(`累计不为零：第 ${unbalancedCumulative.join('、')} 副`);
  if (cumulativeMismatch.length) alerts.push(`纸表累计与逐副加总不符：第 ${cumulativeMismatch.join('、')} 副`);
  if (totalMismatch.length) alerts.push(`${totalMismatch.join('、')}家总副分与逐副加总不符`);
  if (penaltyPending) alerts.push('未读到判罚区，请核对确认后重新排名');
  if (invalidPenalty) alerts.push(`${invalidPenalty} 格判罚须手动核对；确认为空可填 0`);
  const details = [...issues, ...incomplete];
  const status = alerts.length ? `${alerts.join('；')}。` : (handCount ? '副分校验通过。' : '');
  const reminder = flagged ? `请对照纸表核对 ${flagged} 个橙色格。` : '';
  message(element('check-status'), status + reminder, alerts.length ? 'error' : flagged ? '' : 'success');
  const warning = element('digit-warning');
  warning.hidden = source?.provider !== 'score-digits' || (details.length < 5 && flagged < 8);
  if (!warning.hidden) {
    const retry = competitionMode ? '请对照纸表逐格核对，或用清晰原图重试。'
      : '建议用清晰原图重试，或点「用同一张照片对比其他方式」选择 GPT 复核。';
    message(warning, alerts.length ? 'FY3 读出的分数有多处疑点。' + retry
      : '副分、累计和总分相符。橙色格的笔迹较难辨认，请对照原表确认。', alerts.length ? 'error' : '');
  }
  renderIssues(details);
  return {hands, handNumbers, cumulative, paper, penalties, details, adjusted};
}

function clearResult() {
  element('compare-methods').hidden = true;
  tableConflict = null;
  if (element('table-dialog').open) element('table-dialog').close();
  renderTableConfirmation();
  loadCapture();
  unreadDraftPenalties.clear();
  editingRecord = null;
  revealIncomplete = false;
  showAllIssues = false;
  form.reset();
  element('hand-selection').open = false;
  for (const input of [...scoreInputs.flat(), ...cumulativeInputs.flat(), ...paperTotals, ...penaltyInputs.flat()]) delete input.dataset.touched;
  for (const id of ['round', 'table', ...seats.map((seat, index) => `code-${index}`)]) element(id).classList.remove('flagged');
  element('header-status').hidden = true;
  element('round').readOnly = false;
  element('table').readOnly = false;
  element('new-entry').hidden = true;
  element('result-title').textContent = '待录入成绩';
  element('save-result').textContent = '确认并计入排名';
  if (competitionMode) {
    pendingSubmission = null;
    element('result-title').textContent = '待提交成绩';
    element('save-result').textContent = '提交给管理员';
    applyCompetitionSeats();
  }
  loadSource(null);
  message(element('save-status'), '');
  updateChecks();
}

function applyCompetitionSeats() {
  if (!competitionTable) return;
  element('round').value = String(competitionSession.round);
  element('table').value = String(competitionTable.table);
  element('round').readOnly = true;
  element('table').readOnly = true;
  competitionTable.players.forEach((player, index) => {
    const code = element(`code-${index}`);
    const name = element(`name-${index}`);
    code.value = player.code;
    name.value = player.name;
    code.readOnly = true;
    name.readOnly = true;
  });
  element('competition-seats').textContent = competitionTable.players.map((player, index) =>
    `${seats[index]} ${player.code} ${player.name}`).join('　');
}

function setTableConflict(recognized) {
  if (!Number.isSafeInteger(recognized) || recognized < 1 || recognized > 9999 || recognized === competitionTable?.table) return;
  tableConflict = {recognized, confirmed: false};
  renderTableConfirmation();
}

function renderTableConfirmation() {
  const unresolved = Boolean(tableConflict && !tableConflict.confirmed);
  element('table-confirmation').hidden = !unresolved;
  element('confirmed').disabled = unresolved;
  element('save-result').disabled = unresolved || saving;
  if (unresolved) {
    message(element('table-conflict-status'), `选择的是 ${competitionTable.table} 号桌，纸表识别为 ${tableConflict.recognized} 号桌。确认正确桌号后才能提交。`, 'error');
  }
}

function openTableConfirmation() {
  if (!tableConflict || tableConflict.confirmed) return;
  const dialog = element('table-dialog');
  const selected = competitionTable.table;
  const recognized = tableConflict.recognized;
  const available = competitionSession.tables.some(table => table.table === recognized);
  element('table-dialog-notice').textContent = `你选择的是 ${selected} 号桌，纸表识别为 ${recognized} 号桌。请对照原表上的桌号。` +
    (available ? ' 切换后会保留分数，但请重新核对该桌的座位及成绩。' : ` ${recognized} 号桌不在本轮可交分名单中；若原表确实是该桌，请不要提交，联系管理员。`);
  element('confirm-selected-table').textContent = `确认 ${selected} 号桌（当前选择）`;
  const alternative = element('confirm-recognized-table');
  alternative.textContent = `改用 ${recognized} 号桌（纸表识别）`;
  alternative.hidden = !available;
  if (!dialog.open) dialog.showModal();
}

function updateCompetitionHeader(scan) {
  const roundRead = scan?.header?.round?.value;
  const wrongRound = roundRead != null && Number(roundRead) !== competitionSession.round;
  const mismatchedCode = scan?.header?.playerCodes?.some((cell, index) => cell.value != null &&
    cell.confidence >= .9 && String(cell.value).toUpperCase() !== competitionTable.players[index].code);
  const headerStatus = element('header-status');
  headerStatus.hidden = !wrongRound && !mismatchedCode;
  if (wrongRound) message(headerStatus, '纸表局次与当前比赛局次不同，请核对。', 'error');
  else if (mismatchedCode) message(headerStatus, '纸表编号与排座不同，交分仍以管理端排座为准。');
}

element('review-table').addEventListener('click', openTableConfirmation);
element('table-dialog').querySelector('form').addEventListener('submit', event => {
  event.preventDefault();
  const choice = event.submitter?.value;
  if (!tableConflict || (choice !== 'selected' && choice !== 'recognized')) {
    element('table-dialog').close();
    return;
  }
  if (choice === 'recognized') {
    const target = competitionSession.tables.find(table => table.table === tableConflict.recognized);
    if (!target) return;
    competitionTable = target;
    element('competition-table').value = String(target.table);
    applyCompetitionSeats();
    updateCompetitionHeader(source);
    pendingSubmission = null;
    element('penalties-reviewed').checked = false;
  }
  tableConflict.confirmed = true;
  element('confirmed').checked = false;
  renderTableConfirmation();
  message(element('save-status'), `已确认 ${competitionTable.table} 号桌，请核对座位和成绩后提交。`);
  persistDraft();
  element('table-dialog').close();
  element('confirmed').focus();
});

function competitionHeaders(contentType) {
  const headers = {'Authorization': `Bearer ${competitionToken}`};
  if (contentType) headers['Content-Type'] = contentType;
  return headers;
}

function draftMessage(text, tone = '') {
  const status = element('competition-draft');
  status.hidden = !text;
  message(status, text, tone);
}

async function prepareDraftStorage() {
  try {
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(competitionToken));
    draftKey = draftPrefix + Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('');
    for (let index = localStorage.length - 1; index >= 0; index -= 1) {
      const key = localStorage.key(index);
      if (key?.startsWith(draftPrefix) && !readDraft(key)) localStorage.removeItem(key);
    }
  } catch { draftKey = null; }
}

function readDraft(key = draftKey) {
  if (!key) return null;
  try {
    const saved = JSON.parse(localStorage.getItem(key));
    return saved?.expires > Date.now() && saved.expires <= Date.now() + draftDuration ? saved : null;
  } catch { return null; }
}

function discardDraft() {
  if (draftKey) {
    try { localStorage.removeItem(draftKey); } catch { return; }
  }
  draftMessage('');
}

function singlesDraftInputs() {
  return [...scoreInputs.flat(), ...cumulativeInputs.flat(), ...paperTotals, ...penaltyInputs.flat()];
}

function manualDraftInputs() { return [...element('manual-rows').querySelectorAll('input')]; }

function hasScoreDraft() {
  return competitionSession.scoring.ocr ? source || singlesDraftInputs().some(input => input.value) ||
    handOptions.some(input => input.checked !== input.defaultChecked) : manualDraftInputs().some(input => input.value !== input.defaultValue) ||
    element('manual-rows').querySelectorAll('[data-field="team_hands"]').length > 1;
}

function persistDraft() {
  if (!competitionMode || !competitionTable) return;
  if (!hasScoreDraft()) { discardDraft(); return; }
  try {
    if (!draftKey) throw new Error('Storage unavailable');
    const singles = competitionSession.scoring.ocr;
    const inputs = singles ? singlesDraftInputs() : manualDraftInputs();
    localStorage.setItem(draftKey, JSON.stringify({expires: Date.now() + draftDuration,
      round: competitionSession.round, revision: competitionSession.seat_revision, scoring: competitionSession.scoring.key,
      table: competitionTable.table, codes: competitionTable.players.map(player => player.code),
      recognizedTable: tableConflict?.recognized,
      values: inputs.map(input => input.value.slice(0, 64)),
      hands: singles ? handOptions.map(input => input.checked) : element('manual-rows').querySelectorAll('[data-field="team_hands"]').length,
      unreadPenalties: singles ? penaltyInputs.flat().filter(input => unreadDraftPenalties.has(input.id)).map(input => input.id) : [],
      submission: pendingSubmission}));
    if (element('competition-draft').hidden || element('competition-draft').classList.contains('error')) {
      draftMessage('成绩草稿已保存在此浏览器，不含照片；还未确认收到。');
    }
  } catch { draftMessage('此浏览器无法保存草稿，请保持页面打开。', 'error'); }
}

function selectCompetitionTable(selected) {
  stopCamera();
  message(cameraStatus, '整张表入镜，稳住即可自动抓拍。');
  competitionTable = selected || null;
  element('competition-receipt').hidden = true;
  element('competition-seats').textContent = '';
  if (!competitionSession.scoring.ocr) {
    pendingSubmission = null;
    if (selected) renderManualScores();
    else element('competition-manual').hidden = true;
    return;
  }
  clearResult();
  for (const tab of document.querySelectorAll('[data-page]')) tab.disabled = !selected;
  if (selected) show('scan');
  else for (const name of ['scan', 'review']) element(`page-${name}`).hidden = true;
}

function restoreDraft(select) {
  const saved = readDraft();
  if (!saved) return;
  const table = competitionSession.tables.find(candidate => candidate.table === saved.table);
  const singles = competitionSession.scoring.ocr;
  if (!table || saved.round !== competitionSession.round || saved.revision !== competitionSession.seat_revision ||
      saved.scoring !== competitionSession.scoring.key || JSON.stringify(saved.codes) !== JSON.stringify(table.players.map(player => player.code)) ||
      !Array.isArray(saved.values) || saved.values.length > singlesDraftInputs().length || saved.values.some(value => typeof value !== 'string' || value.length > 64) ||
      !Array.isArray(saved.unreadPenalties) || saved.unreadPenalties.length > penaltyInputs.flat().length ||
      (singles ? !Array.isArray(saved.hands) || saved.hands.length !== handOptions.length || saved.hands.some(value => typeof value !== 'boolean') :
        !Number.isInteger(saved.hands) || saved.hands < 0 || saved.hands > (competitionSession.hands_per_round ?? 32) ||
        (saved.hands > 0) !== competitionSession.scoring.teams)) {
    discardDraft();
    return;
  }
  select.value = String(table.table);
  selectCompetitionTable(table);
  if (!singles) for (let index = 1; index < saved.hands; index += 1) addManualHand();
  const inputs = singles ? singlesDraftInputs() : manualDraftInputs();
  if (inputs.length !== saved.values.length) { select.value = ''; selectCompetitionTable(null); discardDraft(); return; }
  inputs.forEach((input, index) => { input.value = saved.values[index]; });
  const submission = saved.submission;
  if (submission && typeof submission.fingerprint === 'string' && submission.fingerprint.length < 6000 &&
      typeof submission.requestId === 'string' && /^[a-f0-9-]{36}$/.test(submission.requestId) && typeof submission.correction === 'boolean') pendingSubmission = submission;
  if (singles) {
    setTableConflict(saved.recognizedTable);
    handOptions.forEach((input, index) => { input.checked = saved.hands[index]; });
    unreadDraftPenalties = new Set(penaltyInputs.flat().map(input => input.id).filter(id => saved.unreadPenalties.includes(id)));
    element('result-title').textContent = '已恢复成绩 · 待复核';
    updateChecks();
    show('review');
    openTableConfirmation();
  }
  draftMessage('已恢复此轮此桌的草稿。照片和确认勾选未恢复，请对照纸表重新核对后提交。');
}

async function initCompetition() {
  document.title = '三少麻将计分系统 · 选手交分';
  document.body.classList.add('competition-mode');
  document.querySelector('.brand small').textContent = '选手交分';
  document.querySelector('[data-page="ranking"]').hidden = true;
  for (const tab of document.querySelectorAll('[data-page]')) tab.disabled = true;
  element('page-scan').hidden = true;
  element('competition-context').hidden = false;
  const status = element('competition-status');
  if (!/^[A-Za-z0-9_-]{43}$/.test(competitionToken)) {
    message(status, '交分链接无效，请重新扫描管理员提供的二维码。', 'error');
    return;
  }
  try {
    await prepareDraftStorage();
    competitionSession = await requestJson('/api/submit/session', {headers: competitionHeaders(), credentials: 'omit'});
    element('competition-name').textContent = competitionSession.event_name;
    const plan = element('competition-plan');
    plan.hidden = !competitionSession.hands_per_round;
    if (!plan.hidden) plan.textContent = `本局计划 ${competitionSession.hands_per_round} 副，请按实际成绩交分。`;
    const scanner = competitionSession.scoring.ocr;
    if (scanner && competitionSession.hands_per_round) {
      handOptions.forEach((input, index) => { input.defaultChecked = index < competitionSession.hands_per_round; });
    }
    message(status, scanner ? `第 ${competitionSession.round} 轮 · 请先选择桌号，再拍照或手填。` :
      `第 ${competitionSession.round} 轮 · ${competitionSession.scoring.label} · 请选择桌号，再手动录分。`);
    const select = element('competition-table');
    select.replaceChildren(new Option('请选择', ''), ...competitionSession.tables.map((table) =>
      new Option(`${table.table} 桌`, String(table.table))));
    element('competition-table-label').hidden = false;
    select.addEventListener('change', () => {
      const selected = competitionSession.tables.find((table) => String(table.table) === select.value);
      if (competitionTable && (retryPhoto || hasScoreDraft()) &&
          !window.confirm('切换桌号会清除当前未提交的录分，请确认。')) {
        select.value = String(competitionTable.table);
        return;
      }
      discardDraft();
      selectCompetitionTable(selected);
    });
    restoreDraft(select);
  } catch (error) {
    if (error.status === 401) discardDraft();
    message(status, error.message, 'error');
  }
}

function manualRow(key, title, count, min, max, step = 1, initial = '') {
  const row = element('manual-rows').insertRow();
  row.dataset.field = key;
  const header = document.createElement('th');
  header.scope = 'row';
  header.textContent = title;
  row.append(header);
  for (let index = 0; index < count; index += 1) {
    const input = document.createElement('input');
    input.type = 'number';
    input.inputMode = min < 0 || step !== 1 ? 'text' : 'numeric';
    input.required = true;
    input.min = String(min);
    input.max = String(max);
    input.step = String(step);
    input.defaultValue = initial;
    input.setAttribute('aria-label', `${title} ${competitionSession.scoring.teams ? ['东西队', '南北队'][index] : seats[index]}`);
    row.insertCell().append(input);
  }
  return row;
}

function addManualHand() {
  const rows = element('manual-rows');
  const count = rows.querySelectorAll('[data-field="team_hands"]').length;
  const limit = competitionSession.hands_per_round ?? 32;
  if (count >= limit) return;
  const hand = manualRow('team_hands', `第 ${count + 1} 副`, 2, -9999, 9999);
  rows.insertBefore(hand, rows.querySelector('[data-field="score_penalties"]'));
  element('manual-add-hand').disabled = count + 1 >= limit;
  element('manual-remove-hand').disabled = count === 0;
}

function renderManualScores() {
  const doubles = competitionSession.scoring.teams;
  element('competition-seats').textContent = competitionTable.players.map((player, index) =>
    `${seats[index]} ${player.code} ${player.name}${doubles ? `（${player.team_name}）` : ''}`).join('　');
  element('manual-instructions').textContent = doubles ? '按纸表顺序分别填写东西队、南北队逐副副分，两种扣罚分开填写。' :
    '填写四家已结算的原始比赛分（扣罚前）及裁判扣分。';
  element('manual-head').replaceChildren(...['项目', ...(doubles ? ['东西队', '南北队'] : seats)].map(text => {
    const cell = document.createElement('th');
    cell.scope = 'col';
    cell.textContent = text;
    return cell;
  }));
  element('manual-rows').replaceChildren();
  element('manual-hand-actions').hidden = !doubles;
  if (doubles) {
    manualRow('score_penalties', '副分扣罚', 2, 0, 9999, 0.01, '0');
    manualRow('point_penalties', '盘分扣罚', 2, 0, 100, 0.25, '0');
    addManualHand();
  } else {
    manualRow('totals', '原始比赛分', 4, -999999, 999999);
    manualRow('penalties', '裁判扣分', 4, 0, 99999, 1, '0');
  }
  element('manual-confirmed').checked = false;
  message(element('manual-status'), '');
  element('competition-manual').hidden = false;
}

element('manual-add-hand').addEventListener('click', () => {
  addManualHand();
  element('manual-confirmed').checked = false;
  persistDraft();
});
element('manual-remove-hand').addEventListener('click', () => {
  const hands = [...element('manual-rows').querySelectorAll('[data-field="team_hands"]')];
  if (hands.length <= 1) return;
  hands.at(-1).remove();
  element('manual-add-hand').disabled = false;
  element('manual-remove-hand').disabled = hands.length === 2;
  element('manual-confirmed').checked = false;
  persistDraft();
});

element('manual-form').addEventListener('input', event => {
  if (event.target.id !== 'manual-confirmed') element('manual-confirmed').checked = false;
  persistDraft();
});

element('manual-form').addEventListener('submit', async event => {
  event.preventDefault();
  if (!competitionSession || !competitionTable || saving) return;
  const payload = {confirmed: true, penaltiesReviewed: true, round: competitionSession.round, table: competitionTable.table};
  for (const row of element('manual-rows').rows) {
    const values = [...row.querySelectorAll('input')].map(input => input.valueAsNumber);
    if (row.dataset.field === 'team_hands') (payload.team_hands ||= []).push(values);
    else payload[row.dataset.field] = values;
  }
  saving = true;
  element('manual-fields').disabled = true;
  element('competition-table').disabled = true;
  message(element('manual-status'), '正在提交……');
  try {
    const receipt = await sendCompetitionScore(payload);
    if (receipt) { discardDraft(); pendingSubmission = null; renderManualScores(); showReceipt(receipt); }
    else message(element('manual-status'), '已取消提交更正，草稿保留。');
  } catch (error) {
    message(element('manual-status'), error.message, 'error');
  } finally {
    saving = false;
    element('manual-fields').disabled = false;
    element('competition-table').disabled = false;
  }
});

function loadCapture(blob) {
  if (captureUrl) URL.revokeObjectURL(captureUrl);
  captureUrl = null;
  const extension = blob?.type === 'image/png' ? 'png' : blob?.type === 'image/webp' ? 'webp' : 'jpg';
  captureFile = blob ? new File([blob], `计分表-${Date.now()}.${extension}`, {type: blob.type}) : null;
  element('capture-actions').hidden = !captureFile;
  element('capture-fallback').open = false;
  element('capture-preview').removeAttribute('src');
  element('download-photo').removeAttribute('href');
}

element('capture-fallback').addEventListener('toggle', () => {
  if (!captureFile || !element('capture-fallback').open) return;
  captureUrl ||= URL.createObjectURL(captureFile);
  element('capture-preview').src = captureUrl;
  element('download-photo').href = captureUrl;
  element('download-photo').download = captureFile.name;
});

element('save-photo').addEventListener('click', async () => {
  const file = captureFile;
  if (!file) return;
  const data = {files: [file]};
  if (navigator.canShare?.(data)) {
    try {
      await navigator.share(data);
      return;
    } catch (error) {
      if (error.name === 'AbortError' || file !== captureFile) return;
    }
  }
  element('capture-fallback').open = true;
});

function proposeResult(scan, photo = null) {
  clearResult();
  loadSource(scan);
  handOptions.forEach((input, index) => { input.checked = scan.handNumbers.includes(index + 1); });
  loadCapture(photo);
  const header = scan.header;
  for (const key of ['round', 'table']) {
    const input = element(key);
    const cell = header?.[key];
    input.value = cell?.value ?? '';
    input.classList.toggle('flagged', cell?.value == null || cell.confidence < .76);
  }
  header?.playerCodes?.forEach((cell, seat) => {
    const input = element(`code-${seat}`);
    input.value = cell.value ?? '';
    input.classList.toggle('flagged', cell.ink && cell.value === null);
  });
  const headerStatus = element('header-status');
  const missing = ['round', 'table'].filter((key) => !element(key).value).map((key) => key === 'round' ? '局次' : '桌号');
  headerStatus.hidden = !missing.length;
  if (missing.length) message(headerStatus, `${missing.join('、')}未读出。`, 'error');
  if (competitionMode) {
    setTableConflict(Number(header?.table?.value));
    applyCompetitionSeats();
    updateCompetitionHeader(scan);
  }
  for (const [index, row] of scan.hands.entries()) {
    row.forEach((cell, seat) => { scoreInputs[scan.handNumbers[index] - 1][seat].value = cell.value === null ? '' : signed(cell.value); });
  }
  scan.cumulative.forEach((row, index) => row.forEach((cell, seat) => {
    cumulativeInputs[scan.handNumbers[index] - 1][seat].value = cell.value === null ? '' : signed(cell.value);
  }));
  scan.penalties?.forEach((row, index) => row.forEach((cell, seat) => {
    const input = penaltyInputs[index][seat];
    input.value = cell.value === null ? '' : String(Math.abs(cell.value));
    if (cell.ink && cell.value === null) unreadDraftPenalties.add(input.id);
  }));
  scan.totals.forEach((cell, seat) => { paperTotals[seat].value = cell.value === null ? '' : signed(cell.value); });
  element('result-title').textContent = scan.provider && scan.elapsed != null
    ? `${methodNames[scan.provider]} · ${scan.elapsed.toFixed(1)} 秒 · 待复核` : '扫描完成 · 待复核';
  element('compare-methods').hidden = competitionMode || !comparison;
  updateChecks();
  show('review');
  persistDraft();
  openTableConfirmation();
}

function openRecord(record) {
  clearResult();
  editingRecord = record;
  const handNumbers = record.handNumbers ?? record.hands.map((row, index) => index + 1);
  handOptions.forEach((input, index) => { input.checked = handNumbers.includes(index + 1); });
  element('round').value = record.round;
  element('table').value = record.table;
  element('round').readOnly = true;
  element('table').readOnly = true;
  element('new-entry').hidden = false;
  element('result-title').textContent = `更正第 ${record.round} 局 · 第 ${record.table} 桌`;
  element('save-result').textContent = '确认更正并更新排名';
  record.players.forEach((player, index) => {
    element(`code-${index}`).value = player.code;
    element(`name-${index}`).value = player.name;
    paperTotals[index].value = signed(record.paperTotals[index]);
    for (const [hand, row] of record.hands.entries()) scoreInputs[handNumbers[hand] - 1][index].value = signed(row[index]);
    record.cumulative?.forEach((row, hand) => {
      cumulativeInputs[handNumbers[hand] - 1][index].value = row[index] == null ? '' : signed(row[index]);
    });
    record.penalties?.forEach((row, slot) => { penaltyInputs[slot][index].value = row[index] ?? ''; });
  });
  updateChecks();
  show('review');
}

async function requestJson(url, options) {
  const response = await fetch(url, options);
  const json = await response.json().catch(error => {
    if (response.ok) throw error;
    return {};
  });
  if (!response.ok) {
    const error = new Error(json.error || '无法访问本地服务，请检查连接。');
    error.status = response.status;
    error.code = json.code;
    error.current = json.current;
    const retryAfter = response.headers.get('Retry-After');
    if (retryAfter && /^\d{1,3}$/.test(retryAfter)) error.retryAfter = Math.min(60, Number(retryAfter));
    throw error;
  }
  return json;
}

function rankingPlayerLabel(player) {
  return player.name || player.code || '待关联选手';
}

function renderTableRanks(records) {
  const select = element('rank-table');
  const byTable = new Map(records.map(record => [`${record.round}:${record.table}`, record]));
  element('table-rank-card').hidden = !records.length;
  select.replaceChildren(...Array.from(byTable, ([key, record]) => {
    const option = node('option', `第 ${record.round} 局 · 第 ${record.table} 桌`);
    option.value = key;
    return option;
  }));
  if (byTable.has(selectedRankTable)) select.value = selectedRankTable;
  function renderSelected() {
    selectedRankTable = select.value;
    const players = byTable.get(select.value)?.players ?? [];
    element('table-rank-rows').replaceChildren(...[...players].sort((first, second) => first.rank - second.rank).map(player => {
      const row = node('tr');
      for (const value of [player.rank, rankingPlayerLabel(player), signed(player.adjustedTotal), player.points]) row.append(node('td', value));
      return row;
    }));
  }
  select.onchange = renderSelected;
  renderSelected();
}

async function refreshRanks() {
  clearTimeout(rankTimer);
  const generation = ++pendingRanks;
  const status = element('ranking-status');
  const controller = new AbortController();
  const deadline = setTimeout(() => controller.abort(), 8000);
  try {
    const query = rankVersion === null ? '' : `?since=${encodeURIComponent(rankVersion)}`;
    const response = await requestJson(`/api/standings${query}`, {signal: controller.signal});
    if (generation !== pendingRanks) return;
    if (response.unchanged) {
      message(status, '自动更新中');
      return;
    }
    const {ranking, records} = response;
    renderTableRanks(records);
    const linked = ranking.filter(player => player.code);
    roster = new Map(linked.map((player) => [player.code, player.name]));
    element('roster').replaceChildren(...linked.map((player) => {
      const option = node('option', player.name);
      option.value = player.code;
      return option;
    }));
    const values = [['录入桌数', records.length], ['已关联选手', linked.length], ['已录入局次', new Set(records.map((record) => record.round)).size]];
    element('metrics').replaceChildren(...values.map(([label, value]) => {
      const metric = node('div', undefined, 'metric');
      metric.append(node('span', label), node('strong', value));
      return metric;
    }));
    const rows = ranking.map((player) => {
      const row = document.createElement('tr');
      for (const column of [player.rank, rankingPlayerLabel(player), player.games, player.net, signed(player.adjustedTotal)]) row.append(node('td', column));
      return row;
    });
    if (!rows.length) {
      const row = document.createElement('tr');
      const cell = node('td', '确认第一桌成绩后，这里会显示排名。', 'empty');
      cell.colSpan = 5;
      row.append(cell);
      rows.push(row);
    }
    element('rank-rows').replaceChildren(...rows);
    element('records').replaceChildren(...records.map((record) => {
      const group = node('div', undefined, 'record');
      const info = document.createElement('div');
      info.append(node('strong', `第 ${record.round} 局 · 第 ${record.table} 桌`),
        node('small', `${record.players.map((player) => player.code ? (player.name || player.code) : `${player.seat}待关联`).join(' / ')} · 版本 ${record.revision}`));
      const button = node('button', '更正', 'button secondary');
      button.type = 'button';
      button.setAttribute('aria-label', `更正第 ${record.round} 局第 ${record.table} 桌`);
      button.addEventListener('click', () => openRecord(record));
      group.append(info, button);
      return group;
    }));
    if (!records.length) element('records').append(node('p', '暂无录入记录。', 'empty'));
    rankVersion = response.version ?? null;
    message(status, '自动更新中');
  } catch (error) {
    if (generation === pendingRanks) message(status, '排名未同步，请检查连接；恢复后将自动更新。', 'error');
  } finally {
    clearTimeout(deadline);
    if (generation === pendingRanks && page === 'ranking' && !document.hidden) rankTimer = setTimeout(refreshRanks, 3000);
  }
}

form.addEventListener('input', (event) => {
  const input = event.target;
  if (input.id !== 'confirmed') element('confirmed').checked = false;
  if (/^(hand|cumulative|paper|penalty)-/.test(input.id)) input.dataset.touched = 'yes';
  if (input.id.startsWith('penalty-')) element('penalties-reviewed').checked = false;
  if (/^(round|table|code-\d)$/.test(input.id)) input.classList.remove('flagged');
  if (input.id === 'round' || input.id === 'table') element('header-status').hidden = true;
  message(element('save-status'), '');
  updateChecks();
  persistDraft();
});

function confirmReplacement(current, incomingTotals, changed) {
  const dialog = element('replace-dialog');
  const title = `第 ${current.round} 局 · 第 ${current.table} 桌已有成绩`;
  const notice = changed ? `这桌刚被更新为第 ${current.revision} 版，请重新核对后再决定是否替换。` : '替换后按本次成绩重新排名，不会重复计分。';
  const rows = [['旧成绩', current.adjustedTotals], ['本次', incomingTotals]];
  if (typeof dialog.showModal !== 'function') {
    const comparison = rows.map(([label, totals]) => `${label}：${totals.map((value, index) => seats[index] + signed(value)).join('、')}`).join('\n');
    return window.confirm(`${title}\n${notice}\n${comparison}\n确定替换旧成绩？`);
  }
  element('replace-title').textContent = title;
  element('replace-notice').textContent = notice;
  element('replace-scores').replaceChildren(...rows.map(([label, totals]) => {
    const row = node('tr');
    const heading = node('th', label);
    heading.scope = 'row';
    row.append(heading, ...totals.map(value => node('td', signed(value))));
    return row;
  }));
  dialog.returnValue = 'cancel';
  dialog.showModal();
  return new Promise(resolve => dialog.addEventListener('close', () => resolve(dialog.returnValue === 'replace'), {once: true}));
}

async function saveLocalScore(payload, incomingTotals) {
  let current = editingRecord && {...editingRecord, adjustedTotals: editingRecord.players.map(player => player.adjustedTotal ?? player.total)};
  let changed = false;
  for (;;) {
    if (current && !await confirmReplacement(current, incomingTotals, changed)) return null;
    try {
      return await requestJson('/api/results', {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({...payload, revision: current?.revision ?? null})});
    } catch (error) {
      const latest = error.current;
      if (error.status !== 409 || error.code !== 'existing_score' || latest?.round !== payload.round || latest.table !== payload.table ||
          !Number.isSafeInteger(latest.revision) || latest.revision <= (current?.revision ?? 0)) throw error;
      changed = Boolean(current);
      current = latest;
    }
  }
}

async function sendCompetitionScore(payload) {
  payload.seat_revision = competitionSession.seat_revision;
  const fingerprint = JSON.stringify(payload);
  if (pendingSubmission?.fingerprint !== fingerprint) {
    pendingSubmission = {fingerprint, requestId: crypto.randomUUID(), correction: false};
  }
  persistDraft();
  const submit = async () => {
    const controller = new AbortController();
    const deadline = setTimeout(() => controller.abort(), receiptDeadline);
    try {
      const receipt = await requestJson('/api/submit/results', {method: 'POST', credentials: 'omit',
        headers: competitionHeaders('application/json'), signal: controller.signal, body: JSON.stringify({...payload,
          request_id: pendingSubmission.requestId, accept_correction: pendingSubmission.correction})});
      if (!Number.isSafeInteger(receipt?.receipt) || receipt.receipt < 1 || receipt.round !== payload.round ||
          receipt.table !== payload.table) throw new Error('回执无效。');
      return receipt;
    } catch (error) {
      if (error.status && error.status < 500 && !controller.signal.aborted) throw error;
      throw new Error('未收到回执，成绩可能已送达。草稿仍保留；保持分数不变，恢复网络后可重试，不会重复录入。');
    } finally {
      clearTimeout(deadline);
    }
  };
  try {
    return await submit();
  } catch (error) {
    if (error.code !== 'correction_required') throw error;
    if (!window.confirm(`${error.message}\n不会覆盖已有正式成绩，须由管理员重新审核。`)) return null;
    pendingSubmission.correction = true;
    persistDraft();
    return submit();
  }
}

function showReceipt(receipt) {
  const notice = element('competition-receipt');
  notice.hidden = false;
  message(notice, `第 ${receipt.round} 轮 · ${receipt.table} 桌：已收到，回执 ${receipt.receipt}。正式成绩须由管理员审核。`, 'success');
}

form.addEventListener('submit', async (event) => {
  event.preventDefault();
  if (saving) return;
  if (tableConflict && !tableConflict.confirmed) {
    openTableConfirmation();
    return;
  }
  const status = element('save-status');
  revealIncomplete = true;
  const check = updateChecks();
  if (!check.handNumbers.length) {
    message(status, '请至少确认一副成绩。', 'error');
    element('hand-selection').open = true;
    handOptions[0].focus();
    return;
  }
  if (competitionMode && check.handNumbers.at(-1) > (competitionSession.hands_per_round ?? handOptions.length)) {
    message(status, `实打副号超过本局计划的 ${competitionSession.hands_per_round} 副，请核对纸表和赛事设置。`, 'error');
    element('hand-selection').open = true;
    return;
  }
  if (check.details.length) {
    message(status, '还有分数需要核对，已跳到具体错误列表。', 'error');
    gotoIssues();
    return;
  }
  if (!element('confirmed').checked) {
    message(status, '请对照原表复核，并勾选确认。', 'error');
    element('confirmed').focus();
    return;
  }
  if (!element('penalties-reviewed').checked) {
    message(status, '请核对判罚区，再勾选确认。', 'error');
    element('penalties-reviewed').focus();
    return;
  }
  const payload = {confirmed: true, revision: editingRecord?.revision ?? null, round: valueOf(element('round')), table: valueOf(element('table')),
    hands: check.hands, handNumbers: check.handNumbers, cumulative: check.cumulative, paperTotals: check.paper, penaltiesReviewed: true,
    penalties: check.penalties.map((row) => row.map((value) => value === null ? null : value / 100))};
  if (!competitionMode) payload.players = seats.map((seat, index) =>
    ({code: element(`code-${index}`).value, name: element(`name-${index}`).value}));
  saving = true;
  element('save-result').disabled = true;
  if (competitionMode) element('competition-table').disabled = true;
  try {
    if (competitionMode) {
      const receipt = await sendCompetitionScore(payload);
      if (!receipt) return;
      discardDraft();
      clearResult();
      showReceipt(receipt);
      show('scan');
    } else {
      const saved = await saveLocalScore(payload, check.adjusted.map(value => value / 100));
      if (!saved) {
        message(status, '已取消录入。旧成绩未变，本次填写仍保留。');
        return;
      }
      selectedRankTable = `${saved.round}:${saved.table}`;
      clearResult();
      show('ranking');
    }
  } catch (error) {
    message(status, error.message, 'error');
  } finally {
    saving = false;
    element('save-result').disabled = false;
    if (competitionMode) element('competition-table').disabled = false;
  }
});

function setCaptureBusy(busy) {
  for (const id of ['take-photo', 'start-camera', 'choose-file', 'ocr-methods']) element(id).disabled = busy;
}

function stopCamera() {
  acquisition += 1;
  setCaptureBusy(false);
  clearTimeout(cameraTimer);
  clearTimeout(retryTimer);
  retryPhoto = null;
  cornerPhoto = null;
  if ((scanAbort || pendingPhoto) && !competitionMode) message(cameraStatus, '请拍全表格四角、局次和桌号。');
  scanAbort?.abort();
  scanAbort = null;
  if (stream) stream.getTracks().forEach((track) => track.stop());
  stream = null;
  document.body.classList.remove('scanning');
  video.srcObject = null;
  video.hidden = true;
  frame.hidden = true;
  frame.width = 1;
  frame.height = 1;
  element('capture-badge').hidden = true;
  pendingPhoto = null;
  if (photoPreview.hasAttribute('src')) URL.revokeObjectURL(photoPreview.src);
  photoPreview.removeAttribute('src');
  photoPreview.hidden = true;
  element('viewfinder').hidden = true;
  element('confirm-photo').hidden = true;
  element('retake-photo').hidden = true;
  element('stop-camera').hidden = true;
  element('retry-scan').hidden = true;
  element('retry-scan').disabled = false;
  element('mark-corners').hidden = true;
}

async function sendScan(blob, controller, corners = null, start = performance.now()) {
  const deadline = setTimeout(() => controller.abort(), competitionMode ? scanDeadline : 120000);
  let elapsedTimer;
  try {
    const options = {method: 'POST', body: blob, signal: controller.signal};
    if (competitionMode) {
      const result = await requestJson('/api/submit/scan', {...options, credentials: 'omit', headers: competitionHeaders(blob.type)});
      result.elapsed = (performance.now() - start) / 1000;
      return result;
    }
    const provider = fy3Only ? 'score-digits' : document.querySelector('input[name="ocr-method"]:checked').value;
    const updateTime = () => {
      if (controller.signal.aborted || controller !== scanAbort) return;
      const seconds = Math.floor((performance.now() - start) / 1000);
      message(cameraStatus, `${methodNames[provider]} 正在读表${seconds ? ' · 已用 ' + seconds + ' 秒' : '…'}`);
    };
    updateTime();
    elapsedTimer = setInterval(updateTime, 1000);
    const query = new URLSearchParams({provider});
    if (corners) query.set('corners', JSON.stringify(corners));
    if (!fy3Only && (comparison?.blob !== blob || JSON.stringify(comparison.corners) !== JSON.stringify(corners))) {
      comparison = {blob, corners, runs: {}};
    }
    const group = comparison;
    renderComparison();
    const result = await requestJson(`/api/scan?${query}`, {...options, headers: {'Content-Type': blob.type}});
    result.elapsed = (performance.now() - start) / 1000;
    if (group && !controller.signal.aborted && comparison === group) {
      const {elapsed, hands, cumulative, totals, handNumbers} = result;
      group.runs[provider] = {elapsed, hands, cumulative, totals, handNumbers};
      renderComparison();
    }
    return result;
  } catch (error) {
    if (controller.signal.aborted) {
      const timeout = new Error('识别等待超时。');
      timeout.name = 'TimeoutError';
      throw timeout;
    }
    throw error;
  } finally {
    clearInterval(elapsedTimer);
    clearTimeout(deadline);
  }
}

function renderComparison() {
  element('compare-photo').hidden = !comparison;
  const methods = Object.keys(methodNames).filter(id => comparison?.runs[id]);
  element('ocr-comparison').hidden = !methods.length;
  if (!methods.length) return;
  const table = node('table');
  const head = table.createTHead().insertRow();
  for (const title of ['分数格', ...methods.map(id => methodNames[id])]) head.append(node('th', title));
  const body = table.createTBody();
  const runs = methods.map(id => comparison.runs[id]);
  let differences = 0;
  function add(label, values) {
    const row = body.insertRow();
    row.append(node('th', label));
    if (new Set(values).size > 1) { differences++; row.className = 'diff'; }
    values.forEach(v => row.append(node('td', v == null ? '—' : signed(v))));
  }
  const numbers = [...new Set(runs.flatMap(run => run.handNumbers))].sort((a,b) => a-b);
  for (const n of numbers) {
    for (const [index, seat] of seats.entries()) {
      for (const [key, label] of [['hands', '副分'], ['cumulative', '累计']]) {
        add(`第${n}副 ${seat} ${label}`, runs.map(run => run[key][run.handNumbers.indexOf(n)]?.[index]?.value ?? null));
      }
    }
  }
  seats.forEach((seat, i) => add(`${seat} 总分`, runs.map(run => run.totals[i].value)));
  element('comparison-scores').replaceChildren(table);
  element('comparison-summary').textContent = methods.map(id => `${methodNames[id]} ${comparison.runs[id].elapsed.toFixed(1)} 秒`).join(' · ') +
    (methods.length > 1 ? `。共 ${differences} 格读数不同，请对照纸表。` : '。再选一种方式识别同一张照片即可逐格对比。');
}

function describeMethod() {
  const method = document.querySelector('input[name="ocr-method"]:checked');
  const text = method.disabled ? '此模型暂不可用，请切换其他模型。' : method.value === 'score-digits'
    ? 'FY3 试用版在本机识别一至三位整数，不消耗 GPT 额度。请核对读数，判罚需手填。'
    : '经电脑登录的 ChatGPT 账号读表，使用该账号的 Codex 额度。';
  element('provider-status').textContent = text;
}

async function initMethods() {
  element('ocr-methods').addEventListener('change', describeMethod);
  try {
    const available = await requestJson('/api/scan/providers');
    fy3Only = available['score-digits'] && Object.keys(available).length === 1;
    if (fy3Only) {
      element('scan-title').textContent = 'FY3 · 扫描计分表';
      element('digit-warning').textContent = 'FY3 读出的分数有多处疑点，请对照纸表逐格核对，或用清晰原图重试。';
      return;
    }
    for (const input of document.querySelectorAll('input[name="ocr-method"]')) {
      input.disabled = !available[input.value];
    }
    describeMethod();
  } catch {
    element('provider-status').textContent = '暂时无法连接 DEMO，请刷新重试。';
  }
  element('ocr-methods').hidden = false;
}

function offerCornerSelection(blob, retainPhoto, error, compareOnly = false) {
  if (competitionMode || error.code !== 'grid_not_found') return;
  cornerPhoto = {blob, retainPhoto, compareOnly};
  element('mark-corners').hidden = false;
  message(cameraStatus, `${error.message}也可以点「手动定位」。`, 'error');
}

function drawCornerSelection() {
  const canvas = element('corner-photo');
  const ctx = canvas.getContext('2d');
  const size = Math.max(10, Math.min(canvas.width, canvas.height) * .026);
  ctx.drawImage(cornerImage, 0, 0, canvas.width, canvas.height);
  ctx.strokeStyle = '#ffdb69';
  ctx.lineWidth = Math.max(2, size / 5);
  const marked = cornerPoints.map(([x, y]) => [x * canvas.width, y * canvas.height]);
  if (marked.length) {
    ctx.beginPath();
    ctx.moveTo(...marked[0]);
    for (const point of marked.slice(1)) ctx.lineTo(...point);
    if (marked.length === 4) ctx.closePath();
    ctx.stroke();
  }
  ctx.fillStyle = '#ffdb69';
  for (const [x, y] of marked) {
    ctx.beginPath();
    ctx.arc(x, y, size / 2, 0, Math.PI * 2);
    ctx.fill();
  }
  const next = ['左上', '右上', '右下', '左下'][marked.length];
  element('corner-step').textContent = next ? `请点${next}角` : '四个角已标记，可重新识别。';
  element('scan-corners').disabled = marked.length !== 4;
}

async function openCornerSelection() {
  const photo = cornerPhoto;
  if (!photo) return;
  stopCamera();
  const generation = acquisition;
  const url = URL.createObjectURL(photo.blob);
  const image = new Image();
  try {
    image.src = url;
    await image.decode();
    if (generation !== acquisition || page !== 'scan') return;
    cornerPhoto = photo;
    cornerImage = image;
    cornerPoints = [];
    const canvas = element('corner-photo');
    const scale = Math.min(1, 1000 / Math.max(image.naturalWidth, image.naturalHeight));
    canvas.width = Math.round(image.naturalWidth * scale);
    canvas.height = Math.round(image.naturalHeight * scale);
    drawCornerSelection();
    element('mark-corners').hidden = false;
    element('mark-corners-dialog').showModal();
  } catch {
    if (generation === acquisition) message(cameraStatus, '无法打开这张照片，请重新选择。', 'error');
  } finally {
    URL.revokeObjectURL(url);
  }
}

function recoverScan(blob, retainPhoto, error, corners = null, compareOnly = false) {
  const retryable = !error.status || error.status === 429 || error.status >= 500;
  if (!retryable) {
    message(cameraStatus, error.message, 'error');
    offerCornerSelection(blob, retainPhoto, error, compareOnly);
    return;
  }
  retryPhoto = {blob, retainPhoto, corners, compareOnly};
  const button = element('retry-scan');
  const seconds = error.status === 429 ? error.retryAfter ?? 2 : 0;
  button.hidden = false;
  button.disabled = seconds > 0;
  if (seconds) retryTimer = setTimeout(() => { button.disabled = false; }, seconds * 1000);
  const reason = error.status || error.name === 'TimeoutError' ? error.message : '未能连接识别服务。';
  const wait = seconds ? `请等 ${seconds} 秒再重试，` : '可直接重试，';
  message(cameraStatus, `${reason}照片已暂存在当前页面，${wait}也可以手动录分。`, 'error');
}

async function scanStill(blob, retainPhoto = false, corners = null, compareOnly = false) {
  const start = performance.now();
  stopCamera();
  const generation = acquisition;
  setCaptureBusy(true);
  message(cameraStatus, '正在识别……');
  scanAbort = new AbortController();
  try {
    const result = await sendScan(blob, scanAbort, corners, start);
    if (generation === acquisition) {
      if (compareOnly) message(cameraStatus, '对比读数已更新，复核页原有成绩保持不变。');
      else proposeResult(result, retainPhoto ? blob : null);
    }
  } catch (error) {
    if (generation === acquisition) recoverScan(blob, retainPhoto, error, corners, compareOnly);
  } finally {
    if (generation === acquisition) {
      scanAbort = null;
      setCaptureBusy(false);
    }
  }
}

async function preparePhoto(file) {
  const extension = file.name.split('.').pop().toLowerCase();
  const type = file.type === 'application/octet-stream' || !file.type ? uploadPhotoTypes.get(extension) : file.type;
  const heif = /^image\/(heic|heif)(-sequence)?$/.test(type);
  if (!heif && !['image/jpeg', 'image/png', 'image/webp'].includes(type)) {
    throw new Error('请选择 JPG、PNG、WebP 或 HEIC/HEIF 照片。');
  }
  if (!file.size) throw new Error('这张照片为空，请另选照片。');
  if (file.size > maximumLocalPhotoBytes) {
    throw new Error('原始照片超过 30 MiB。请直接拍照、改用较小的图片，或手动录分。');
  }
  const input = type === file.type ? file : file.slice(0, file.size, type);
  // 服务端最长边为 1920 像素。大图先在手机缩放，减少上传等待。
  const local = competitionMode || document.querySelector('input[name="ocr-method"]:checked').value === 'score-digits';
  if (!heif && input.size <= (local ? 900 * 1024 : maximumPhotoBytes)) return input;
  const url = URL.createObjectURL(input);
  try {
    const image = new Image();
    image.src = url;
    try {
      await image.decode();
    } catch {
      throw new Error(heif ? '此浏览器无法读取这张 HEIC/HEIF 照片。请直接在本页拍照、改用 JPG，或手动录分。' :
        '无法读取这张照片。请换一张照片、直接拍照，或手动录分。');
    }
    const scale = Math.min(1, (local ? 1920 : 3600) / Math.max(image.naturalWidth, image.naturalHeight));
    if (!heif && scale === 1 && input.size <= maximumPhotoBytes) return input;
    const resized = document.createElement('canvas');
    resized.width = Math.max(1, Math.round(image.naturalWidth * scale));
    resized.height = Math.max(1, Math.round(image.naturalHeight * scale));
    const painter = resized.getContext('2d', {alpha: false});
    if (!painter) throw new Error('设备无法处理这张照片。请另选照片或手动录分。');
    painter.fillStyle = '#fff';
    painter.fillRect(0, 0, resized.width, resized.height);
    painter.drawImage(image, 0, 0, resized.width, resized.height);
    for (const quality of [.92, .82, .72]) {
      const converted = await new Promise(resolve => resized.toBlob(resolve, 'image/jpeg', quality));
      if (converted?.type === 'image/jpeg' && converted.size && converted.size <= maximumPhotoBytes) return converted;
    }
    throw new Error('照片太大，无法压缩到 5 MiB。请直接拍照、改用较小的图片，或手动录分。');
  } finally {
    URL.revokeObjectURL(url);
  }
}

async function scanFile(file, confirmFirst = false) {
  stopCamera();
  const generation = acquisition;
  setCaptureBusy(true);
  message(cameraStatus, '正在读取照片……');
  let photo;
  try {
    photo = await preparePhoto(file);
    if (generation !== acquisition) return;
    if (confirmFirst) {
      photoPreview.src = URL.createObjectURL(photo);
      await photoPreview.decode();
      if (generation !== acquisition) return;
      pendingPhoto = photo;
      document.body.classList.add('scanning');
      element('viewfinder').hidden = false;
      photoPreview.hidden = false;
      element('stop-camera').textContent = '取消';
      for (const id of ['stop-camera', 'confirm-photo', 'retake-photo']) element(id).hidden = false;
      message(cameraStatus, '检查四角和笔迹，确认后开始读分。');
      return;
    }
  } catch (error) {
    if (generation === acquisition) {
      stopCamera();
      message(cameraStatus, error.name === 'EncodingError' ? '无法显示照片，请重拍或改用 JPG。' : error.message, 'error');
    }
    return;
  }
  if (generation === acquisition) await scanStill(photo, keepPhoto.checked);
}

function captureFrame() {
  const scale = Math.min(1, 1920 / Math.max(video.videoWidth, video.videoHeight));
  frame.width = Math.round(video.videoWidth * scale);
  frame.height = Math.round(video.videoHeight * scale);
  frame.getContext('2d').drawImage(video, 0, 0, frame.width, frame.height);
  return new Promise((resolve) => frame.toBlob(resolve, 'image/jpeg', .92));
}

function frameStats(previous) {
  sampleContext.drawImage(video, 0, 0, sampler.width, sampler.height);
  const pixels = sampleContext.getImageData(0, 0, sampler.width, sampler.height).data;
  const gray = new Uint8Array(sampler.width * sampler.height);
  for (let index = 0; index < gray.length; index += 1) {
    const offset = index * 4;
    gray[index] = (pixels[offset] * 2 + pixels[offset + 1] * 5 + pixels[offset + 2]) / 8;
  }
  let edges = 0;
  let motion = 0;
  let light = 0;
  for (let row = 1; row < sampler.height; row += 1) {
    for (let col = 1; col < sampler.width; col += 1) {
      const index = row * sampler.width + col;
      const value = gray[index];
      light += value;
      edges += Math.abs(value - gray[index - 1]) + Math.abs(value - gray[index - sampler.width]);
      if (previous) motion += Math.abs(value - previous[index]);
    }
  }
  return {gray, light: light / gray.length, edges: edges / gray.length, motion: previous ? motion / gray.length : Infinity};
}

async function cameraLoop(generation, previous = null) {
  if (generation !== acquisition || !stream) return;
  let delay = 180;
  let current = null;
  if (video.readyState >= 2 && video.videoWidth) {
    const stats = frameStats(previous);
    current = stats.gray;
    if (stats.light < 42) message(cameraStatus, '画面太暗：把灯挪到纸表侧面，别让手机挡在灯和纸之间。');
    else if (stats.edges < 2.4 || stats.motion > 7.5) message(cameraStatus, '请靠近计分表并稳住手机，让相机对焦。');
    else {
      const start = performance.now();
      const blob = await captureFrame();
      if (generation !== acquisition) return;
      if (blob) {
        const retainPhoto = keepPhoto.checked;
        frame.hidden = false;
        const badge = element('capture-badge');
        badge.textContent = '已抓拍 · 正在读分';
        badge.hidden = false;
        message(cameraStatus, '正在识别……');
        scanAbort = new AbortController();
        try {
          const result = await sendScan(blob, scanAbort, null, start);
          if (generation === acquisition) proposeResult(result, retainPhoto ? blob : null);
          return;
        } catch (error) {
          if (generation !== acquisition) return;
          frame.hidden = true;
          element('capture-badge').hidden = true;
          message(cameraStatus, error.message, 'error');
          if (error.status !== 422) {
            stopCamera();
            recoverScan(blob, retainPhoto, error);
            return;
          }
          offerCornerSelection(blob, retainPhoto, error);
          delay = 420;
          current = null;
        }
      }
    }
  }
  if (generation === acquisition) cameraTimer = setTimeout(() => cameraLoop(generation, current), delay);
}

async function startCamera() {
  stopCamera();
  const generation = acquisition;
  if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
    message(cameraStatus, '此地址无法使用摄像头。手机请用受信任的 HTTPS，电脑可用 localhost；仍可导入图片。', 'error');
    return;
  }
  setCaptureBusy(true);
  message(cameraStatus, '正在等待相机授权……');
  try {
    const camera = await navigator.mediaDevices.getUserMedia({audio: false, video: {
      facingMode: {ideal: 'environment'}, width: {ideal: 1920}, height: {ideal: 1080}
    }});
    if (generation !== acquisition) {
      camera.getTracks().forEach((track) => track.stop());
      return;
    }
    stream = camera;
    document.body.classList.add('scanning');
    video.srcObject = camera;
    video.hidden = false;
    element('viewfinder').hidden = false;
    element('stop-camera').textContent = '关闭摄像头';
    element('stop-camera').hidden = false;
    await video.play();
    if (generation !== acquisition) return;
    message(cameraStatus, '四角和右上角的局次、桌号都入镜，稳住就会自动抓拍。');
    cameraLoop(generation);
  } catch (error) {
    if (generation !== acquisition) return;
    stopCamera();
    message(cameraStatus, error.name === 'NotAllowedError' ? '相机权限未开启，请在浏览器里允许后重试。' : '没有可用的摄像头，可识别已有图片或手动录分。', 'error');
  }
}

element('start-camera').addEventListener('click', startCamera);
for (const id of ['take-photo', 'retake-photo']) {
  element(id).addEventListener('click', () => element('photo-file').click());
}
element('photo-file').addEventListener('change', event => {
  const file = event.target.files[0];
  event.target.value = '';
  if (file) void scanFile(file, true);
});
element('confirm-photo').addEventListener('click', () => {
  if (pendingPhoto) void scanStill(pendingPhoto, keepPhoto.checked);
});
element('compare-methods').addEventListener('click', () => { show('scan'); element('ocr-methods').scrollIntoView(); });
element('compare-photo').addEventListener('click', () => {
  if (comparison) void scanStill(comparison.blob, false, comparison.corners, true);
});
element('rescan').addEventListener('click', () => { show('scan'); startCamera(); });
element('stop-camera').addEventListener('click', () => {
  stopCamera();
  message(cameraStatus, '请拍全表格四角、局次和桌号。');
});
window.addEventListener('pagehide', stopCamera);
element('choose-file').addEventListener('click', () => element('image-file').click());
element('retry-scan').addEventListener('click', () => {
  if (retryPhoto) void scanStill(retryPhoto.blob, retryPhoto.retainPhoto, retryPhoto.corners, retryPhoto.compareOnly);
});
element('mark-corners').addEventListener('click', () => void openCornerSelection());
element('mark-corners-dialog').addEventListener('close', () => {
  cornerImage = null;
  cornerPoints = [];
  element('corner-photo').width = 1;
});
element('corner-photo').addEventListener('click', (event) => {
  if (!cornerImage || cornerPoints.length === 4) return;
  const bounds = event.currentTarget.getBoundingClientRect();
  const x = Math.max(0, Math.min(1, (event.clientX - bounds.left) / bounds.width));
  const y = Math.max(0, Math.min(1, (event.clientY - bounds.top) / bounds.height));
  cornerPoints.push([Number(x.toFixed(5)), Number(y.toFixed(5))]);
  drawCornerSelection();
});
element('reset-corners').addEventListener('click', () => { cornerPoints = []; drawCornerSelection(); });
element('scan-corners').addEventListener('click', () => {
  if (!cornerPhoto || cornerPoints.length !== 4) return;
  const points = cornerPoints.slice();
  const photo = cornerPhoto;
  element('mark-corners-dialog').close();
  void scanStill(photo.blob, photo.retainPhoto, points, photo.compareOnly);
});
element('image-file').addEventListener('change', (event) => {
  const file = event.target.files[0];
  event.target.value = '';
  if (!file) return;
  void scanFile(file);
});

for (const tab of document.querySelectorAll('[data-page]')) tab.addEventListener('click', () => show(tab.dataset.page));
element('manual-entry').addEventListener('click', () => {
  if (competitionMode && hasScoreDraft() && !window.confirm('重新手填会清除未提交的草稿。确定继续？')) return;
  if (competitionMode) discardDraft();
  clearResult();
  show('review');
});
element('new-entry').addEventListener('click', clearResult);
element('go-errors').addEventListener('click', gotoIssues);
element('toggle-errors').addEventListener('click', () => {
  showAllIssues = !showAllIssues;
  renderIssues(reviewIssues, true);
});
element('refresh-ranks').addEventListener('click', refreshRanks);
clearResult();
if (competitionMode) {
  window.addEventListener('hashchange', () => {
    if (location.hash.slice(1) !== competitionToken) location.reload();
  });
  initCompetition();
} else {
  void initMethods();
  const resumeRanks = () => {
    clearTimeout(rankTimer);
    if (page === 'ranking' && !document.hidden) refreshRanks();
  };
  document.addEventListener('visibilitychange', resumeRanks);
  window.addEventListener('online', resumeRanks);
  window.addEventListener('pageshow', resumeRanks);
  refreshRanks();
}
