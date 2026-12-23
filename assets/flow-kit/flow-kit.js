/* 通用流程页面：选测试对象、准备数据、启停环境、执行流程、看每一步的报文、跑完复核和翻看记录。
 * 依赖 step-timeline.js、flow-pace.js 和 flow-records.js，须在它们之后加载。
 * 不认识任何具体业务，页面上的业务文字全部来自接口；请求函数、当前对象和确认弹窗由页面传入。样式见 flow-kit.css。
 *
 * FlowKit.mount(root, {fetch, subject, onSubject, confirm}) 返回 {refresh, stop}
 *   subject    当前测试对象编号，或返回编号的函数
 *   onSubject  使用人换了对象时调用；抛出异常表示现在不能换 */
(function (root) {
  'use strict';
  const inNode = typeof module !== 'undefined' && module.exports;
  const steps = inNode ? require('../step-timeline.js') : root.StepTimeline;
  const {create: createPace} = inNode ? require('./flow-pace.js') : root.FlowPace;
  const {mount: mountRecords} = inNode ? require('./flow-records.js') : root.FlowRecords;
  const STORAGE_KEY = 'platform.flowKit.task.v1';
  const URLS = {run: '/api/run-case', prepare: '/api/flows/prepare'};
  const POLL_MS = 1000, SLOW_MS = 5000, ENVIRONMENT_MS = 2000;
  const ACTIVE = {queued: '等待执行', running: '正在执行', cancel_requested: '正在取消'};
  const STOPPED = {cancelled: '已取消', timed_out: '已超时', interrupted: '执行中断', result_expired: '结果已过期'};
  const COMPLETED = ['done', 'passed', 'failed', 'incomplete']; // 正常跑到头的；取消和中断的不逐个显示
  const DATA = {ready: ['已具备', 'good'], missing: ['缺少', 'bad'], unknown: ['查不到', 'warn']};
  const PREPARE = {
    pending: ['等待', ''], queued: ['等待', ''], running: ['正在准备', 'busy'], preparing: ['正在准备', 'busy'],
    ready: ['已具备', 'good'], passed: ['已完成', 'good'], done: ['已完成', 'good'], prepared: ['已完成', 'good'],
    failed: ['失败', 'bad'], missing: ['仍然缺少', 'bad'], skipped: ['没有执行', 'warn'],
    unknown: ['查不到', 'warn'], incomplete: ['未完成', 'warn'],
  };
  const ENVIRONMENT = {stopped: ['未启动', ''], starting: ['正在启动', 'busy'], running: ['运行中', 'good'],
    stopping: ['正在停止', 'busy'], failed: ['出错了', 'bad']};
  const MOVING = ['starting', 'stopping'];

  /* ---------- 小工具 ---------- */
  const newId = () => root.crypto?.randomUUID?.() || Date.now().toString(36)+'-'+Math.random().toString(36).slice(2);
  const lookup = (table, key, fallback) => Object.hasOwn(table, key ?? '') ? table[key] : fallback;
  const list = value => Array.isArray(value) ? value : [];
  const text = value => value === null || value === undefined ? '' : String(value);
  function make(tag, className, content) {
    const node = root.document.createElement(tag);
    if (className) node.className = className;
    if (content !== undefined) node.textContent = text(content);
    return node;
  }
  function button(label, action, {disabled = false, primary = false} = {}) {
    const node = make('button', 'btn small'+(primary ? ' primary' : ''), label);
    node.type = 'button';
    node.disabled = disabled;
    node.addEventListener('click', action);
    return node;
  }
  const tag = ([label, tone]) => make('span', 'fk-tag'+(tone ? ' is-'+tone : ''), label);
  const note = (content, tone) => make('p', 'fk-note'+(tone ? ' is-'+tone : ''), content);

  /* ---------- 参数：小数按字符串比较和提交，不经过浮点 ---------- */
  const DECIMAL = /^-?(0|[1-9]\d*)(\.\d+)?$/;
  function compareDecimal(left, right) {
    const size = Math.max(...[left, right].map(value => (value.split('.')[1] || '').length));
    const scaled = value => {
      const [whole, part = ''] = value.replace('-', '').split('.');
      return BigInt(whole+part.padEnd(size, '0'))*(value[0] === '-' ? -1n : 1n);
    };
    const difference = scaled(left)-scaled(right);
    return difference < 0n ? -1 : difference > 0n ? 1 : 0;
  }
  function outOfRange(param, value) {
    const minimum = text(param.minimum), maximum = text(param.maximum);
    if (DECIMAL.test(minimum) && compareDecimal(value, minimum) < 0) return '不能小于 '+minimum;
    if (DECIMAL.test(maximum) && compareDecimal(value, maximum) > 0) return '不能大于 '+maximum;
    return '';
  }
  /* 返回 {value} 或 {error}；没填的可选项 value 为 undefined，不提交。 */
  function readParam(param, raw) {
    const value = param.type === 'text' ? raw : raw.trim();
    if (!value.trim()) {
      if (param.required !== false) return {error: param.type === 'choice' ? '请选择' : '请填写'};
      return {value: param.type === 'text' ? '' : undefined};
    }
    if (param.type === 'choice') {
      const option = list(param.options).find(item => text(item.value) === value);
      return option ? {value: option.value} : {error: '请重新选择'};
    }
    if (param.type === 'amount') {
      if (!DECIMAL.test(value)) return {error: '请填写普通数字，例如 10.50'};
      const scale = Number(param.scale ?? 2);
      if ((value.split('.')[1] || '').length > scale) return {error: '最多 '+scale+' 位小数'};
      const error = outOfRange(param, value);
      return error ? {error} : {value};
    }
    if (param.type === 'integer') {
      if (!/^-?\d+$/.test(value)) return {error: '请填写整数'};
      const error = outOfRange(param, value);
      return error ? {error} : {value: steps.parseExact(BigInt(value).toString())};
    }
    const limit = Number(param.maxLength);
    return limit > 0 && [...value].length > limit ? {error: '最多 '+limit+' 个字'} : {value};
  }

  /* ---------- 执行中的步骤 ---------- */
  // 正在执行的步骤：已经开始，但还没有用时。
  const isRunning = step => step.running === true ||
    step.status === 'incomplete' && step.executed !== false && step.durationMs === undefined;
  function liveStep(step) {
    if (isRunning(step)) return {...step, ok: null, status: 'incomplete', executed: false, detail: '正在执行'};
    return step.executed === false ? {...step, detail: '还没有执行到'} : step;
  }
  const rowsOf = node => new Map([...node.querySelectorAll('.step-item')]
    .map(row => [row.querySelector('.step-number')?.textContent, row]));
  /* 重新渲染后保留使用人展开的步骤；执行中没有变化的步骤整行沿用，已读到的报文不丢。 */
  function carryOver(before, after) {
    const old = rowsOf(before.node), sameSource = before.live && after.live;
    for (const [id, row] of rowsOf(after.node)) {
      const previous = old.get(id);
      if (!previous) continue;
      if (sameSource && before.rows.get(id) === after.rows.get(id) && previous.className === row.className) row.replaceWith(previous);
      else row.open = row.open || previous.open;
    }
    const [was, now] = [before, after].map(view => view.node.querySelector('.step-group'));
    if (was && now && was.children[0].textContent === now.children[0].textContent) now.open = was.open;
  }

  function resultOf(job) {
    if (job.resultExpired === true) return {ok: null, status: 'incomplete', error: job.error || '执行结果已过期，请先核实数据再决定是否重新执行。'};
    return job.result || {ok: null, status: job.status, error: job.error || undefined};
  }

  function mount(host, {fetch: fetcher, subject, onSubject = () => {}, confirm = message => root.confirm(message)}) {
    let stopped = false, asking = false, acting = false;
    let overview = null, overviewError = '', notice = '';
    let chosen = '', seenOutside;
    let data = null, dataError = '', dataOwner = '', checking = false;
    let environment = null, environmentError = '', environmentBusy = false;
    let flowId = '', query = '';
    let task = null, outcome = null, drawn = null;
    let taskTimer = null, environmentTimer = null, following = false;
    let overviewTurn = 0, dataTurn = 0, taskTurn = 0, environmentTurn = 0;
    let fields = new Map();
    const typed = new Map(); // 每条流程填过的参数，切换流程后仍保留

    /* ---------- 请求与存储 ---------- */
    async function call(url, body, init = {}) {
      try {
        return await steps.request(fetcher, url, body === undefined ? init : {method: 'POST',
          headers: {'Content-Type': 'application/json'}, body: steps.formatExact(body, 0)});
      } catch (error) { return {ok: false, status: 0, error: '网络异常：'+error.message}; }
    }
    const reason = reply => reply.error || (reply.status ? 'HTTP '+reply.status : '网络异常');
    const readSaved = () => {
      try { return steps.parseExact(root.localStorage.getItem(STORAGE_KEY) || 'null'); } catch (_) { return null; }
    };
    function save() {
      const {kind, jobId, requestId, subject: owner, subjectName, flowId: id, name, stepwise} = task;
      // 拿到任务编号后不再需要请求内容。
      const record = {kind, jobId, requestId, subject: owner, subjectName, flowId: id, name, stepwise, ...(jobId ? {} : {body: task.body})};
      try { root.localStorage.setItem(STORAGE_KEY, steps.formatExact(record, 0)); } catch (_) { /* 存不了就只在本页内有效 */ }
    }
    function forget(record) {
      // 别的标签页可能已经记下新的任务，只清自己的。
      if (readSaved()?.requestId !== record.requestId) return;
      try { root.localStorage.removeItem(STORAGE_KEY); } catch (_) { /* 同上 */ }
    }

    /* ---------- 骨架：每块内容只在变化时重画，避免丢焦点和点不中 ---------- */
    const shell = make('div', 'fk');
    const area = (className, tagName = 'section') => make(tagName, className);
    const noticeBox = area('fk-notice', 'div'), environmentBox = area('fk-panel fk-environment');
    const subjectBox = area('fk-subject', 'div'), dataBox = area('fk-data', 'div'), preparePanel = area('fk-panel');
    const runPanel = area('fk-panel fk-run'), runHead = area('fk-run-head', 'div'), runBody = area('fk-run-body', 'div');
    const main = area('fk-main', 'div'), column = area('fk-column', 'div'), listBox = area('fk-panel fk-list', 'nav'), groupsBox = area('fk-groups', 'div');
    const detail = area('fk-panel fk-detail'), infoBox = area('fk-info', 'div'), formBox = area('fk-form', 'div'), actionBox = area('fk-actions', 'div');
    noticeBox.setAttribute('role', 'alert');
    runHead.setAttribute('role', 'status');
    const records = mountRecords({call, fetcher});
    listBox.setAttribute('aria-label', '流程列表');
    const search = make('input', 'fk-search');
    search.type = 'search';
    search.placeholder = '搜索流程';
    search.setAttribute('aria-label', '搜索流程');
    search.addEventListener('input', () => { query = search.value.trim().toLowerCase(); renderList(); });
    preparePanel.append(subjectBox, dataBox);
    runPanel.append(runHead, runBody);
    listBox.append(search, groupsBox);
    detail.append(infoBox, formBox, actionBox);
    column.append(detail, runPanel, records.card, records.panel); // 从上到下：所选流程、执行过程、复核信息、运行记录
    main.append(listBox, column);
    shell.append(noticeBox, environmentBox, preparePanel, main);
    host.replaceChildren(shell);

    const painted = new Map();
    function paint(node, inputs, build) {
      const key = steps.formatExact(inputs, 0);
      if (painted.get(node) === key) return;
      painted.set(node, key);
      const held = root.document.activeElement;
      const label = held && node.contains(held) && held.tagName === 'BUTTON' ? held.textContent : null;
      node.replaceChildren(...build().filter(Boolean));
      if (label) [...node.querySelectorAll('button')].find(item => item.textContent === label)?.focus();
    }

    /* ---------- 画面位置 ---------- */
    const calm = () => root.matchMedia?.('(prefers-reduced-motion:reduce)').matches ? 'auto' : 'smooth';
    const scrollTo = (node, block) => node.scrollIntoView?.({block, behavior: calm()});
    /* 跟着当前步骤滚动，只在它看不见时才动；使用人自己滚动过就不再跟，直到下一次执行。 */
    const letGo = () => { following = false; };
    for (const type of ['wheel', 'touchmove']) root.addEventListener?.(type, letGo, {passive: true});
    function follow(id) {
      const row = following && id && rowsOf(runBody).get(id);
      if (!row) return;
      // 执行区停到顶部后就看得见的步骤不用再滚：开头那次平滑滚动可能还没走完，再滚一次会把它打断在半路。
      const depth = row.getBoundingClientRect?.().bottom - runPanel.getBoundingClientRect?.().top;
      const gap = parseInt(root.getComputedStyle?.(runPanel).scrollMarginTop, 10) || 0;
      if (!(depth+gap <= root.innerHeight)) scrollTo(row, 'nearest');
    }
    /* 上面的内容变高或变矮时，让正在看的执行区停在原来的位置。 */
    function steady(change) {
      const top = () => runPanel.hidden ? null : runPanel.getBoundingClientRect?.().top ?? null;
      const before = top();
      change();
      const after = top();
      if (before !== null && after !== null && after !== before && before < root.innerHeight/2) root.scrollBy(0, after-before);
    }

    /* ---------- 查询用的小函数 ---------- */
    const subjects = () => list(overview?.subject?.items);
    const subjectLabel = () => text(overview?.subject?.label) || '测试对象';
    const subjectName = id => text(subjects().find(item => text(item.id) === id)?.name) || id;
    const flows = () => list(overview?.groups).flatMap(group => list(group.flows));
    const current = () => flows().find(flow => flow.id === flowId);
    const locked = () => asking || Boolean(task);
    const outside = () => text(typeof subject === 'function' ? subject() : subject);
    const lacking = () => list(data).filter(item => item.preparable && item.status === 'missing');

    /* ---------- 读取目录、对象和数据 ---------- */
    async function refresh() {
      const turn = ++overviewTurn;
      const reply = await call('/api/flows');
      if (stopped || turn !== overviewTurn) return;
      overviewError = reply.ok && reply.data ? '' : '流程目录读取失败：'+reason(reply);
      if (!overviewError) {
        overview = reply.data;
        if (!environmentBusy) setEnvironment(overview.environment ?? null);
        if (!current()) flowId = task?.flowId && flows().some(flow => flow.id === task.flowId) ? task.flowId : flows()[0]?.id || '';
        await syncSubject();
        if (stopped || turn !== overviewTurn) return;
      }
      render();
      if (!overviewError) await loadData();
    }
    async function syncSubject() {
      const known = id => subjects().some(item => text(item.id) === id);
      const now = outside();
      if (now !== seenOutside) { seenOutside = now; chosen = known(now) ? now : ''; }
      else if (!known(chosen)) chosen = '';
      const fallback = text(overview.subject?.default);
      if (!chosen && !now && !locked() && known(fallback)) await choose(fallback);
    }
    async function choose(id) {
      try {
        await onSubject(id);
        chosen = id;
        seenOutside = outside();
        notice = '';
      } catch (error) { notice = '没有切换'+subjectLabel()+'：'+error.message; }
    }
    async function loadData() {
      const turn = ++dataTurn, owner = chosen;
      if (owner !== dataOwner) data = null;
      dataOwner = owner; dataError = ''; checking = Boolean(owner);
      render();
      if (!owner) return;
      const reply = await call('/api/flows/data?subject='+encodeURIComponent(owner));
      if (stopped || turn !== dataTurn) return;
      checking = false;
      if (reply.ok && Array.isArray(reply.data?.items)) data = reply.data.items;
      else dataError = '数据清单读取失败：'+reason(reply);
      render();
    }

    /* ---------- 环境 ---------- */
    function setEnvironment(value) {
      environment = value;
      environmentError = '';
      watchEnvironment();
    }
    function watchEnvironment(delay = ENVIRONMENT_MS) {
      root.clearTimeout(environmentTimer);
      const turn = ++environmentTurn;
      if (stopped || !MOVING.includes(environment?.state)) return;
      environmentTimer = root.setTimeout(async () => {
        const reply = await call('/api/flows/environment');
        if (stopped || turn !== environmentTurn) return;
        if (!reply.ok || !reply.data) {
          environmentError = '暂时读不到环境状态，正在重试（'+reason(reply)+'）';
          render();
          watchEnvironment(SLOW_MS);
          return;
        }
        setEnvironment(reply.data);
        render();
        if (!MOVING.includes(environment.state)) refresh(); // 环境变了，流程能不能跑也会变
      }, delay);
    }
    async function switchEnvironment(action) {
      if (environmentBusy) return;
      environmentBusy = true;
      render();
      try {
        if (action === 'stop' && !await confirm('停止环境「'+text(environment.name)+'」？里面的数据可能会被清掉。'+
          (environment.here ? '\n当前页面就在这个环境里，停止后会打不开。' : ''))) return;
        const reply = await call('/api/flows/environment', {action, confirm: action, requestId: newId()});
        if (stopped) return;
        if (reply.ok && reply.data) {
          setEnvironment(reply.data);
          refresh();
        } else {
          // 不知道有没有生效，只重新读状态，不自动重发。
          const failure = (action === 'stop' ? '停止' : '启动')+'没有确认成功：'+reason(reply);
          const actual = await call('/api/flows/environment');
          if (stopped) return;
          if (actual.ok && actual.data) setEnvironment(actual.data);
          environmentError = failure;
        }
      } finally {
        environmentBusy = false;
        render();
      }
    }

    /* ---------- 提交 ---------- */
    function readForm(flow) {
      const params = {};
      let first = null;
      for (const param of list(flow.params)) {
        const field = fields.get(param.key), checked = readParam(param, field.input.value);
        field.error.textContent = checked.error || '';
        field.input.setAttribute('aria-invalid', String(Boolean(checked.error)));
        if (checked.error) first ||= field.input;
        else if (checked.value !== undefined) params[param.key] = checked.value;
      }
      first?.focus();
      return first ? null : params;
    }
    /* 弹窗确认期间就上锁，连点只会提交一次。 */
    async function begin(question, record) {
      if (locked() || !chosen) return;
      asking = true;
      render();
      let accepted = false;
      try { accepted = !question || await confirm(question); } catch (error) { notice = error.message; }
      asking = false;
      if (accepted && !stopped) {
        const requestId = newId();
        task = {...record, requestId, body: {...record.body, requestId}};
        if (record.kind === 'run') task.pace = createPace();
        closeOutcome();
        drawn = null;
        notice = '';
        render();
        following = true;
        scrollTo(runPanel, 'start'); // 顶部固定栏的高度由样式变量 --fk-top 让开
        await send();
      } else render();
    }
    function startFlow(stepwise) {
      const flow = current();
      if (locked() || !chosen || !flow || flow.blocked) return undefined;
      const params = readForm(flow);
      if (!params) return undefined;
      const writes = flow.writes !== false;
      const question = '将执行流程「'+flow.name+'」，会写入数据。\n'+subjectLabel()+'：'+subjectName(chosen)+
        '\n方式：'+(stepwise ? '逐步执行，每一步开始前停下来等你' : '一键跑完')+'\n缺少的数据会先自动准备。\n\n确认执行？';
      return begin(writes ? question : '', {kind: 'run', subject: chosen, subjectName: subjectName(chosen), flowId: flow.id, name: flow.name, stepwise,
        body: {id: flow.id, background: true, flow: {subject: chosen, params}, stepwise, ...(writes ? {confirmLive: flow.id} : {})}});
    }
    function startPrepare(items, all) {
      const names = items.map(item => item.name).join('、');
      return begin('将准备数据：'+names+'。\n'+subjectLabel()+'：'+subjectName(chosen)+
        '\n会写入数据；它们依赖的数据缺少时会一并准备。\n\n确认准备？',
      {kind: 'prepare', subject: chosen, subjectName: subjectName(chosen), name: all ? '准备数据' : '准备数据：'+names,
        body: {subject: chosen, ...(all ? {} : {items: items.map(item => item.id)}), confirmLive: chosen}});
    }
    /* sent 表示同一请求以前发出过但没有确认：这时的 4xx 不能证明上次没有执行。 */
    async function send() {
      const mine = task, again = Boolean(mine.sent);
      Object.assign(mine, {sent: true, submitting: true, unconfirmed: ''});
      save();
      render();
      const reply = await call(URLS[mine.kind], mine.body);
      if (stopped || task !== mine) return;
      mine.submitting = false;
      if (reply.ok && typeof reply.data?.executionId === 'string' && reply.data.executionId) {
        mine.jobId = reply.data.executionId;
        save();
        await poll();
      } else if (!again && reply.status >= 400 && reply.status < 500) {
        settle(mine, {title: '没有执行', tone: 'bad', message: reason(reply)});
      } else {
        mine.unconfirmed = '不知道有没有提交成功（'+reason(reply)+'）。'+
          '点“确认提交结果”会用同一个编号再问一次：已经收到过就接着看，不会执行两次；没有收到过才会开始执行。';
        render();
      }
    }

    /* ---------- 跟踪 ---------- */
    async function poll() {
      root.clearTimeout(taskTimer);
      const mine = task, turn = ++taskTurn;
      const stale = () => stopped || task !== mine || turn !== taskTurn;
      const id = encodeURIComponent(mine.jobId);
      const reply = await call('/api/execution/job?id='+id);
      if (stale()) return;
      if (reply.status === 404) {
        settle(mine, {title: '查不到这次任务', tone: 'warn', message: '任务 '+mine.jobId+' 已不存在，请到运行历史核实结果。'});
        return;
      }
      if (!reply.ok || !reply.data) {
        mine.failures = (mine.failures || 0)+1;
        mine.trouble = '暂时查不到进度，正在重试（'+reason(reply)+'）。任务可能仍在执行。';
      } else {
        const job = reply.data;
        Object.assign(mine, {failures: 0, trouble: '', status: job.status, progress: list(job.progress?.items)});
        if (!Object.hasOwn(ACTIVE, job.status)) {
          if (mine.pace && COMPLETED.includes(job.status) && Array.isArray(job.result?.subs)) await replay(mine, job, stale);
          else await finish(mine, job, stale);
          return;
        }
        if (mine.kind === 'run') {
          const live = await call('/api/flows/live?job='+id);
          if (stale()) return;
          if (live.ok && live.data) {
            const shown = mine.pace?.(list(live.data.steps));
            mine.live = shown ? {...live.data, steps: shown.steps, waiting: shown.pending ? null : live.data.waiting} : live.data;
            mine.current = shown?.current;
          }
          // 404：还没有开始，或已经结束。以任务状态为准，不算出错。
          else if (mine.live) mine.live = {...mine.live, waiting: null};
          if (!live.ok && live.status !== 404) mine.trouble = '暂时读不到步骤，正在重试（'+reason(live)+'）';
        }
      }
      render();
      follow(mine.current);
      taskTimer = root.setTimeout(poll, mine.failures >= 3 ? SLOW_MS : POLL_MS);
    }
    /* 后端已经结束：把还没显示过的步骤逐个显示完，再给出结果。 */
    async function replay(mine, job, stale) {
      const shown = mine.pace?.(job.result.subs, true);
      if (!shown?.pending) { mine.skip = null; await finish(mine, job, stale); return; }
      const next = () => { if (!stale()) replay(mine, job, stale); };
      mine.extras ||= extrasOf(mine, job);
      mine.live = {steps: shown.steps, waiting: null, hasEvidence: false};
      mine.skip = () => { root.clearTimeout(taskTimer); mine.pace = null; next(); };
      render();
      follow(shown.current);
      taskTimer = root.setTimeout(next, POLL_MS);
    }
    async function finish(mine, job, stale) {
      mine.live = mine.live && {...mine.live, waiting: null};
      mine.finishing = true;
      if (!mine.extras) render(); // 逐步显示时已经提前取好，不闪一下“正在整理”
      let result = resultOf(job);
      let record = null;
      if (mine.kind === 'run') [result, record] = await (mine.extras || extrasOf(mine, job));
      if (stale()) return;
      const stop = lookup(STOPPED, result.executionStatus, lookup(STOPPED, job.status, ''));
      const status = steps.statusOf(result);
      settle(mine, {title: (stop && status !== 'failed' ? stop : steps.statusText(result)),
        tone: {passed: 'good', failed: 'bad'}[status] || 'warn',
        message: [mine.kind === 'prepare' || !list(result.subs).length ? text(result.error) : '', text(result.historyError)].filter(Boolean).join('。'), result, record});
      if (record) records.show(record);
      if (mine.kind === 'run') records.refresh();
      await refresh();
    }
    /* 执行编号以任务返回的为准：项目可能先补条件再换一个编号执行。 */
    function extrasOf(mine, job) {
      const result = resultOf(job);
      return Promise.all([linkHistory({...result, id: result.id || mine.flowId}), records.load(text(job.id) || mine.jobId)]);
    }
    /* 执行结果只有 runId；从历史取回这条记录的编号，才能查步骤报文。 */
    async function linkHistory(result) {
      if (!result.runId) return result;
      const reply = await call('/api/history/run?id='+encodeURIComponent(text(result.runId)), undefined,
        root.AbortSignal?.timeout ? {signal: root.AbortSignal.timeout(8000)} : {});
      const record = list(reply.data?.cases).find(item => item.id === result.id);
      return record ? {...result, caseResultId: record.caseResultId, hasEvidence: record.hasEvidence} : result;
    }
    function settle(mine, summary) {
      outcome = {kind: mine.kind, name: mine.name, subjectName: mine.subjectName, jobId: mine.jobId, flowId: mine.flowId, ...summary};
      // 任务没有给出结果时，保留最后一次看到的步骤。
      if (!outcome.result && mine.live) outcome.lastSeen = mine.live;
      task = null;
      taskTurn++;
      root.clearTimeout(taskTimer);
      forget(mine);
      render();
    }

    function closeOutcome() {
      outcome = null;
      records.clear();
    }

    /* 继续、跑完剩余、取消。提交前作废正在路上的查询，避免旧的“等待中”又把按钮点亮。 */
    async function control(url, body, failure, done) {
      const mine = task;
      if (!mine?.jobId || acting) return;
      acting = true;
      taskTurn++;
      root.clearTimeout(taskTimer);
      mine.problem = '';
      render();
      const reply = await call(url, body);
      acting = false;
      if (stopped || task !== mine) return;
      if (reply.ok) done(mine);
      else mine.problem = failure(reply);
      await poll();
    }
    /* turn 是正在等的那一步的序号：带上它，重复提交也不会多放行一步。 */
    const advance = action => control('/api/flows/step', {job: task?.jobId, action, turn: task?.live?.waiting?.turn, requestId: newId()},
      reply => reply.status === 409 ? '现在没有在等的步骤，已重新读取进度。' : '没有确认是否继续成功（'+reason(reply)+'），请看最新进度再决定。',
      mine => { if (mine.live) mine.live = {...mine.live, waiting: null}; });
    const cancel = () => control('/api/execution/cancel', {id: task?.jobId},
      reply => '取消没有成功（'+reason(reply)+'），任务仍在执行，可以再点一次。',
      mine => { mine.status = 'cancel_requested'; });
    async function abandon() {
      const mine = task;
      if (!mine || !await confirm('不再跟踪「'+mine.name+'」？任务可能已经执行或仍在执行，请之后到运行历史核实。') || task !== mine) return;
      settle(mine, {title: '已停止跟踪', tone: 'warn', message: '请到运行历史核实结果。'});
    }
    function restore() {
      const saved = readSaved();
      if (!saved || !Object.hasOwn(URLS, saved.kind ?? '') || typeof saved.requestId !== 'string') return;
      if (typeof saved.jobId !== 'string' && saved.body?.requestId !== saved.requestId) return;
      task = {...saved, name: text(saved.name), subjectName: text(saved.subjectName), sent: true};
      flowId = text(saved.flowId);
      if (typeof task.jobId === 'string') poll();
      else task.unconfirmed = '上次提交还没有确认结果。点“确认提交结果”会用同一个编号再问一次：已经收到过就接着看，不会执行两次；没有收到过才会开始执行。';
    }

    /* ---------- 界面 ---------- */
    function render() { if (!stopped) steady(renderAll); }
    function renderAll() {
      const ready = Boolean(overview), loading = !ready && !overviewError;
      paint(noticeBox, [notice, overviewError, loading], () => [notice && note(notice, 'bad'), loading && note('正在读取流程目录…'),
        overviewError && note(overviewError, 'bad'), overviewError && button('重试', refresh)]);
      noticeBox.hidden = !notice && !overviewError && !loading;
      preparePanel.hidden = listBox.hidden = !ready;
      if (!ready) detail.hidden = true;
      renderEnvironment();
      renderRun();
      if (!ready) return;
      renderSubject();
      renderData();
      renderList();
      renderDetail();
    }
    function renderEnvironment() {
      environmentBox.hidden = !environment;
      if (!environment) return;
      const lockedHere = environment.here === true && locked();
      paint(environmentBox, [environment, environmentError, environmentBusy, lockedHere], () => {
        const {name, state, detail: about, url, here, canStart, canStop, log} = environment;
        const head = make('div', 'fk-row');
        head.append(make('strong', '', text(name) || '测试环境'), tag(lookup(ENVIRONMENT, state, [text(state) || '状态未知', 'warn'])));
        if (here === true) head.append(make('span', 'fk-muted', '当前页面就在这个环境里'));
        if (state === 'running' && here === false && /^https?:\/\//i.test(text(url))) {
          const link = make('a', 'btn small primary', '去这个环境执行流程');
          link.href = url;
          link.target = '_blank';
          link.rel = 'noopener';
          head.append(link);
        }
        if (canStart) head.append(button('启动', () => switchEnvironment('start'), {disabled: environmentBusy}));
        if (canStop) head.append(button('停止', () => switchEnvironment('stop'), {disabled: environmentBusy || lockedHere}));
        const lines = ['starting', 'stopping', 'failed'].includes(state) ? list(log) : []; // 平稳运行时不占地方
        const output = lines.length ? make('pre', 'fk-log', lines.map(text).join('\n')) : null;
        if (output) { output.tabIndex = 0; output.setAttribute('aria-label', '环境进度日志'); }
        return [head, about && note(about), environmentError && note(environmentError, 'bad'), output];
      });
    }
    function renderSubject() {
      const items = subjects(), foreign = !chosen && seenOutside;
      paint(subjectBox, [overview.subject, chosen, foreign, locked()], () => {
        const label = make('label', 'fk-field fk-subject-field');
        const select = make('select');
        const option = (value, name) => { const node = make('option', '', name); node.value = value; return node; };
        if (!chosen) select.append(option('', items.length ? '请选择' : '没有可选的'+subjectLabel()));
        select.append(...items.map(item => option(text(item.id), (text(item.name) || text(item.id))+(item.tag ? '（'+item.tag+'）' : ''))));
        select.value = chosen;
        select.disabled = locked();
        select.addEventListener('change', async () => {
          const before = chosen;
          if (select.value) await choose(select.value);
          select.value = chosen;
          if (chosen !== before) await loadData(); else render();
        });
        label.append(make('span', '', subjectLabel()), select);
        return [label, foreign && note('其他页面当前选的是 '+foreign+'，不能用来跑流程，请在这里重新选择。', 'warn')];
      });
    }
    function renderData() {
      const todo = lacking();
      paint(dataBox, [chosen, data, dataError, checking, locked(), Boolean(task)], () => {
        if (task && !data) return [note('任务执行中，数据会变，结束后自动重新检查。')];
        if (!chosen) return [note('选好'+subjectLabel()+'后，这里会列出它具备和缺少的数据。')];
        if (dataError) return [note(dataError, 'bad'), button('重新读取', loadData)];
        if (!data) return [note('正在检查数据…')];
        const count = status => data.filter(item => (Object.hasOwn(DATA, item.status ?? '') ? item.status : 'unknown') === status).length;
        const head = make('div', 'fk-row');
        head.append(make('strong', '', '数据清单'),
          make('span', 'fk-muted', task ? '任务执行中，结束后自动重新检查' : ['ready', 'missing', 'unknown'].filter(count).map(status => DATA[status][0]+' '+count(status)).join('，')),
          button('一键准备', () => startPrepare(todo, true), {primary: true, disabled: locked() || !todo.length}),
          button(checking ? '正在检查' : '重新检查', loadData, {disabled: checking || locked()}));
        const rows = make('ul', 'fk-items');
        for (const item of data) {
          const row = make('li', 'fk-item'), words = make('div', 'fk-item-text');
          words.append(make('span', '', item.name));
          const needs = list(item.needs).map(id => data.find(other => other.id === id)?.name || id);
          for (const line of [item.detail, item.help, needs.length ? '依赖：'+needs.join('、') : '']) if (line) words.append(make('small', '', line));
          row.append(tag(lookup(DATA, item.status, DATA.unknown)), words);
          if (todo.includes(item)) row.append(button('准备', () => startPrepare([item]), {disabled: locked()}));
          rows.append(row);
        }
        if (!data.length) return [head, note('没有登记需要准备的数据。')];
        const box = make('details', 'fk-steps');
        box.open = count('ready') !== data.length; // 都具备时收起，把位置让给流程
        box.append(make('summary', '', '逐项查看'), rows);
        return [head, box];
      });
    }
    function renderList() {
      paint(groupsBox, [overview.groups, query, flowId], () => {
        const matches = (group, flow) => [group.name, flow.id, flow.name, flow.summary].some(value => text(value).toLowerCase().includes(query));
        const nodes = [];
        for (const group of list(overview.groups)) {
          const found = list(group.flows).filter(flow => matches(group, flow));
          if (!found.length) continue;
          nodes.push(make('h3', 'fk-group', text(group.name)+'（'+found.length+'）'));
          for (const flow of found) {
            const item = make('button', 'fk-flow'+(flow.id === flowId ? ' is-current' : ''));
            item.type = 'button';
            if (flow.id === flowId) item.setAttribute('aria-current', 'true');
            item.append(make('span', '', flow.name));
            if (flow.blocked) item.append(tag(['暂不可用', 'warn']));
            item.addEventListener('click', () => {
              if (flow.id !== flowId && outcome) closeOutcome(); // 换流程就收起上一次的结果，免得两条混在一起看；记录里都能找回
              flowId = flow.id;
              render();
              if (root.matchMedia?.('(max-width:820px)').matches) detail.scrollIntoView?.({block: 'start'});
            });
            nodes.push(item);
          }
        }
        return nodes.length ? nodes : [note(query ? '没有符合搜索的流程。' : '还没有登记流程。')];
      });
    }
    function renderDetail() {
      const flow = current();
      detail.hidden = !flow;
      if (!flow) return;
      const status = id => data?.find(item => item.id === id)?.status;
      paint(infoBox, [flow, list(flow.needs).map(need => status(need.id))], () => {
        const nodes = [make('h2', 'fk-title', flow.name), flow.summary && note(flow.summary)];
        if (list(flow.needs).length) {
          const needs = make('div', 'fk-row');
          needs.append(make('span', 'fk-muted', '需要的数据'));
          for (const need of flow.needs) {
            const known = lookup(DATA, status(need.id), null);
            needs.append(tag([text(need.name)+(known ? ' · '+known[0] : ''), known?.[1]]));
          }
          nodes.push(needs);
        }
        if (list(flow.steps).length) {
          const box = make('details', 'fk-steps'), names = make('ol');
          box.open = true;
          names.append(...flow.steps.map(title => make('li', '', title)));
          box.append(make('summary', '', '步骤（'+flow.steps.length+' 步）'), names);
          nodes.push(box);
        }
        return nodes;
      });
      paint(formBox, [flow.id, flow.params], () => buildForm(flow));
      paint(actionBox, [flow.id, flow.blocked, chosen, locked(), environment?.state], () => {
        const why = flow.blocked ? '现在不能执行：'+flow.blocked : !chosen ? '请先选择'+subjectLabel()+'。' : task ? '有任务还没有结束，结束后才能再执行。' : '';
        const disabled = Boolean(why) || asking, row = make('div', 'fk-row');
        row.append(button('一键跑完', () => startFlow(false), {disabled, primary: true}), button('逐步执行', () => startFlow(true), {disabled}));
        return [row, why && note(why, flow.blocked ? 'bad' : 'warn')];
      });
    }
    function buildForm(flow) {
      fields = new Map();
      if (!typed.has(flow.id)) typed.set(flow.id, new Map());
      const values = typed.get(flow.id);
      return list(flow.params).map(param => {
        const label = make('label', 'fk-field'), choice = param.type === 'choice';
        const input = make(choice ? 'select' : 'input'), error = make('small', 'fk-error');
        const initial = values.get(param.key) ?? text(param.default);
        if (choice) {
          const options = list(param.options);
          const known = options.some(item => text(item.value) === initial);
          for (const item of [...(known ? [] : [{value: '', label: '请选择'}]), ...options]) {
            const option = make('option', '', item.label);
            option.value = text(item.value);
            input.append(option);
          }
          input.value = known ? initial : '';
        } else {
          input.type = 'text';
          input.autocomplete = 'off';
          if (param.type !== 'text') input.inputMode = param.type === 'amount' ? 'decimal' : 'numeric';
          input.value = initial;
        }
        input.addEventListener(choice ? 'change' : 'input', () => { values.set(param.key, input.value); error.textContent = ''; });
        label.append(make('span', '', text(param.label)+(param.required === false ? '（选填）' : '')), input);
        if (param.help) label.append(make('small', 'fk-muted', param.help));
        label.append(error);
        fields.set(param.key, {input, error});
        return label;
      });
    }

    /* ---------- 执行区 ---------- */
    function renderRun() {
      const shown = task || outcome;
      runPanel.hidden = !shown;
      if (!shown) { drawn = null; return; }
      const waiting = task?.live?.waiting && task.status !== 'cancel_requested' ? task.live.waiting : null;
      runPanel.className = 'fk-panel fk-run'+(waiting ? ' is-waiting' : '');
      if (task) renderTask(waiting); else renderOutcome();
      renderRunBody();
    }
    /* 执行区顶部始终是三行：名称和状态、现在到哪了、按钮。每个状态高度一样，按钮留在原位，过程中不闪不跳。 */
    const runTitle = item => make('strong', '', item.name+(item.subjectName ? ' · '+item.subjectName : ''));
    const headline = (content, tone) => make('p', 'fk-next'+(tone ? ' is-'+tone : ''), content);
    function renderTask(waiting) {
      const {jobId, status, submitting, unconfirmed, trouble, problem, finishing, skip, kind} = task;
      const running = list(task.live?.steps).find(isRunning)?.label;
      const lost = task.failures >= 3, replaying = Boolean(skip), cancelling = status === 'cancel_requested';
      paint(runHead, ['task', task.requestId, jobId, status, submitting, unconfirmed, trouble, problem, finishing, waiting, running, lost, acting, replaying], () => {
        const head = make('div', 'fk-row'), actions = make('div', 'fk-row fk-run-actions');
        const state = submitting ? '正在提交' : unconfirmed ? '提交结果未确认' : finishing ? '正在整理结果'
          : waiting ? '等你继续' : replaying ? '正在执行' : lookup(ACTIVE, status, '正在读取进度');
        head.append(runTitle(task), tag([state, unconfirmed || waiting ? 'warn' : 'busy']));
        const nodes = [head, headline(waiting ? '下一步：'+text(waiting.title) : unconfirmed ? '需要你确认' : cancelling ? '正在取消' : running ? '正在执行：'+running
          : finishing ? '正在整理结果' : kind === 'prepare' ? '正在准备数据' : '正在准备执行')];
        for (const problemText of [unconfirmed, trouble, problem]) if (problemText) nodes.push(note(problemText, 'warn'));
        if (waiting) {
          actions.append(button('继续下一步', () => advance('next'), {primary: true, disabled: acting}),
            button('剩下的一口气跑完', () => advance('rest'), {disabled: acting}));
        } else if (unconfirmed) actions.append(button('确认提交结果', send, {primary: true}));
        else actions.append(make('span', 'fk-busy', replaying ? '正在显示…' : cancelling ? '正在取消…' : '正在执行…'));
        const last = make('div', 'fk-row fk-run-last');
        if (replaying) last.append(make('span', 'fk-muted', '已经跑完，正在逐步显示'), button('直接看结果', skip));
        else if (jobId && !finishing) last.append(button('取消', cancel, {disabled: acting || cancelling}));
        if (unconfirmed || lost) last.append(button('不再跟踪', abandon));
        actions.append(last);
        nodes.push(actions);
        return nodes;
      });
    }
    /* 没有复核信息时，用步骤本身给结论。 */
    function conclusion({result, title}) {
      const subs = list(result?.subs), status = result && steps.statusOf(result);
      const stop = subs.find(step => step.status === 'failed') || subs.find(step => step.status === 'incomplete' && step.executed !== false);
      if (stop) return '停在“'+text(stop.label)+'”';
      return status === 'passed' && subs.length ? '全部步骤通过' : title;
    }
    function renderOutcome() {
      const {title, tone, message, jobId, record} = outcome, spent = steps.duration(outcome.result?.durationMs);
      paint(runHead, ['outcome', outcome.name, title, message, jobId, record?.id], () => {
        const head = make('div', 'fk-row'), actions = make('div', 'fk-row fk-run-actions'), last = make('div', 'fk-row fk-run-last');
        head.append(runTitle(outcome), tag([title, tone]), make('span', 'fk-muted', spent && '用时 '+spent));
        if (record) actions.append(button('看复核信息 ↓', () => scrollTo(records.card, 'start'), {primary: true}), make('span', 'fk-muted', record.actual));
        last.append(button('关闭', () => { closeOutcome(); render(); }));
        actions.append(last);
        return [head, headline(record?.headline || conclusion(outcome), record?.tone || tone), message && note(message, tone), actions];
      });
    }
    function renderRunBody() {
      const shown = task || outcome;
      if (shown.kind === 'prepare') {
        const items = list(outcome?.result?.items ?? task?.progress);
        drawn = null;
        paint(runBody, ['prepare', items], () => {
          const rows = make('ul', 'fk-items');
          for (const item of items) {
            const row = make('li', 'fk-item'), words = make('div', 'fk-item-text');
            words.append(make('span', '', text(item.name) || item.id));
            if (item.detail) words.append(make('small', '', item.detail));
            row.append(tag(lookup(PREPARE, item.status, lookup(PREPARE, {true: 'passed', false: 'failed'}[item.ok], PREPARE.incomplete))), words);
            rows.append(row);
          }
          return items.length ? [rows] : [];
        });
        return;
      }
      const source = task ? task.live : outcome.lastSeen;
      const live = !outcome?.result;
      if (live && !list(source?.steps).length) { drawn = null; paint(runBody, ['empty', Boolean(task)], () => [task && note('步骤马上显示在这里。')]); return; }
      const item = live ? {id: shown.flowId, hasEvidence: source.hasEvidence, subs: source.steps.map(liveStep)} : outcome.result;
      const key = steps.formatExact([shown.jobId, live, item], 0);
      if (drawn?.key === key) return;
      const rows = new Map(list(item.subs).map(step => [text(step.stepId), steps.formatExact([step, item.hasEvidence], 0)]));
      const next = {key, live, rows, jobId: shown.jobId, node: renderSteps(item, live ? shown.jobId : null)};
      if (drawn?.jobId === shown.jobId) carryOver(drawn, next);
      drawn = next;
      painted.delete(runBody);
      runBody.replaceChildren(next.node);
    }
    /* 步骤组件按历史编号读报文；执行中还没有历史编号，这里把同样的请求转到实时接口。
     * 占位编号设为不可枚举，不会出现在原始 JSON 里。 */
    function renderSteps(item, jobId) {
      if (!jobId) return steps.renderCase(item, {fetcher, heading: false});
      const running = new Set(list(task?.live?.steps).filter(isRunning).map(step => step.stepId));
      Object.defineProperty(item, 'caseResultId', {value: '1', enumerable: false});
      const node = steps.renderCase(item, {heading: false, fetcher: (url, init) => fetcher('/api/flows/live-evidence?job='+encodeURIComponent(jobId)+
        '&step='+encodeURIComponent(new URLSearchParams(url.split('?')[1]).get('step')), init)});
      for (const [id, row] of rowsOf(node)) {
        if (!running.has(id)) continue;
        const badge = row.querySelector('.step-badge');
        badge.className = 'step-badge fk-running';
        badge.textContent = '执行中';
      }
      return node;
    }

    restore();
    render();
    records.refresh();
    refresh();
    return {
      refresh,
      stop() {
        stopped = true;
        root.clearTimeout(taskTimer);
        root.clearTimeout(environmentTimer);
        for (const type of ['wheel', 'touchmove']) root.removeEventListener?.(type, letGo);
      },
    };
  }

  const api = {mount, readParam};
  root.FlowKit = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(globalThis);
