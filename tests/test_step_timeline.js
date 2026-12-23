const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const steps = require('../assets/flow-steps/step-timeline.js');
const rerunModule = require('../assets/flow-steps/history-rerun.js');
const execution = require('../assets/execution-client.js');

/* 最小 DOM：只有组件用到的能力；任何拼 HTML 的写法直接报错。 */
class Node {
  constructor(tag) { this.tagName = tag; this.children = []; this.listeners = {}; this.attributes = {}; this.className = ''; this.text = ''; this.isOpen = false; }
  set innerHTML(_) { throw new Error('不允许拼 HTML'); }
  get innerHTML() { throw new Error('不允许拼 HTML'); }
  insertAdjacentHTML() { throw new Error('不允许拼 HTML'); }
  set textContent(value) { this.children = []; this.text = String(value); }
  get textContent() { return this.text+this.children.map(child => child.textContent).join(''); }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.text = ''; this.children = nodes; }
  setAttribute(key, value) { this.attributes[key] = value; }
  addEventListener(type, listener) { (this.listeners[type] ||= []).push(listener); }
  get open() { return this.isOpen; }
  set open(value) { if (this.isOpen !== Boolean(value)) { this.isOpen = Boolean(value); this.fire('toggle'); } }
  fire(type) { return Promise.all((this.listeners[type] || []).map(listener => listener({}))); }
  all(match, found = []) { for (const child of this.children) { if (match(child)) found.push(child); child.all(match, found); } return found; }
  byClass(name) { return this.all(node => node.className.split(' ').includes(name)); }
  byTag(name) { return this.all(node => node.tagName === name); }
}
globalThis.document = {createElement: tag => new Node(tag)};

const settle = async () => { for (let i = 0; i < 20; i++) await new Promise(resolve => setImmediate(resolve)); };
const reply = (payload, status = 200) => {
  const text = typeof payload === 'string' ? payload : JSON.stringify(payload);
  return {status, ok: status >= 200 && status < 300, text: async () => text, json: async () => JSON.parse(text)};
};
/* 像浏览器一样：先触发 summary 的 click，再切换 details。 */
async function clickSummary(details) { await details.children[0].fire('click'); details.open = !details.open; await settle(); }
const button = (node, text) => node.byTag('button').find(item => item.textContent === text);
const flowCase = (extra = {}) => ({
  id: 'DEMO-E01', ok: false, status: 'failed', durationMs: 65000, caseResultId: 7, hasEvidence: true,
  subs: [
    {label: '准备账号', ok: true, status: 'passed', kind: 'setup', stepId: 'S01', durationMs: 320},
    {label: '准备配置', ok: true, status: 'passed', kind: 'setup', stepId: 'S02', durationMs: 1500},
    {label: '提交', ok: true, status: 'passed', kind: 'step', stepId: 'S03', durationMs: 1000},
    {label: '审核', ok: false, status: 'failed', kind: 'step', stepId: 'S04', detail: '状态不一致'},
    {label: '核对', ok: null, status: 'incomplete', kind: 'step', stepId: 'S05', detail: '前面的步骤未通过，本步未执行'},
    {label: '附加检查', ok: null, status: 'skipped', kind: 'step', stepId: 'S06', detail: '没有配置'},
    {label: '收尾', ok: null, status: 'incomplete', kind: 'step', stepId: 'S07', detail: '连接断开'},
  ], ...extra});

test('每种状态都有各自的文字和符号，失败原因可见，时长可读', () => {
  const node = steps.renderCase(flowCase());
  const rows = node.byClass('step-item').map(item => item.children[0].textContent);
  assert.deepEqual(rows, ['S01准备账号✓通过320 毫秒', 'S02准备配置✓通过1.5 秒', 'S03提交✓通过1.0 秒', 'S04审核✕失败',
    'S05核对○未执行', 'S06附加检查–已跳过', 'S07收尾!未完成']);
  assert.match(node.textContent, /失败原因：状态不一致/);
  assert.match(node.textContent, /未完成原因：连接断开/);
  assert.match(node.textContent, /业务步骤 1\/5 通过/);
  assert.match(node.textContent, /用时 1 分 5 秒/);
});

