const byId = (id) => document.getElementById(id);
const form = byId('process-form');
const demoButton = byId('demo-button');
const processButton = byId('process-button');
const downloadButton = byId('download-button');
const auditDownload = byId('audit-download');
const resultPanel = byId('result-panel');
const resultRows = byId('result-rows');
const resultDetail = byId('result-detail');
const selectedRows = [];
const state = { source: null, existing: null, action: null, resultJson: null };

const uploadFields = {
  source: {
    extensions: /\.(eml|pdf|png|jpe?g|tiff?|xlsx?|docx?)$/i,
    invalidMessage: '请选择 EML、PDF、JPG、PNG、TIFF、XLS/XLSX 或 DOC/DOCX 文件。',
  },
  existing: {
    extensions: /\.json$/i,
    invalidMessage: '请选择已有账单 JSON 文件。',
  },
};

const operations = new Map([
  ['CREATE', { label: '新增', className: 'operation-create' }],
  ['UPDATE', { label: '更新', className: 'operation-update' }],
  ['NO_CHANGE', { label: '无变更', className: '' }],
  ['PENDING_REVIEW', { label: '待复核', className: 'operation-review' }],
]);

const directions = new Map([['AR', '应收 · AR'], ['AP', '应付 · AP']]);

function element(tag, value, className = '') {
  const node = document.createElement(tag);
  node.textContent = value;
  if (className) node.className = className;
  return node;
}

function valueText(value, empty = '—') {
  if (typeof value === 'number' && Number.isFinite(value)) return String(value);
  if (typeof value === 'string' && value.trim()) return value;
  return empty;
}

function fileSize(bytes) {
  for (const [size, unit] of [[1024 ** 2, 'MB'], [1024, 'KB']]) {
    if (bytes >= size) return `${Number((bytes / size).toFixed(1))} ${unit}`;
  }
  return `${bytes} B`;
}

function showError(message = '') {
  const notice = byId('upload-error');
  notice.textContent = message;
  notice.hidden = !message;
}

function showUploadStatus(message = '') {
  const status = byId('upload-status');
  status.textContent = message;
  status.hidden = !message;
}

function updateSelection(kind, file) {
  state[kind] = file;
  byId(`${kind}-selected`).hidden = !file;
  byId(`${kind}-name`).textContent = file?.name ?? '';
  byId(`${kind}-size`).textContent = file ? fileSize(file.size) : '';
}

function showEmpty(title = '等待处理账单', description = '处理完成后会显示每项费用、账单操作和判断依据。') {
  byId('empty-title').textContent = title;
  byId('empty-description').textContent = description;
  byId('result-empty').hidden = false;
}

function setAuditDownload(auditId) {
  if (typeof auditId === 'string' && /^[A-Za-z0-9_-]{43}$/.test(auditId)) {
    auditDownload.href = `/api/audits/${encodeURIComponent(auditId)}`;
    auditDownload.hidden = false;
  } else {
    auditDownload.removeAttribute('href');
    auditDownload.hidden = true;
  }
}

function resetResults() {
  state.resultJson = null;
  selectedRows.length = 0;
  resultRows.replaceChildren();
  resultDetail.hidden = true;
  byId('result-count').hidden = true;
  byId('result-content').hidden = true;
  byId('result-loading').hidden = true;
  byId('result-announcement').textContent = '';
  downloadButton.hidden = true;
  setAuditDownload();
  showEmpty();
}

function chooseFile(kind, files) {
  if (!files.length) return;

  showError();
  showUploadStatus();
  resetResults();
  if (files.length !== 1 || !uploadFields[kind].extensions.test(files[0].name)) {
    updateSelection(kind, null);
    showError(files.length !== 1 ? '每个上传位置接收一个文件。' : uploadFields[kind].invalidMessage);
    return;
  }
  updateSelection(kind, files[0]);
}

