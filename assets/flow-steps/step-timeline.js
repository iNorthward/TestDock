/* 案例步骤视图与步骤报文。只处理通用结果结构，不含项目业务词。
 * 不读页面全局变量和元素 ID：请求函数由页面传入，返回节点由页面放置。样式见 step-timeline.css。 */
(function (root) {
  'use strict';
  const STATUS = {
    passed: {text: '通过', mark: '✓'},
    failed: {text: '失败', mark: '✕'},
    incomplete: {text: '未完成', mark: '!'},
    notrun: {text: '未执行', mark: '○'},
    skipped: {text: '已跳过', mark: '–'},
  };
  const NOT_RUN = '本步未执行';
  const NO_EVIDENCE = '这次运行没有留存步骤报文';

  /* ---------- 精确 JSON：数字原样保留，不经过浮点 ---------- */
  class ExactNumber {
    constructor(raw) { this.raw = raw; }
    toString() { return this.raw; }
    valueOf() { return Number(this.raw); }
  }
  const TOKEN = /"(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/g;
  function marker(text = '') {
    let value;
    do { value = 'exact-'+Math.random().toString(36).slice(2)+Math.random().toString(36).slice(2)+'-'; } while (text.includes(value));
    return value;
  }
  function parseExact(text) {
    const plain = JSON.parse(text);
    const prefix = marker(text);
    let found = false;
    const marked = text.replace(TOKEN, token => {
      if (token[0] === '"' || String(Number(token)) === token) return token;
      found = true;
      return '"'+prefix+token+'"';
    });
    if (!found) return plain;
    return JSON.parse(marked, (_key, value) =>
      typeof value === 'string' && value.startsWith(prefix) ? new ExactNumber(value.slice(prefix.length)) : value);
  }
  function formatExact(value, indent = 2) {
    if (value === undefined) return '';
    const prefix = marker();
    const text = JSON.stringify(value, (_key, item) => item instanceof ExactNumber ? prefix+item.raw : item, indent);
    return text.replace(new RegExp('"'+prefix+'([^"]*)"', 'g'), '$1');
  }
  /* 给只调用 response.json() 的现有代码（如 pollJob）使用。 */
  function exactFetch(fetcher) {
    return async (url, init) => {
      const response = await fetcher(url, init);
      return {ok: response.ok, status: response.status, json: async () => parseExact(await response.text())};
    };
  }
  async function request(fetcher, url, init = {}) {
    const response = await exactFetch(fetcher)(url, {cache: 'no-store', ...init});
    let payload = null;
    try { payload = await response.json(); } catch (_) { /* payload 为空即表示返回内容不可用 */ }
    return {status: response.status, ok: response.ok && payload?.ok === true, data: payload?.data, error: payload?.error};
  }
  async function getExact(fetcher, url, init) {
    const reply = await request(fetcher, url, init);
    if (!reply.ok) throw new Error(reply.error || '请求失败（HTTP '+reply.status+'）');
    return reply.data;
  }

  /* ---------- 状态 ---------- */
  function statusOf(item) {
    const ok = item?.ok, status = item?.status;
    if (item?.executed === false && ok !== false) return 'notrun';
    if (Object.hasOwn(STATUS, status ?? '')) {
      if (status === 'passed' && ok !== true) return 'failed';
      if (status !== 'passed' && ok === false) return 'failed';
      // 旧记录没有 executed 字段，按当时约定的说明文字识别。
      if (status === 'incomplete' && item.executed === undefined && typeof item.detail === 'string' && item.detail.includes(NOT_RUN)) return 'notrun';
      return status;
    }
    return ok === true ? 'passed' : ok === false ? 'failed' : 'incomplete';
  }
  const statusText = item => STATUS[statusOf(item)].text;
  function duration(value) {
    if (value === null || value === undefined || value === '') return '';
    const ms = Number(value);
    if (!Number.isFinite(ms) || ms < 0) return '';
    if (ms < 1000) return Math.round(ms)+' 毫秒';
    if (ms < 59950) return (ms/1000).toFixed(1)+' 秒';
    const seconds = Math.round(ms/1000);
    return Math.floor(seconds/60)+' 分 '+seconds%60+' 秒';
  }
  const describe = value => typeof value === 'string' ? value : formatExact(value);
  const hasValue = value => value !== null && value !== undefined && value !== '';

  /* ---------- 渲染：一律 textContent ---------- */
  function make(tag, className, text) {
    const node = root.document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function badge(status) {
    const node = make('span', 'step-badge is-'+status);
    const mark = make('span', 'step-mark', STATUS[status].mark);
    mark.setAttribute('aria-hidden', 'true');
    node.append(mark, make('span', '', STATUS[status].text));
    return node;
  }
  function scrollable(className, text, label) {
    const pre = make('pre', className, text);
    pre.tabIndex = 0;
    pre.setAttribute('aria-label', label);
    return pre;
  }
  function block(title, text) {
    const node = make('div', 'step-block');
    node.append(make('div', 'step-block-title', title), scrollable('', text, title));
    return node;
  }
  function button(text, action) {
    const node = make('button', 'btn small', text);
    node.type = 'button';
    node.addEventListener('click', action);
    return node;
  }
  function rawJson(value, title = '原始 JSON') {
    const node = make('details', 'step-raw');
    node.append(make('summary', '', title));
    node.addEventListener('toggle', () => {
      if (node.open && node.children.length === 1) node.append(scrollable('', formatExact(value), title));
    });
    return node;
  }

  function exchange(item) {
    const node = make('article', 'step-exchange');
    // 请求行损坏时服务端仍返回收到的响应，方法、路径和正文都为空。
    const lost = !hasValue(item.method) && !hasValue(item.path);
    const head = make('div', 'step-exchange-head');
    if (hasValue(item.sequence)) head.append(make('span', 'step-muted', '#'+item.sequence));
    head.append(make('strong', '', String(item.method || '请求')), make('code', '', String(item.path || (lost ? '请求记录已损坏' : '路径未记录'))));
    const noResponse = !hasValue(item.httpStatus) && (item.response === null || item.response === undefined);
    head.append(make('span', 'step-http'+(noResponse || Number(item.httpStatus) >= 400 ? ' is-bad' : ''),
      noResponse ? '没有收到响应' : hasValue(item.httpStatus) ? 'HTTP '+item.httpStatus : 'HTTP 状态未记录'));
    if (hasValue(item.startedAt)) head.append(make('span', 'step-muted', String(item.startedAt)));
    node.append(head);
    if (hasValue(item.params)) node.append(block('查询参数', describe(item.params)));
    if (!lost) node.append(block('请求', hasValue(item.request) ? describe(item.request) : '没有请求正文'));
    if (noResponse) node.append(make('p', 'step-note is-bad', '没有收到响应，这次操作的结果需要另行核实。'));
    else node.append(block('响应', hasValue(item.response) ? describe(item.response) : '响应正文为空'));
    return node;
  }

  /* 返回 {node, load}。load 只在使用人点开时调用；读到内容或 404 后不再请求。 */
  function evidenceView(item, step, fetcher) {
    const node = make('div', 'step-evidence');
    node.setAttribute('aria-live', 'polite');
    const note = text => node.replaceChildren(make('p', 'step-note', text));
    const fixed = text => { note(text); return {node, load() {}}; };
    const id = String(item.caseResultId ?? '');
    if (item.hasEvidence === false) return fixed(NO_EVIDENCE);
    if (!step.stepId) return fixed('这一项没有步骤编号，查不到对应的报文');
    if (!/^[1-9]\d*$/.test(id) || !fetcher) return fixed('没有对应的运行历史记录，暂时查不到步骤报文');
    let state = 'idle';
    async function load() {
      if (state !== 'idle') return;
      state = 'loading';
      note('正在读取请求和响应…');
      let reply;
      try {
        reply = await request(fetcher, '/api/history/step-evidence?caseResultId='+encodeURIComponent(id)+'&step='+encodeURIComponent(step.stepId));
      } catch (error) { reply = {ok: false, status: 0, error: error.message}; }
      if (reply.ok && Array.isArray(reply.data?.items)) {
        state = 'done';
        node.replaceChildren();
        if (reply.data.truncated) node.append(make('p', 'step-note is-warn', '内容过多，已截断，这里只显示一部分。'));
        if (Number(reply.data.skippedLines) > 0) node.append(make('p', 'step-note is-warn', '这次运行有 '+reply.data.skippedLines+' 行报文记录损坏，这里的内容可能不全。'));
        if (!reply.data.items.length) node.append(make('p', 'step-note', '这一步没有接口请求记录，只查数据库或调用模拟器的步骤属于这种情况'));
        for (const entry of reply.data.items) node.append(exchange(entry));
        return;
      }
      if (reply.status === 404) { state = 'done'; note(reply.error || NO_EVIDENCE); return; }
      state = 'idle';
      node.replaceChildren(make('p', 'step-note is-bad', '读取失败：'+(reply.error || (reply.status ? 'HTTP '+reply.status : '网络异常'))), button('重试', load));
    }
    node.append(button('查看请求和响应', load));
    return {node, load};
  }

  function stepRow(item, step, {flow, first, fetcher}) {
    const status = statusOf(step);
    const row = make('li', 'step-row');
    const box = make('details', 'step-item is-'+status+(first ? ' is-first-problem' : ''));
    const summary = make('summary');
    if (flow) summary.append(make('span', 'step-number', String(step.stepId || '—')));
    summary.append(make('span', 'step-label', String(step.label || '未命名')), badge(status));
    const spent = duration(step.durationMs);
    if (spent) summary.append(make('span', 'step-time', spent));
    const body = make('div', 'step-body');
    if (hasValue(step.detail)) {
      const reason = {failed: '失败原因', incomplete: '未完成原因', skipped: '跳过原因'}[status];
      body.append(make('p', 'step-detail', (reason ? reason+'：' : '')+describe(step.detail)));
    } else if (status === 'failed' || status === 'incomplete') {
      body.append(make('p', 'step-detail', '没有记录原因'));
    }
    if (flow && status !== 'notrun') {
      const evidence = evidenceView(item, step, fetcher);
      body.append(evidence.node);
      // 只响应使用人的点击（键盘回车同样触发），默认展开的步骤不自动发请求。
      summary.addEventListener('click', () => { if (!box.open) evidence.load(); });
    }
    if (!body.children.length) body.append(make('p', 'step-note', '没有更多说明'));
    box.append(summary, body);
    box.open = first;
    row.append(box);
    return row;
  }

  function setupGroup(setup, row) {
    const passed = setup.filter(step => statusOf(step) === 'passed').length;
    const wrapper = make('li', 'step-row');
    const group = make('details', 'step-group');
    const summary = make('summary');
    summary.append(make('span', 'step-label', '准备步骤 '+setup.length+' 步'),
      make('span', 'step-muted', passed === setup.length ? '全部通过' : passed+'/'+setup.length+' 通过'));
    const list = make('ol', 'step-list');
    list.append(...setup.map(row));
    group.append(summary, list);
    group.open = passed !== setup.length;
    wrapper.append(group);
    return wrapper;
  }

  /* 渲染一条案例。fetcher 用于按步骤读报文；不传则只显示步骤。 */
  function renderCase(item, {fetcher, heading = true} = {}) {
    const node = make('section', 'step-timeline');
    const steps = (Array.isArray(item.subs) ? item.subs : []).map(step =>
      step && typeof step === 'object' ? step : {label: '检查项', ok: false, detail: String(step)});
    const flow = steps.some(step => step.stepId);
    const problem = steps.find(step => statusOf(step) === 'failed') || steps.find(step => statusOf(step) === 'incomplete');
    const head = make('div', 'step-head');
    if (heading) head.append(make('strong', 'step-title', String(item.id || item.caseId || '执行结果')), badge(statusOf(item)));
    const counted = flow ? steps.filter(step => step.kind !== 'setup') : steps;
    if (counted.length) {
      head.append(make('span', 'step-muted', (flow ? '业务步骤 ' : '检查项 ')+
        counted.filter(step => statusOf(step) === 'passed').length+'/'+counted.length+' 通过'));
    }
    const spent = duration(item.durationMs);
    if (heading && spent) head.append(make('span', 'step-muted', '用时 '+spent));
    if (head.children.length) node.append(head);
    if (hasValue(item.error) && !steps.some(step => step.detail === item.error)) {
      node.append(make('p', 'step-note is-bad', '错误：'+describe(item.error)));
    }
    if (!steps.length) node.append(make('p', 'step-note', '这条结果没有步骤明细'));
    else {
      const list = make('ol', 'step-list');
      const row = step => stepRow(item, step, {flow, first: step === problem, fetcher});
      const setup = flow ? steps.filter(step => step.kind === 'setup') : [];
      for (const step of steps) {
        if (step === setup[0]) list.append(setupGroup(setup, row));
        else if (!setup.includes(step)) list.append(row(step));
      }
      node.append(list);
      if (!flow && item.hasEvidence === false) node.append(make('p', 'step-note', NO_EVIDENCE));
    }
    node.append(rawJson(item));
    return node;
  }

  /* 渲染多条案例：每条一行，展开时才渲染步骤。action(item) 可返回放在行尾的控件。 */
  function renderCases(items, {fetcher, action} = {}) {
    const node = make('div', 'step-cases');
    const problem = items.length === 1 ? items[0]
      : items.find(item => statusOf(item) === 'failed') || items.find(item => statusOf(item) === 'incomplete');
    for (const item of items) {
      const row = make('div', 'step-case');
      const box = make('details');
      const summary = make('summary');
      summary.append(make('span', 'step-title', String(item.id || item.caseId || '执行结果')), badge(statusOf(item)));
      const spent = duration(item.durationMs);
      if (spent) summary.append(make('span', 'step-time', spent));
      box.append(summary);
      const fill = () => { if (box.children.length === 1) box.append(renderCase(item, {fetcher, heading: false})); };
      box.addEventListener('toggle', () => { if (box.open) fill(); });
      if (item === problem) { fill(); box.open = true; }
      row.append(box);
      const control = action?.(item);
      if (control) row.append(control);
      node.append(row);
    }
    return node;
  }

  const api = {parseExact, formatExact, exactFetch, request, getExact, statusOf, statusText, duration, renderCase, renderCases, rawJson};
  root.StepTimeline = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(globalThis);