test('状态与 ok 矛盾时按失败显示，不会显示成通过', () => {
  assert.equal(steps.statusOf({ok: null, status: 'passed'}), 'failed');
  assert.equal(steps.statusOf({ok: false, status: 'incomplete', detail: '本步未执行'}), 'failed');
  assert.equal(steps.statusOf({ok: null}), 'incomplete');
  assert.equal(steps.statusOf({ok: true, status: 'constructor'}), 'passed');
});

test('准备步骤收在一组：全部通过时折叠，有问题时展开', () => {
  const passed = steps.renderCase(flowCase()).byClass('step-group');
  assert.equal(passed.length, 1);
  assert.equal(passed[0].open, false);
  assert.match(passed[0].children[0].textContent, /准备步骤 2 步全部通过/);
  const item = flowCase();
  item.subs[1] = {...item.subs[1], ok: false, status: 'failed', detail: '配置缺失'};
  const broken = steps.renderCase(item).byClass('step-group')[0];
  assert.equal(broken.open, true);
  assert.match(broken.children[0].textContent, /1\/2 通过/);
});

test('只有第一个失败步骤醒目并展开；没有失败时是第一个未完成步骤', () => {
  const item = flowCase();
  item.subs[6] = {...item.subs[6], ok: false, status: 'failed'};
  const failed = steps.renderCase(item);
  assert.deepEqual(failed.byClass('step-item').filter(row => row.open).map(row => row.children[0].textContent), ['S04审核✕失败']);
  assert.equal(failed.byClass('is-first-problem').length, 1);
  const waiting = flowCase({ok: null, status: 'incomplete'});
  waiting.subs = [waiting.subs[2], waiting.subs[4], waiting.subs[6]];
  assert.deepEqual(steps.renderCase(waiting).byClass('is-first-problem').map(row => row.children[0].textContent), ['S07收尾!未完成']);
});

test('没有步骤编号的旧结果按检查项显示，不编号、不分组、不请求报文', async () => {
  let calls = 0;
  const node = steps.renderCase({id: 'OLD-01', ok: false, status: 'failed', hasEvidence: false, caseResultId: 3,
    subs: [{label: '返回码', ok: true, status: 'passed'}, {label: '余额', ok: false, status: 'failed', detail: '不一致'}]}, {fetcher: async () => { calls++; }});
  assert.equal(node.byClass('step-number').length, 0);
  assert.equal(node.byClass('step-group').length, 0);
  assert.match(node.textContent, /检查项 1\/2 通过/);
  assert.match(node.textContent, /这次运行没有留存步骤报文/);
  for (const row of node.byClass('step-item')) await clickSummary(row);
  assert.equal(calls, 0);
  const single = steps.renderCase({id: 'ONE', ok: true, status: 'passed', subs: [{label: '返回码', ok: true, status: 'passed'}]});
  assert.equal(single.byClass('step-item').length, 1);
  assert.match(steps.renderCase({id: 'EMPTY', ok: null, status: 'incomplete', error: '服务未启动'}).textContent, /服务未启动.*没有步骤明细/);
});