function configurePicker(kind) {
  const input = byId(`${kind}-file`);
  const zone = byId(`${kind}-drop`);
  let dragDepth = 0;

  input.addEventListener('change', () => {
    chooseFile(kind, input.files);
    input.value = '';
  });

  byId(`${kind}-clear`).addEventListener('click', () => {
    updateSelection(kind, null);
    resetResults();
    showError();
    showUploadStatus();
    input.focus();
  });

  zone.addEventListener('dragenter', (event) => {
    event.preventDefault();
    if (state.action) return;
    dragDepth += 1;
    zone.classList.add('is-dragging');
  });

  zone.addEventListener('dragover', (event) => {
    event.preventDefault();
    event.dataTransfer.dropEffect = state.action ? 'none' : 'copy';
  });

  zone.addEventListener('dragleave', () => {
    dragDepth = Math.max(0, dragDepth - 1);
    if (dragDepth === 0) zone.classList.remove('is-dragging');
  });

  zone.addEventListener('drop', (event) => {
    event.preventDefault();
    dragDepth = 0;
    zone.classList.remove('is-dragging');
    if (!state.action) chooseFile(kind, event.dataTransfer.files);
  });
}

function setAction(action) {
  state.action = action;
  for (const id of ['source-file', 'existing-file', 'source-clear', 'existing-clear']) {
    byId(id).disabled = Boolean(action);
  }
  processButton.disabled = Boolean(action);
  demoButton.disabled = Boolean(action);
  processButton.textContent = action === 'process' ? '正在处理…' : '处理账单';
  demoButton.textContent = action === 'demo' ? '正在载入…' : '载入演示文件';
  resultPanel.setAttribute('aria-busy', String(action === 'process'));
}

async function getDemoFile(url, filename, mimeType) {
  const response = await fetch(url);
  if (!response.ok) throw new Error('演示文件暂时无法读取。');
  return new File([await response.blob()], filename, { type: mimeType });
}

async function loadDemo() {
  if (state.action) return;
  showError();
  showUploadStatus();
  setAction('demo');
  try {
    const [source, existing] = await Promise.all([
      getDemoFile('/samples/amendment.eml', 'amendment.eml', 'message/rfc822'),
      getDemoFile('/samples/existing_bills.json', 'existing_bills.json', 'application/json'),
    ]);
    updateSelection('source', source);
    updateSelection('existing', existing);
    resetResults();
    showUploadStatus('已载入演示文件，可以开始处理。');
  } catch {
    showError('演示文件载入失败，请重试或上传本地文件。');
  } finally {
    setAction(null);
  }
}

function apiError(payload, status) {
  const detail = payload?.detail ?? payload?.error ?? payload?.message;
  if (Array.isArray(detail)) {
    const messages = detail.map((item) => valueText(item?.msg, '')).filter(Boolean);
    if (messages.length) return messages.join('；');
  }
  return valueText(detail, valueText(detail?.message, `处理失败（HTTP ${status}），请重试。`));
}

async function processBills(event) {
  event.preventDefault();
  if (state.action) return;
  if (!state.source) {
    showError('请先选择一个待处理文件。');
    byId('source-file').focus();
    return;
  }

  const body = new FormData();
  body.append('file', state.source);
  if (state.existing) body.append('existing_bills', state.existing);

  resetResults();
  showError();
  showUploadStatus();
  setAction('process');
  byId('result-empty').hidden = true;
  byId('result-loading').hidden = false;
  try {
    const response = await fetch('/api/process', { method: 'POST', body });
    setAuditDownload(response.headers.get('X-Freight-Audit-Id'));
    const raw = await response.text();
    let payload;
    try {
      payload = JSON.parse(raw);
    } catch {
      throw new Error(response.ok ? '服务返回了无法读取的账单数据。' : apiError(null, response.status));
    }
    if (!response.ok) throw new Error(apiError(payload, response.status));
    if (!Array.isArray(payload) || payload.some((entry) => !entry || typeof entry !== 'object' || Array.isArray(entry))) {
      throw new Error('服务返回了无法读取的账单数据。');
    }
    state.resultJson = raw;
    renderResults(payload, response.headers.get('X-Freight-Mode') === 'demo');
  } catch (error) {
    showError(error instanceof TypeError ? '连接服务失败，请检查服务是否正在运行。' : error.message);
    showEmpty('本次处理未完成', '请查看上传区的提示后重试。');
  } finally {
    byId('result-loading').hidden = true;
    setAction(null);
  }
}

