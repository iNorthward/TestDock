/* 从运行历史重跑：检查、提示、确认、提交、跟踪。依赖 step-timeline.js，须在它之后加载。
 * 不读页面全局变量和元素 ID：请求、轮询、确认弹窗、存储和执行后的回调由页面传入。 */
(function (root) {
  'use strict';
  const steps = typeof module !== 'undefined' && module.exports ? require('./step-timeline.js') : root.StepTimeline;
  const PROGRESS = {queued: '等待执行', running: '正在执行', cancel_requested: '正在取消'};

  /* 后台任务记录转成案例结果。 */
  function jobResult(job) {
    if (job.resultExpired === true) {
      return {ok: null, status: 'incomplete', resultExpired: true,
        error: job.error || '执行结果已过期，请核验业务状态后再决定是否重新执行。'};
    }
    return job.result || {ok: null, status: job.status, error: job.error};
  }

  const FORGET_PROMPT = '这次重跑可能已经执行。停止跟踪后请到运行历史和业务系统核实。确认不再跟踪？';
  const newRequestId = () => root.crypto?.randomUUID?.() || Date.now().toString(36)+'-'+Math.random().toString(36).slice(2);

  /* 提交一次重跑。返回 {executionId}、{rejected: 原因}（服务明确拒绝，没有执行）
   * 或 {unconfirmed: 原因}（不知道有没有提交成功）。
   * retry 表示同一请求以前发出过但没有确认：这时的 4xx 只说明这次没被受理，不能证明上次没有执行。 */
  async function submitRerun(fetcher, body, {retry = false} = {}) {
    let reply;
    try {
      reply = await steps.request(fetcher, '/api/history/rerun', {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: steps.formatExact(body, 0)});
    } catch (error) { reply = {ok: false, status: 0, error: error.message}; }
    if (reply.ok && typeof reply.data?.executionId === 'string' && reply.data.executionId) return {executionId: reply.data.executionId};
    if (!reply.ok && reply.status >= 400 && reply.status < 500) {
      const reason = reply.error || 'HTTP '+reply.status;
      return retry ? {unconfirmed: '无法确认上次是否已执行，请刷新页面后重试，或到运行历史和业务系统核实（服务返回：'+reason+'）'} : {rejected: reason};
    }
    return {unconfirmed: '没有确认是否提交成功'+(reply.error ? '（'+reply.error+'）' : '')};
  }

  /* 逐个提交用：每条记录一个 requestId，没有确认前原样保留请求，刷新页面后再次提交仍沿用。 */
  function createSubmitter({fetcher, confirm, storage, storageKey = 'platform.historyRerunBatch', newId = newRequestId}) {
    let sent = {};
    try { sent = steps.parseExact(storage?.getItem(storageKey) || '{}') || {}; } catch (_) { /* 内容损坏时按没有处理 */ }
    const save = () => { try { storage?.setItem(storageKey, steps.formatExact(sent, 0)); } catch (_) { /* 只在本页内有效 */ } };
    async function submit(caseId, request) {
      const key = String(request.caseResultId), retry = Boolean(sent[key]?.body);
      if (!retry) sent[key] = {caseId, body: {...request, requestId: newId()}};
      save();
      const reply = await submitRerun(fetcher, sent[key].body, {retry});
      if (!reply.unconfirmed) { delete sent[key]; save(); }
      return reply;
    }
    /* 不再跟踪：清掉编号，只留一个标记。标记跟着这条历史记录走，案例有了新记录自然失效。 */
    async function abandon(caseResultId) {
      if (!await confirm(FORGET_PROMPT)) return false;
      sent[String(caseResultId)] = {abandoned: true};
      save();
      return true;
    }
    return {submit, abandon,
      isAbandoned: caseResultId => sent[String(caseResultId)]?.abandoned === true,
      unconfirmed: () => Object.values(sent).filter(entry => entry.body).map(entry => ({caseId: entry.caseId, caseResultId: entry.body.caseResultId}))};
  }

  /* 每次点击生成一个 requestId。提交结果没有确认前，重试和刷新页面都沿用它，避免重复执行。
   * onState(state) 用于刷新界面；onFinished(result) 每次执行结束只调用一次。 */
  function createRerun({fetcher, poll, confirm, storage, storageKey = 'platform.historyRerun', newId,
                        onState = () => {}, onFinished = () => {}}) {
    const identify = newId || newRequestId;
    let busy = false, pending = null, cancelling = false;
    const state = {phase: 'idle', caseId: '', message: '', notes: [], result: null, cancellable: false};
    const emit = () => onState({...state});
    const set = (phase, message = '', result = null) => {
      Object.assign(state, {phase, message, result, cancellable: phase === 'running' && !cancelling});
      emit();
    };
    const save = () => {
      try {
        if (pending) storage?.setItem(storageKey, steps.formatExact(pending, 0)); else storage?.removeItem(storageKey);
      } catch (_) { /* 存不了就只在本页内有效 */ }
    };
    const settle = () => { pending = null; save(); };
    async function exclusive(work) {
      if (busy) return false;
      busy = true;
      let result;
      try { result = await work(); } catch (error) { set('failed', error.message); }
      busy = false;
      emit();
      if (result) await onFinished(result);
      return true;
    }

    async function watch() {
      cancelling = false;
      set('running', '等待执行');
      let job;
      try {
        job = await poll(steps.exactFetch(fetcher), '/api/execution/job?id='+encodeURIComponent(pending.jobId), {
          onProgress: (current, seconds) => set('running', (PROGRESS[current.status] || '正在收尾')+
            (seconds ? '，已等待 '+steps.duration(seconds*1000) : '')),
        });
      } catch (error) { set('lost', error.message); return null; }
      const result = jobResult(job);
      state.notes = pending.notes || [];
      settle();
      set('done', (result.resultExpired ? result.error : '执行已结束：'+steps.statusText(result))+
        (result.historyError ? '。'+result.historyError : '')+
        (!result.runId && result.error && !result.resultExpired ? '。'+result.error : ''), result);
      return result;
    }
    /* 只发出取消请求；是否停下、停在哪一步，以任务最后的状态为准。 */
    async function cancel() {
      if (state.phase !== 'running' || cancelling) return false;
      const jobId = pending.jobId;
      cancelling = true;
      state.notes = pending.notes || [];
      set('running', '正在取消');
      let reply;
      try {
        reply = await steps.request(fetcher, '/api/execution/cancel', {method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({id: jobId})});
      } catch (error) { reply = {ok: false, error: error.message}; }
      if (!reply.ok && pending?.jobId === jobId) {
        cancelling = false;
        // 进度每次刷新都会改 message，失败原因放在 notes 里，留到再次点击或执行结束。
        state.notes = [...state.notes, '取消没有成功'+(reply.error ? '（'+reply.error+'）' : '')+'，案例仍在执行，可以再点一次。'];
        if (state.phase === 'running') set('running', state.message);
      }
      return reply.ok;
    }
    async function submit() {
      set('submitting', '正在提交');
      const retry = Boolean(pending.sent);
      pending.sent = true;
      save();
      const reply = await submitRerun(fetcher, pending.body, {retry});
      if (reply.executionId) {
        pending.jobId = reply.executionId;
        save();
        return watch();
      }
      if (reply.rejected) {
        settle();
        set('failed', '没有执行：'+reply.rejected);
      } else set('unconfirmed', reply.unconfirmed+'。重试不会重复执行。');
      return null;
    }
    function start(caseResultId, caseId) {
      if (pending) return Promise.resolve(false);
      return exclusive(async () => {
        state.caseId = caseId; state.notes = [];
        const body = {caseResultId, requestId: identify()};
        set('checking', '正在检查能否重跑');
        const check = await steps.getExact(fetcher, '/api/history/rerun-check?caseResultId='+encodeURIComponent(String(caseResultId)));
        // 只有“上次结果不明”可以由使用人确认后放行；其他原因（包括没有拒绝码的）一律不提交。
        const onlyUnknown = check.needsAcknowledge === true && check.code === 'UNKNOWN_OUTCOME';
        if (check.allowed !== true && !onlyUnknown) {
          set('failed', '不能重跑：'+(check.reason || check.code || '服务没有说明原因'));
          return null;
        }
        state.caseId = check.caseId || caseId;
        if (check.codeChanged) state.notes.push('案例代码后来改过，这次用的是现在的版本。');
        else if (check.codeChanged === null) state.notes.push('无法确认案例代码是否改过，这次用的是现在的版本。');
        const extra = state.notes.map(note => '\n'+note).join('');
        if (check.needsAcknowledge) {
          const accepted = await confirm((check.reason || '上次没有跑完，操作结果不明。')+
            '\n\n请先去业务系统核对原操作，确认上次有没有生效。\n已经核对过原操作，仍要重跑 '+state.caseId+'？'+extra);
          if (!accepted) { set('cancelled', '已取消。请先核对原操作，再决定是否重跑。'); return null; }
          body.acknowledgeUnknown = true;
        }
        if (check.requiresLive) {
          const options = check.options && Object.keys(check.options).length ? '\n沿用当时的参数：'+steps.formatExact(check.options, 0) : '';
          if (!await confirm('重跑会写入数据，并产生新的业务记录。确认重跑 '+state.caseId+'？\n当前环境：'+(check.environment || '没有说明')+options+extra)) {
            set('cancelled', '已取消，没有执行。');
            return null;
          }
          body.confirmLive = state.caseId;
        }
        pending = {caseId: state.caseId, body, notes: state.notes};
        return submit();
      });
    }
    const resume = () => pending ? exclusive(() => pending.jobId ? watch() : submit()) : Promise.resolve(false);
    async function forget() {
      if (busy || !pending) return false;
      if (!await confirm(FORGET_PROMPT)) return false;
      if (busy || !pending) return false;
      settle();
      set('cancelled', '已停止跟踪，请到运行历史核实结果。');
      return true;
    }
    function restore() {
      if (busy || pending) return;
      try {
        const saved = steps.parseExact(storage?.getItem(storageKey) || 'null');
        if (typeof saved?.body?.requestId !== 'string' || !saved.body.caseResultId) return;
        pending = {...saved, sent: true};
      } catch (_) { return; }
      state.caseId = pending.caseId; state.notes = pending.notes || [];
      set(pending.jobId ? 'lost' : 'unconfirmed', '上次重跑的结果还没有确认。继续查询不会重复执行。');
    }
    return {start, resume, cancel, forget, restore, dismiss: () => { if (!busy && !pending) set('idle'); },
      isLocked: () => busy || Boolean(pending)};
  }

  /* 重跑进度条。返回 {node, update(state)}，页面把 onState 接到 update。 */
  function createView({onResume, onForget, onDismiss, onCancel}) {
    const make = (tag, className, text) => {
      const node = root.document.createElement(tag);
      node.className = className;
      if (text !== undefined) node.textContent = text;
      return node;
    };
    const button = (text, action) => {
      const node = make('button', 'btn small', text);
      node.type = 'button';
      node.addEventListener('click', action);
      return node;
    };
    const node = make('div', 'rerun-view');
    node.setAttribute('role', 'status');
    node.hidden = true;
    const text = make('div', 'rerun-text'), actions = make('div', 'rerun-actions');
    node.append(text, actions);
    let shown = '';
    function update(state) {
      node.hidden = state.phase === 'idle';
      node.className = 'rerun-view is-'+state.phase;
      text.replaceChildren(make('strong', '', '重跑 '+state.caseId), make('span', '', state.message),
        ...state.notes.map(note => make('span', 'step-muted', note)));
      const wanted = state.phase === 'unconfirmed' || state.phase === 'lost'
        ? [[state.phase === 'lost' ? '恢复查询' : '重试', onResume], ['不再跟踪', onForget]]
        : ['done', 'failed', 'cancelled'].includes(state.phase) ? [['关闭', onDismiss]]
          : state.cancellable && onCancel ? [['取消任务', onCancel]] : [];
      // 进度每次刷新都会走到这里；按钮没变就不重建，否则会丢焦点、点不中。
      const key = wanted.map(([label]) => label).join();
      if (key !== shown) actions.replaceChildren(...wanted.map(([label, action]) => button(label, action)));
      shown = key;
    }
    return {node, update};
  }

  /* 批量重跑失败案例前的确认：先报数量，写数据的再单独确认；不同意写数据时只留只读案例。 */
  async function confirmBatch(items, {writes, confirm, environment}) {
    if (!items.length) return [];
    const writing = items.filter(writes), reading = items.filter(item => !writes(item));
    const where = '\n当前环境：'+(environment || '没有说明');
    if (!await confirm('将重跑 '+items.length+' 个失败案例：只读 '+reading.length+' 个，写数据 '+writing.length+' 个。\n沿用每个案例上次的参数，会产生新的业务记录。继续？'+where)) return [];
    if (!writing.length) return items;
    const accepted = await confirm('以下 '+writing.length+' 个案例会写入数据：\n'+writing.map(item => item.id).join('\n')+
      where+'\n\n确认执行？'+(reading.length ? '取消则只重跑 '+reading.length+' 个只读案例。' : ''));
    return accepted ? items : reading;
  }

  /* 逐个重跑。run(item) 返回 {result}、{rejected} 或 {unconfirmed}：拒绝的记下原因后继续，结果没有确认的立刻停下。
   * skipped 是事先排除的案例 [{id, reason}]。返回 {complete, message}。 */
  async function runBatch(items, {run, skipped = []}) {
    const left = [...skipped], count = {passed: 0, failed: 0, other: 0};
    let stopped = '';
    for (const [index, item] of items.entries()) {
      const outcome = await run(item);
      if (outcome.rejected) { left.push({id: item.id, reason: outcome.rejected}); continue; }
      const result = outcome.result;
      if (result?.code && !result.runId) { left.push({id: item.id, reason: result.error || result.code}); continue; }
      const cancelled = result && (result.executionStatus || result.status) === 'cancelled';
      if (result && !result.resultExpired) {
        const status = steps.statusOf(result);
        count[status === 'passed' || status === 'failed' ? status : 'other']++;
      }
      if (!result || result.resultExpired || cancelled) {
        stopped = '重跑停在 '+item.id+(cancelled ? '（已取消）' : '：'+(outcome.unconfirmed || result?.error || '结果没有确认'))+
          '，还有 '+(items.length-index-1)+' 个没有执行。';
        break;
      }
    }
    const message = stopped+'重跑 '+(count.passed+count.failed+count.other)+' 个：通过 '+count.passed+' 个，仍失败 '+count.failed+' 个'+
      (count.other ? '，未完成 '+count.other+' 个' : '')+
      (left.length ? '。跳过 '+left.length+' 个：'+left.map(item => item.id+'（'+item.reason+'）').join('；') : '');
    return {complete: !stopped && !left.length && !count.failed && !count.other, message};
  }

  const api = {submitRerun, createSubmitter, runBatch, createRerun, createView, confirmBatch, jobResult};
  root.HistoryRerun = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(globalThis);