test('点开步骤才请求报文，默认展开的失败步骤也不自动请求，再次点开不重复请求', async () => {
  const calls = [];
  let release;
  const node = steps.renderCase(flowCase(), {fetcher: url => { calls.push(url); return new Promise(resolve => { release = resolve; }); }});
  await settle();
  assert.deepEqual(calls, []);
  const row = node.byClass('step-item')[2];
  await clickSummary(row);
  assert.deepEqual(calls, ['/api/history/step-evidence?caseResultId=7&step=S03']);
  assert.match(row.textContent, /正在读取请求和响应/);
  release(reply({ok: true, data: {step: 'S03', truncated: true, items: [
    {sequence: 1, method: 'POST', path: '/demo/submit', params: {page: 1}, request: {a: 1}, httpStatus: 200, response: {done: true}, startedAt: '10:00:00'},
    {sequence: 2, method: 'GET', path: '/demo/query', request: null, httpStatus: null, response: null},
    {sequence: 3, method: 'GET', path: '/demo/empty', httpStatus: 204, response: null}]}}));
  await settle();
  const exchanges = row.byClass('step-exchange').map(item => item.textContent);
  assert.match(exchanges[0], /#1POST\/demo\/submitHTTP 20010:00:00查询参数.*"page": 1.*请求.*"a": 1.*响应.*"done": true/s);
  assert.match(exchanges[1], /没有收到响应.*没有请求正文.*没有收到响应，这次操作的结果需要另行核实/);
  assert.match(exchanges[2], /HTTP 204.*响应正文为空/);
  assert.doesNotMatch(exchanges[2], /没有收到响应/);
  assert.match(row.textContent, /已截断/);
  await clickSummary(row); await clickSummary(row);
  assert.equal(calls.length, 1);
});

test('请求行损坏时只显示响应，并说明记录不全', async () => {
  const row = steps.renderCase(flowCase(), {fetcher: async () => reply({ok: true, data: {step: 'S03', truncated: false, skippedLines: 1, items: [
    {sequence: 5, kind: null, method: null, path: null, params: null, request: null, httpStatus: 200, response: {code: 0}, startedAt: null}]}})}).byClass('step-item')[2];
  await clickSummary(row);
  assert.match(row.textContent, /这次运行有 1 行报文记录损坏/);
  assert.match(row.textContent, /请求记录已损坏HTTP 200响应.*"code": 0/s);
  assert.doesNotMatch(row.textContent, /没有请求正文/);
});

test('没有留存时不发请求；404 显示服务给的原因；其他错误可以重试', async () => {
  let calls = 0;
  const none = steps.renderCase(flowCase({hasEvidence: false}), {fetcher: async () => { calls++; }}).byClass('step-item')[3];
  await clickSummary(none);
  assert.equal(calls, 0);
  assert.match(none.textContent, /这次运行没有留存步骤报文/);
  const unlinked = steps.renderCase(flowCase({caseResultId: undefined, hasEvidence: undefined}), {fetcher: async () => { calls++; }}).byClass('step-item')[2];
  await clickSummary(unlinked);
  assert.equal(calls, 0);
  assert.match(unlinked.textContent, /没有对应的运行历史记录/);

  const cleaned = steps.renderCase(flowCase(), {fetcher: async () => reply({ok: false, error: '步骤报文所在目录已清理'}, 404)}).byClass('step-item')[2];
  await clickSummary(cleaned);
  assert.match(cleaned.textContent, /目录已清理/);
  assert.equal(button(cleaned, '重试'), undefined);

  const answers = [() => { throw new Error('网络断开'); }, () => reply({ok: false, error: '服务内部错误'}, 500), () => reply('<html>', 200),
    () => reply({ok: true, data: {step: 'S03', items: [], truncated: false}})];
  const flaky = steps.renderCase(flowCase(), {fetcher: async () => answers.shift()()}).byClass('step-item')[2];
  await clickSummary(flaky);
  assert.match(flaky.textContent, /读取失败：网络断开/);
  await button(flaky, '重试').fire('click');
  assert.match(flaky.textContent, /读取失败：服务内部错误/);
  await button(flaky, '重试').fire('click');
  assert.match(flaky.textContent, /读取失败/);
  await button(flaky, '重试').fire('click');
  assert.match(flaky.textContent, /这一步没有接口请求记录/);
});

test('报文和步骤里的 HTML 只作为文字显示', async () => {
  const attack = '<img src=x onerror="globalThis.pwned=1"><script>globalThis.pwned=1</script>';
  const item = flowCase({id: attack, error: attack+'!'});
  item.subs[2] = {...item.subs[2], label: attack, detail: attack};
  const node = steps.renderCase(item, {fetcher: async () => reply({ok: true, data: {items: [
    {sequence: attack, method: attack, path: attack, params: attack, request: {a: attack}, httpStatus: 200, response: attack, startedAt: attack}]}})});
  await clickSummary(node.byClass('step-item')[2]);
  const raw = node.byClass('step-raw')[0]; raw.open = true;
  const tags = new Set(node.all(() => true).map(child => child.tagName));
  assert.ok(!tags.has('img') && !tags.has('script'));
  assert.ok(node.byTag('pre').some(pre => pre.textContent === attack));
  assert.equal(globalThis.pwned, undefined);
});

test('大整数和金额按原文显示，不经过浮点', async () => {
  const body = '{"ok":true,"data":{"items":[{"sequence":1,"method":"GET","path":"/demo","httpStatus":200,"request":null,'+
    '"response":{"id":9007199254740993,"amount":100.10,"big":123456789012345678.12345678,"text":"9007199254740993 \\" 1.00","n":-5}}]}}';
  const node = steps.renderCase(flowCase(), {fetcher: async () => reply(body)}).byClass('step-item')[2];
  await clickSummary(node);
  for (const value of ['"id": 9007199254740993,', '"amount": 100.10,', '"big": 123456789012345678.12345678,', '"text": "9007199254740993 \\" 1.00"', '"n": -5']) {
    assert.ok(node.textContent.includes(value), value);
  }
  assert.throws(() => steps.parseExact('[1.50.3]'), SyntaxError);
  assert.equal(steps.formatExact(steps.parseExact('{"a":1e400,"b":[0.1,1.0]}'), 0), '{"a":1e400,"b":[0.1,1.0]}');
  const item = steps.parseExact('{"id":"X","ok":true,"status":"passed","subs":[],"orderId":9007199254740993}');
  const raw = steps.renderCase(item).byClass('step-raw')[0]; raw.open = true;
  assert.match(raw.textContent, /"orderId": 9007199254740993/);
});

test('多条案例展开时才渲染步骤，首个失败案例默认展开', () => {
  const items = [{id: 'A', ok: true, status: 'passed', subs: []}, flowCase({id: 'B'}), flowCase({id: 'C'})];
  const node = steps.renderCases(items, {action: item => { const control = new Node('button'); control.textContent = '重跑 '+item.id; return control; }});
  assert.equal(node.byClass('step-timeline').length, 1);
  assert.deepEqual(node.byClass('step-case').map(row => row.children[0].open), [false, true, false]);
  assert.ok(button(node, '重跑 C'));
  node.byClass('step-case')[2].children[0].open = true;
  assert.equal(node.byClass('step-timeline').length, 2);
});

/* ---------- 重跑 ---------- */
function memory() {
  const values = new Map();
  return {values, getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, value), removeItem: key => values.delete(key)};
}
function harness({check = {}, submit, job, answers = [], storage = memory()} = {}) {
  const log = {posts: [], prompts: [], states: [], finished: [], polls: 0};
  let sequence = 0;
  const fetcher = async (url, init = {}) => {
    if (url.startsWith('/api/history/rerun-check')) {
      return reply({ok: true, data: {allowed: true, code: null, reason: '', caseId: 'DEMO-E01', requiresLive: false, needsAcknowledge: false,
        options: {}, codeChanged: false, environment: 'dev（http://127.0.0.1:1）', ...check}});
    }
    if (url === '/api/history/rerun') {
      const body = JSON.parse(init.body); log.posts.push(body);
      return submit ? submit(log.posts.length, body) : reply({ok: true, data: {ok: null, status: 'incomplete', pending: true, executionId: 'job-1'}});
    }
    log.polls++;
    return job ? job(log.polls) : reply({ok: true, data: {status: 'done', result: {id: 'DEMO-E01', ok: true, status: 'passed', runId: 12}}});
  };
  const flow = rerunModule.createRerun({fetcher, storage, newId: () => 'click-'+(++sequence),
    poll: (fetch, url, options) => execution.pollJob(fetch, url, {...options, wait: async () => {}}),
    confirm: message => { log.prompts.push(message); return answers.shift() ?? false; },
    onState: state => log.states.push(state), onFinished: result => log.finished.push(result)});
  return {flow, log, storage, last: () => log.states.at(-1)};
}

