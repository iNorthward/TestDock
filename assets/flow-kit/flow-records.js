/* 流程页的“复核信息”和“运行记录”。看哪些信息、核对什么由项目登记，服务端算好，这里只负责显示；
 * 全部用文本节点，不拼 HTML。依赖 step-timeline.js，须在它之后加载。
 *
 * FlowRecords.mount({call, fetcher}) 返回 {card, panel, load, show, clear, refresh}
 *   call     读接口：call(url) 返回 {ok, status, data, error}
 *   fetcher  展开步骤报文时用的请求函数
 * 服务端没有 /api/flows/records 时两块都不显示。 */
((root) => {
  'use strict';
  const ROUTE = '/api/flows/records';
  const steps = typeof module !== 'undefined' && module.exports ? require('../step-timeline.js') : root.StepTimeline;
  const list = value => Array.isArray(value) ? value : [];
  const text = value => value === null || value === undefined ? '' : String(value);

  function make(tag, className, content) {
    const node = root.document.createElement(tag);
    if (className) node.className = className;
    if (content !== undefined) node.textContent = text(content);
    return node;
  }
  const TONES = ['good', 'bad', 'warn'];
  const tag = (label, tone) => make('span', 'fk-tag'+(TONES.includes(tone) ? ' is-'+tone : ''), label);
  const note = (content, tone) => make('p', 'fk-note'+(tone ? ' is-'+tone : ''), content);
  function clock(seconds) {
    const at = new Date(seconds*1000), two = value => String(value).padStart(2, '0');
    return two(at.getMonth()+1)+'-'+two(at.getDate())+' '+[at.getHours(), at.getMinutes(), at.getSeconds()].map(two).join(':');
  }
  function copyButton(content, label = '复制') {
    const node = make('button', 'fr-copy', label);
    node.type = 'button';
    node.addEventListener('click', async () => {
      try { await root.navigator.clipboard.writeText(content); node.textContent = '已复制'; }
      catch (_) { node.textContent = '复制失败，请手动选中'; }
      root.setTimeout(() => { node.textContent = label; }, 1600);
    });
    return node;
  }
  /* 编号、地址、哈希这类长串用等宽字，旁边给复制。 */
  const LONG = /^[\w-]{18,}$/;
  function facts(rows) {
    const node = make('dl', 'fr-facts');
    for (const row of rows) {
      const content = text(row.value), long = LONG.test(content);
      const pair = make('div', long ? 'is-long' : ''), value = make('dd', '', content);
      if (long) value.append(copyButton(content));
      pair.append(make('dt', '', row.label), value);
      node.append(pair);
    }
    return node;
  }
  function folded(title, ...content) {
    const node = make('details', 'fk-steps');
    node.append(make('summary', '', title), ...content);
    return node;
  }
  function cardView(item) {
    const node = make('article', 'fr-item'), head = make('div', 'fk-row');
    head.append(make('strong', '', item.title));
    if (item.state) head.append(tag(item.state, item.tone));
    if (item.source) head.append(make('span', 'fk-muted', item.source));
    node.append(head);
    if (item.number) {
      const number = make('div', 'fk-row fr-number');
      number.append(make('span', 'fk-muted', '编号'), make('code', '', item.number), copyButton(text(item.number)));
      if (/^https?:\/\//i.test(text(item.link?.url))) {
        const link = make('a', '', item.link.text);
        link.href = item.link.url;
        link.target = '_blank';
        link.rel = 'noopener';
        number.append(link);
      }
      node.append(number);
    }
    if (list(item.rows).length) node.append(facts(item.rows));
    node.append(...list(item.notes).map(content => note(content, 'warn')));
    const good = list(item.checks).filter(check => check.ok === true).map(check => check.text);
    node.append(...list(item.checks).filter(check => check.ok !== true).map(check => note('✗ 没有满足：'+check.text, 'bad')));
    if (good.length) node.append(note('✓ 已自动核对：'+good.join('；'), 'good'));
    if (list(item.timeline).length) {
      const events = make('ol');
      for (const event of item.timeline) events.append(make('li', '', event.at+' '+event.text+(event.actor ? '（'+event.actor+'）' : '')));
      node.append(folded('时间线（'+item.timeline.length+'）', events));
    }
    return node;
  }
  function recordView(record, fetcher) {
    const node = make('div', 'fr-review'), head = make('div', 'fk-row');
    head.append(make('strong', '', '复核信息：'+record.name), tag(record.headline, record.tone));
    const about = [clock(record.at), record.subject && text(record.subjectLabel)+' '+record.subject,
      ...list(record.params).map(item => item.label+' '+item.value)].filter(Boolean).join('  ·  ');
    node.append(head, make('p', 'fk-muted', about));
    if (record.look) node.append(note('重点看：'+record.look));
    node.append(...list(record.problems).map(content => note('• '+content, record.tone === 'bad' ? 'bad' : 'warn')));
    if (record.expected) node.append(facts([{label: '正常结束时应有', value: record.expected}, {label: '这次实际', value: record.actual}]));
    node.append(...list(record.cards).map(cardView));
    if (record.extra?.note) node.append(note(record.extra.note));
    if (record.extra?.text) {
      const box = make('div', 'fr-extra');
      box.append(make('pre', 'fk-log', record.extra.text), copyButton(record.extra.text, '复制内容'));
      node.append(folded(record.extra.title || '更多', box));
    }
    const subs = list(record.case?.subs);
    if (subs.length) node.append(folded('执行步骤（'+subs.length+'）', steps.renderCase(record.case, {fetcher, heading: false})));
    return node;
  }

  function mount({call, fetcher}) {
    const card = make('section', 'fk-panel fr-card'), panel = make('section', 'fk-panel fr-panel');
    const box = make('details', 'fk-steps'), title = make('summary', '', '运行记录'), body = make('div', 'fr-body');
    const search = make('input', 'fk-search'), rows = make('div', 'fr-rows');
    let items = [], shown = '', turn = 0, listTurn = 0;
    card.hidden = panel.hidden = true;
    search.type = 'search';
    search.placeholder = '按流程名称、对象或结果筛选';
    search.setAttribute('aria-label', '筛选运行记录');
    search.addEventListener('input', paint);
    body.append(search, rows);
    box.append(title, body);
    panel.append(box);
    box.addEventListener('toggle', () => { if (box.open) refresh(); });

    function paint() {
      const word = search.value.trim().toLowerCase();
      const found = items.filter(item => [item.name, item.caseId, item.subject, item.headline, item.actual].join(' ').toLowerCase().includes(word));
      rows.replaceChildren(...found.map(item => {
        const row = make('button', 'fr-row'+(item.id === shown ? ' is-current' : ''));
        row.type = 'button';
        row.append(make('span', 'fk-muted', clock(item.at)), make('span', 'fr-name', item.name), make('span', 'fk-muted', item.actual), tag(item.headline, item.tone));
        row.addEventListener('click', () => open(item.id));
        return row;
      }));
      if (!found.length) rows.append(note(items.length ? '没有符合的记录。' : '还没有跑过流程。'));
    }
    async function refresh() {
      const mine = ++listTurn, reply = await call(ROUTE);
      if (mine !== listTurn) return;
      panel.hidden = reply.status === 404;
      if (panel.hidden) return;
      if (!reply.ok) { rows.replaceChildren(note('运行记录暂时读不到：'+(reply.error || '没有响应'), 'bad')); return; }
      items = list(reply.data?.items);
      title.textContent = '运行记录（最近 '+items.length+' 次）';
      paint();
    }
    const read = id => call(ROUTE+'?id='+encodeURIComponent(id));
    function show(record) {
      turn++;
      shown = record.id;
      card.hidden = false;
      card.replaceChildren(recordView(record, fetcher));
      paint();
    }
    /* 从记录里点开一条。 */
    async function open(id) {
      const mine = ++turn, reply = await read(id);
      if (mine !== turn) return;
      if (reply.ok) show(reply.data);
      else { card.hidden = false; card.replaceChildren(note('复核信息暂时读不到：'+(reply.error || '没有响应'), 'bad')); }
      card.scrollIntoView?.({block: 'start', behavior: 'smooth'});
    }
    /* 刚跑完取这一次的记录；没有记录或读不到时返回 null，不影响执行结果的显示。 */
    async function load(id) {
      if (panel.hidden) return null;
      const reply = await read(id);
      return reply.ok && reply.data ? reply.data : null;
    }
    function clear() {
      turn++;
      shown = '';
      card.hidden = true;
      card.replaceChildren();
    }
    return {card, panel, load, show, clear, refresh};
  }

  const api = {mount, recordView};
  root.FlowRecords = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(globalThis);