function renderResults(records, isDemo) {
  const count = byId('result-count');
  count.textContent = `${isDemo ? '演示 · ' : ''}${records.length} 项费用`;
  count.hidden = false;
  downloadButton.hidden = false;
  const auditAnnouncement = auditDownload.hidden ? '' : '可以下载原文记录。';
  byId('result-announcement').textContent = `处理完成，共 ${records.length} 项费用。${auditAnnouncement}`;

  if (!records.length) {
    showEmpty('没有识别到费用', '可下载本次结果，或选择其他待处理文件。');
    return;
  }

  records.forEach((record, index) => {
    const documentInfo = record.document_info ?? {};
    const charge = record.charge_details ?? {};
    const financial = record.financial_attributes ?? {};
    const operation = operations.get(record.operation);
    const row = document.createElement('tr');
    const documentCell = document.createElement('td');
    const link = element('button', valueText(documentInfo.reference_no, '单据号待核对'), 'row-button document-reference');
    link.type = 'button';
    link.setAttribute('aria-controls', 'result-detail');
    const chargeItem = valueText(charge.charge_item, '未识别费用名称');
    link.setAttribute('aria-label', `查看第 ${index + 1} 项费用详情 ${chargeItem}`);
    link.addEventListener('click', () => selectRecord(index, record));
    documentCell.append(link);

    const amountCell = element('td', '', 'numeric');
    amountCell.append(element('span', valueText(charge.amount), 'amount-value'));
    if (valueText(charge.currency, '')) amountCell.append(element('span', charge.currency, 'currency-label'));

    const operationCell = document.createElement('td');
    operationCell.append(element('span', operation?.label ?? valueText(record.operation),
      `operation-badge ${operation?.className ?? ''}`));
    row.append(operationCell, documentCell, element('td', chargeItem, 'charge-name'), amountCell,
      element('td', directions.get(financial.posting_type) ?? valueText(financial.posting_type), 'direction-value'));
    selectedRows.push({ row, link });
    resultRows.append(row);
  });

  byId('result-content').hidden = false;
  selectRecord(0, records[0]);
}

function renderDetailFields(id, fields) {
  const list = byId(id);
  list.replaceChildren();
  for (const [name, key, value] of fields) {
    const pair = document.createElement('div');
    const term = element('dt', name);
    term.append(element('code', key));
    pair.append(term, element('dd', valueText(value)));
    list.append(pair);
  }
}

function selectRecord(index, record) {
  selectedRows.forEach(({ row, link }, rowIndex) => {
    const active = rowIndex === index;
    row.classList.toggle('is-selected', active);
    link.setAttribute('aria-pressed', String(active));
  });

  const documentInfo = record.document_info ?? {};
  const party = record.transaction_party ?? {};
  const charge = record.charge_details ?? {};
  const financial = record.financial_attributes ?? {};
  const notes = record.audit_trail?.ai_reasoning;
  const audit = byId('detail-audit');
  audit.replaceChildren();
  for (const note of Array.isArray(notes) ? notes : []) {
    if (typeof note === 'string' && note.trim()) audit.append(element('li', note));
  }

  const operation = operations.get(record.operation);
  const operationDetail = byId('detail-operation');
  operationDetail.textContent = operation ? `${operation.label} · ${record.operation}` : valueText(record.operation);
  operationDetail.className = `operation-badge ${operation?.className ?? ''}`;
  renderDetailFields('detail-document', [
    ['单据类型', 'document_type', documentInfo.document_type],
    ['单据号', 'reference_no', documentInfo.reference_no],
    ['单据日期', 'document_date', documentInfo.document_date],
  ]);
  renderDetailFields('detail-party', [
    ['签发方', 'issuer', party.issuer],
    ['接收方', 'recipient', party.recipient],
  ]);
  renderDetailFields('detail-charge', [
    ['费用名称', 'charge_item', charge.charge_item],
    ['金额', 'amount', charge.amount],
    ['币种', 'currency', charge.currency],
    ['付款方式', 'payment_term', charge.payment_term],
  ]);
  renderDetailFields('detail-financial', [
    ['记账主体', 'accounting_entity', financial.accounting_entity],
    ['应收应付', 'posting_type', directions.get(financial.posting_type) ?? financial.posting_type],
  ]);
  byId('audit-section').hidden = audit.childElementCount === 0;
  resultDetail.hidden = false;
}

function downloadResults() {
  if (state.resultJson === null) return;
  const url = URL.createObjectURL(new Blob([state.resultJson], { type: 'application/json;charset=utf-8' }));
  const link = document.createElement('a');
  link.href = url;
  link.download = 'result.json';
  document.body.append(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

for (const kind of Object.keys(uploadFields)) configurePicker(kind);
demoButton.addEventListener('click', loadDemo);
form.addEventListener('submit', processBills);
downloadButton.addEventListener('click', downloadResults);