test('连点只提交一次，每次新的点击用新的 requestId', async () => {
  const {flow, log, last} = harness();
  const results = await Promise.all([flow.start(7, 'DEMO-E01'), flow.start(7, 'DEMO-E01'), flow.start(8, 'OTHER')]);
  assert.deepEqual(results, [true, false, false]);
  assert.deepEqual(log.posts, [{caseResultId: 7, requestId: 'click-1'}]);
  assert.equal(last().phase, 'done');
  assert.equal(flow.isLocked(), false);
  assert.deepEqual(log.finished.map(item => item.runId), [12]);
  await flow.start(7, 'DEMO-E01');
  assert.equal(log.posts[1].requestId, 'click-2');
});

test('提交结果未知时重试沿用同一个 requestId，刷新页面后也一样', async () => {
  const storage = memory();
  const submit = count => { if (count === 1) throw new Error('连接断开'); return count === 2 ? reply({ok: false, error: '服务内部错误'}, 500) : reply({ok: true, data: {executionId: 'job-1'}}); };
  const first = harness({storage, submit, check: {requiresLive: true}, answers: [true]});
  await first.flow.start(7, 'DEMO-E01');
  assert.equal(first.last().phase, 'unconfirmed');
  assert.equal(await first.flow.start(7, 'DEMO-E01'), false, '未确认前不能另起一次');
  await first.flow.resume();
  assert.equal(first.last().phase, 'unconfirmed');
  const second = harness({storage});
  second.flow.restore();
  assert.equal(second.log.posts.length, 0, '恢复时不自动提交');
  await second.flow.resume();
  const sent = [...first.log.posts, ...second.log.posts];
  assert.equal(sent.length, 3);
  for (const body of sent) assert.deepEqual(body, {caseResultId: 7, requestId: 'click-1', confirmLive: 'DEMO-E01'});
  assert.equal(storage.values.size, 0);
});

test('查询进度中断后只恢复查询，不重新提交', async () => {
  const {flow, log, last} = harness({job: count => { if (count <= 3) throw new Error('断网'); return reply({ok: true, data: {status: 'incomplete', result: {ok: null, status: 'incomplete', error: '执行前重新判断，未执行'}}}); }});
  await flow.start(7, 'DEMO-E01');
  assert.equal(last().phase, 'lost');
  await flow.resume();
  assert.equal(log.posts.length, 1);
  assert.equal(last().phase, 'done');
  assert.match(last().message, /未完成.*执行前重新判断，未执行/);
});

test('不允许时写明原因且不提交，没有拒绝码的拒绝也不能靠确认绕过', async () => {
  for (const check of [{allowed: false, code: 'CASE_MISSING', reason: '案例 DEMO-E01 已不存在'},
    {allowed: false, code: 'ENVIRONMENT_MISMATCH', reason: '历史：dev；当前：test', needsAcknowledge: true},
    {allowed: false, code: null, reason: '未开启执行', needsAcknowledge: true, requiresLive: true}]) {
    const {flow, log, last} = harness({check, answers: [true, true]});
    await flow.start(7, 'DEMO-E01');
    assert.equal(last().phase, 'failed');
    assert.ok(last().message.includes(check.reason));
    assert.deepEqual([log.posts, log.prompts], [[], []]);
  }
});

test('结果不明先提示查原单，写数据再确认一次，两次都同意才带上对应字段', async () => {
  const check = {allowed: false, code: 'UNKNOWN_OUTCOME', reason: '上次没有跑完', needsAcknowledge: true, requiresLive: true, codeChanged: true, options: {demo: {user: 'u-1'}}};
  for (const answers of [[false], [true, false]]) {
    const {flow, log, last} = harness({check, answers: [...answers]});
    await flow.start(7, 'DEMO-E01');
    assert.equal(last().phase, 'cancelled');
    assert.equal(log.posts.length, 0);
    assert.equal(log.prompts.length, answers.length);
  }
  const {flow, log, last} = harness({check, answers: [true, true]});
  await flow.start(7, 'DEMO-E01');
  assert.match(log.prompts[0], /先去业务系统核对原操作/);
  assert.match(log.prompts[1], /会写入数据.*当前环境：dev（http:\/\/127\.0\.0\.1:1）.*u-1.*现在的版本/s);
  assert.deepEqual(log.posts, [{caseResultId: 7, requestId: 'click-1', acknowledgeUnknown: true, confirmLive: 'DEMO-E01'}]);
  assert.match(last().notes.join(''), /现在的版本/);
});

test('服务明确拒绝时显示原因并结束，下一次点击是新的请求', async () => {
  const {flow, log, last} = harness({submit: count => count === 1 ? reply({ok: false, code: 'UNKNOWN_OUTCOME', error: '请先核对原操作'}, 409) : reply({ok: true, data: {executionId: 'job-1'}})});
  await flow.start(7, 'DEMO-E01');
  assert.equal(last().phase, 'failed');
  assert.match(last().message, /没有执行：请先核对原操作/);
  await flow.start(7, 'DEMO-E01');
  assert.deepEqual(log.posts.map(body => body.requestId), ['click-1', 'click-2']);
});

test('重跑提示条按阶段给出重试、恢复或关闭', async () => {
  const calls = [];
  const view = rerunModule.createView({onResume: () => calls.push('resume'), onForget: () => calls.push('forget'), onDismiss: () => calls.push('dismiss'),
    onCancel: () => calls.push('cancel')});
  const show = (phase, extra = {}) => view.update({phase, ...extra, caseId: 'DEMO-E01', message: '说明', notes: ['备注']});
  show('unconfirmed'); await button(view.node, '重试').fire('click');
  show('lost'); await button(view.node, '恢复查询').fire('click'); await button(view.node, '不再跟踪').fire('click');
  show('done'); await button(view.node, '关闭').fire('click');
  show('submitting'); assert.equal(view.node.byTag('button').length, 0);
  show('running', {cancellable: true});
  const cancel = button(view.node, '取消任务');
  show('running', {cancellable: true});
  assert.equal(button(view.node, '取消任务'), cancel, '进度刷新时按钮不重建，焦点和点击不丢');
  await cancel.fire('click');
  show('running', {cancellable: false}); assert.equal(view.node.byTag('button').length, 0);
  show('idle'); assert.equal(view.node.hidden, true);
  assert.deepEqual(calls, ['resume', 'resume', 'forget', 'dismiss', 'cancel']);
});

test('重跑中可以取消：只发一次请求，失败可再点，结果以任务最后状态为准', async () => {
  const cancels = [];
  let finish, refuse = true;
  const waiting = new Promise(resolve => { finish = resolve; });
  const fetcher = async (url, init) => {
    if (url === '/api/execution/cancel') {
      cancels.push(JSON.parse(init.body));
      return refuse ? reply({ok: false, error: '服务忙'}, 503) : reply({ok: true, data: {status: 'cancel_requested'}});
    }
    if (url.startsWith('/api/history/rerun-check')) return reply({ok: true, data: {allowed: true, caseId: 'DEMO-E01'}});
    if (url === '/api/history/rerun') return reply({ok: true, data: {executionId: 'job-9'}});
    return waiting;
  };
  const states = [];
  const active = rerunModule.createRerun({fetcher, poll: execution.pollJob, confirm: () => true, onState: state => states.push(state)});
  assert.equal(await active.cancel(), false, '没有在执行时不发请求');
  const done = active.start(7, 'DEMO-E01');
  await settle();
  assert.equal(states.at(-1).cancellable, true);
  assert.equal(await active.cancel(), false);
  assert.match(states.at(-1).notes.join(), /取消没有成功（服务忙），案例仍在执行，可以再点一次/);
  assert.equal(states.at(-1).cancellable, true);
  refuse = false;
  assert.deepEqual(await Promise.all([active.cancel(), active.cancel()]), [true, false]);
  assert.equal(states.at(-1).cancellable, false);
  assert.deepEqual(states.at(-1).notes, []);
  assert.equal(active.isLocked(), true, '任务真正停下之前仍锁住');
  finish(reply({ok: true, data: {status: 'cancelled', result: {ok: null, status: 'incomplete', executionStatus: 'cancelled', runId: 4}}}));
  await done;
  assert.equal(states.at(-1).phase, 'done');
  assert.equal(active.isLocked(), false);
  assert.deepEqual(cancels, [{id: 'job-9'}, {id: 'job-9'}]);
});

test('批量重跑先报数量，写数据的单独确认，不同意时只留只读案例', async () => {
  const items = [{id: 'R1'}, {id: 'W1', write: true}, {id: 'R2'}];
  const run = async (list, answers) => {
    const prompts = [];
    const picked = await rerunModule.confirmBatch(list, {environment: 'dev（http://127.0.0.1:1）', writes: item => Boolean(item.write), confirm: message => { prompts.push(message); return answers.shift(); }});
    return {ids: picked.map(item => item.id), prompts};
  };
  const all = await run(items, [true, true]);
  assert.deepEqual(all.ids, ['R1', 'W1', 'R2']);
  assert.match(all.prompts[0], /3 个失败案例：只读 2 个，写数据 1 个/);
  assert.match(all.prompts[1], /W1/);
  for (const prompt of all.prompts) assert.match(prompt, /当前环境：dev（http:\/\/127\.0\.0\.1:1）/);
  assert.deepEqual((await run(items, [true, false])).ids, ['R1', 'R2']);
  assert.deepEqual((await run(items, [false])).ids, []);
  assert.equal((await run([items[0]], [true])).prompts.length, 1);
});

test('组件不直接找页面元素，不拼 HTML', () => {
  for (const name of ['step-timeline.js', 'history-rerun.js', 'step-timeline.css']) {
    const source = fs.readFileSync(path.join(__dirname, '../assets/flow-steps', name), 'utf8');
    assert.doesNotMatch(source, /getElementById|querySelector|innerHTML|root\.fetch|window\./i, name);
  }
});

test('批量重跑：执行前被拦下的算跳过，取消和结果过期会停下，未完成单独计数', async () => {
  const run = outcomes => rerunModule.runBatch(Object.keys(outcomes).map(id => ({id})), {run: async item => outcomes[item.id]});
  const done = {result: {ok: true, status: 'passed', runId: 1}};
  const mixed = await run({A: done, B: {result: {ok: null, status: 'incomplete', code: 'CASE_MISSING', error: '案例已不存在'}}, C: {result: {ok: null, status: 'incomplete', runId: 2}}});
  assert.deepEqual(mixed, {complete: false, message: '重跑 2 个：通过 1 个，仍失败 0 个，未完成 1 个。跳过 1 个：B（案例已不存在）'});
  assert.match((await run({A: {result: {ok: null, status: 'cancelled'}}, B: done})).message, /^重跑停在 A（已取消），还有 1 个没有执行。重跑 1 个：.*未完成 1 个/);
  assert.match((await run({A: {result: {ok: null, status: 'incomplete', resultExpired: true, error: '结果已过期'}}, B: done})).message, /^重跑停在 A：结果已过期，还有 1 个没有执行。重跑 0 个/);
  assert.equal((await run({A: done})).complete, true);
});

test('没有确认的重跑重试时收到 4xx 仍是未确认并保留编号，刷新恢复的同样处理', async () => {
  const storage = memory();
  const first = harness({storage, submit: count => { if (count === 1) throw new Error('断网'); return reply({ok: false, error: '面板会话无效'}, 403); }});
  await first.flow.start(7, 'DEMO-E01');
  await first.flow.resume();
  const reloaded = harness({storage, submit: count => count === 1 ? reply({ok: false, error: '正在执行其他案例'}, 409) : reply({ok: true, data: {executionId: 'job-1'}})});
  reloaded.flow.restore();
  await reloaded.flow.resume();
  for (const {last, flow} of [first, reloaded]) {
    assert.equal(last().phase, 'unconfirmed');
    assert.match(last().message, /无法确认上次是否已执行，请刷新页面后重试，或到运行历史和业务系统核实/);
    assert.doesNotMatch(last().message, /没有执行/);
    assert.equal(flow.isLocked(), true);
  }
  await reloaded.flow.resume();
  assert.equal(reloaded.last().phase, 'done');
  assert.deepEqual(new Set([...first.log.posts, ...reloaded.log.posts].map(body => body.requestId)), new Set(['click-1']));
  assert.equal(storage.values.size, 0);
});

test('未执行优先看 executed 字段，旧记录按说明文字识别', () => {
  assert.equal(steps.statusOf({ok: null, status: 'incomplete', executed: false, detail: '换了说法'}), 'notrun');
  assert.equal(steps.statusOf({ok: null, status: 'incomplete', executed: true, detail: '本步未执行'}), 'incomplete');
  assert.equal(steps.statusOf({ok: null, status: 'incomplete', detail: '前面的步骤未通过，本步未执行'}), 'notrun');
  assert.equal(steps.statusOf({ok: true, status: 'passed', executed: false}), 'notrun', '没执行过的不能显示成通过');
  assert.equal(steps.statusOf({ok: false, status: 'failed', executed: false}), 'failed');
});
