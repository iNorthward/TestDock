const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const Module = require('node:module');

/* 最小 DOM：只有组件用到的能力；任何拼 HTML 的写法直接报错。 */
class Node {
  constructor(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.listeners = {}; this.attributes = {}; this.className = ''; this.text = ''; this.isOpen = false; this.hidden = false; this.disabled = false; this.value = ''; }
  set innerHTML(_) { throw new Error('不允许拼 HTML'); }
  get innerHTML() { throw new Error('不允许拼 HTML'); }
  insertAdjacentHTML() { throw new Error('不允许拼 HTML'); }
  set textContent(value) { this.children = []; this.text = String(value); }
  get textContent() { return this.text+this.children.map(child => child.textContent).join(''); }
  adopt(nodes) { for (const node of nodes) { assert.ok(node instanceof Node, '只能放节点：'+node); if (node.parent) node.parent.children = node.parent.children.filter(child => child !== node); node.parent = this; } return nodes; }
  append(...nodes) { this.children.push(...this.adopt(nodes)); }
  replaceChildren(...nodes) { this.text = ''; for (const child of this.children) child.parent = null; this.children = []; this.append(...nodes); }
  replaceWith(node) { const {parent} = this, at = parent.children.indexOf(this); parent.adopt([node]); parent.children.splice(at, 1, node); this.parent = null; }
  contains(node) { for (let item = node; item; item = item.parent) if (item === this) return true; return false; }
  setAttribute(key, value) { this.attributes[key] = value; }
  addEventListener(type, listener) { (this.listeners[type] ||= []).push(listener); }
  focus() { document.activeElement = this; }
  get open() { return this.isOpen; }
  set open(value) { if (this.isOpen !== Boolean(value)) { this.isOpen = Boolean(value); this.fire('toggle'); } }
  fire(type) { return Promise.all((this.listeners[type] || []).map(listener => listener({}))); }
  querySelectorAll(selector) {
    const match = selector[0] === '.' ? node => node.className.split(' ').includes(selector.slice(1)) : node => node.tagName === selector.toUpperCase();
    return this.children.flatMap(child => [...(match(child) ? [child] : []), ...child.querySelectorAll(selector)]);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}
globalThis.document = {createElement: tag => new Node(tag), activeElement: null};
let saved = new Map(), storageBroken = false;
Object.defineProperty(globalThis, 'localStorage', {configurable: true, value: {
  getItem(key) { if (storageBroken) throw new Error('不能读'); return saved.get(key) ?? null; },
  setItem(key, value) { if (storageBroken) throw new Error('不能写'); saved.set(key, value); }, removeItem: key => saved.delete(key)}});
/* 页面里由 page.js 先加载步骤组件；共用文件在 Node 里按 ../step-timeline.js 找它，这里指到本仓库的位置。 */
const resolve = Module._resolveFilename;
Module._resolveFilename = function (request, ...rest) {
  return resolve.call(this, request === '../step-timeline.js' ? path.join(__dirname, '../assets/flow-steps/step-timeline.js') : request, ...rest);
};
const kit = require('../assets/flow-kit/flow-kit.js');

const FLOW = {id: 'DEMO-1', name: '示例流程', summary: '走一遍', group: '基础', writes: true, needs: [{id: 'a', name: '账号'}], steps: ['提交', '核对'], blocked: null,
  params: [{key: 'title', label: '标题', type: 'text', default: '默认标题', required: true, maxLength: 6},
    {key: 'amount', label: '数额', type: 'amount', default: '10.50', required: true, minimum: '0.01', maximum: '9007199254740993.10', scale: 2},
    {key: 'count', label: '次数', type: 'integer', default: 2, required: true, minimum: 1, maximum: 5},
    {key: 'mode', label: '方式', type: 'choice', default: 'x', required: true, options: [{value: 'x', label: '甲'}, {value: 'y', label: '乙'}]},
    {key: 'memo', label: '备注', type: 'text', default: '', required: false}]};
const PLAIN = {id: 'DEMO-2', name: '只读流程', group: '其他', writes: false, needs: [], params: [], steps: ['查询'], blocked: null};
const overview = extra => ({subject: {label: '测试账号', default: 's1', items: [{id: 's1', name: '一号', tag: '专用'}, {id: 's2', name: '二号'}]},
  groups: [{name: '基础', flows: [FLOW]}, {name: '其他', flows: [PLAIN]}], environment: null, ...extra});
const DATA = {subject: 's1', items: [{id: 'a', name: '账号', status: 'ready', detail: '已有', needs: [], preparable: true},
  {id: 'b', name: '地址', status: 'missing', detail: '没有', needs: ['a'], preparable: true, help: '用来收货'},
  {id: 'c', name: '配额', status: 'unknown', detail: '连接断开', needs: [], preparable: false}]};
const step = (number, label, extra = {}) => ({stepId: 'S0'+number, label, kind: 'step', ok: true, status: 'passed', detail: '', durationMs: 10, ...extra});
const pending = (number, label) => step(number, label, {ok: null, status: 'incomplete', executed: false, durationMs: undefined, detail: '前面的步骤未通过，本步未执行'});
const failure = (status, error) => ({status, payload: {ok: false, error}});

async function settle() { for (let i = 0; i < 40; i++) await new Promise(resolve => setImmediate(resolve)); }
/* routes：路径 → 数据、failure()、函数或 Error。没有登记的路径按 404 返回。 */
async function open(t, routes = {}, {answers = [], subject = '', onSubject, keep = false} = {}) {
  if (!keep) { saved = new Map(); storageBroken = false; }
  t.mock.timers.enable({apis: ['setTimeout']});
  const log = {gets: [], posts: [], prompts: [], subjects: []};
  const table = {'/api/flows': overview(), '/api/flows/data': DATA, ...routes};
  const host = new Node('div');
  const page = kit.mount(host, {subject, onSubject: onSubject || (id => { log.subjects.push(id); }),
    confirm: async message => { log.prompts.push(message); return answers.length ? answers.shift() : true; },
    fetch: async (url, init = {}) => {
      const name = url.split('?')[0], body = init.body && JSON.parse(init.body);
      if (init.method === 'POST') log.posts.push({url, body, raw: init.body}); else log.gets.push(url);
      let found = table[name];
      if (typeof found === 'function') found = await found(body, url);
      if (found instanceof Error) throw found;
      const {status = 200, payload = {ok: true, data: found}} = found === undefined ? failure(404, '不存在') : found?.payload ? found : {};
      return {status, ok: status < 400, text: async () => typeof payload === 'string' ? payload : JSON.stringify(payload)};
    }});
  t.after(() => page.stop());
  await settle();
  const button = (label, box = host) => box.querySelectorAll('button').find(node => node.textContent === label);
  return {host, page, log, table, button,
    find: name => host.querySelector('.'+name),
    async click(label, box) { const node = button(label, box); assert.ok(node, '没有按钮：'+label); assert.equal(node.disabled, false, label+' 不可用'); node.fire('click'); await settle(); },
    field: label => host.querySelectorAll('.fk-field').find(node => node.children[0].textContent.startsWith(label)),
    async type(label, value) { const input = this.field(label).children[1]; input.value = value; await input.fire(input.tagName === 'SELECT' ? 'change' : 'input'); },
    async tick(ms = 1000) { t.mock.timers.tick(ms); await settle(); }};
}
/* 逐步执行的假后端。 */
function runner(states) {
  let at = 0;
  return {move: () => { at = Math.min(at+1, states.length-1); }, routes: {
    '/api/run-case': {executionId: 'job1', pending: true},
    '/api/execution/job': () => ({id: 'job1', status: 'running', ...states[at].job}),
    '/api/flows/live': () => states[at].live || failure(404, '会话已结束'),
    '/api/history/run': {id: 9, cases: [{id: 'DEMO-1', caseResultId: 34, hasEvidence: true}]},
    '/api/history/step-evidence': {items: []},
    '/api/flows/live-evidence': {items: [{sequence: 1, method: 'POST', path: '/demo', request: {a: 1}, httpStatus: 200, response: {done: true}}]}}};
}
const live = (steps, waiting = null) => ({live: {steps, waiting: waiting && {title: waiting, turn: steps.length}, stepwise: true, hasEvidence: true}});
const passedJob = {job: {status: 'done', result: {id: 'DEMO-1', ok: true, status: 'passed', runId: 9, durationMs: 1500, subs: [step(1, '提交'), step(2, '核对')]}}};

test('打开页面：默认对象同步给外面，数据分清已具备、缺少、查不到，流程按分组列出并可搜索', async t => {
  const ui = await open(t);
  assert.deepEqual(ui.log.subjects, ['s1']);
  assert.ok(ui.log.gets.includes('/api/flows/data?subject=s1'));
  const rows = ui.find('fk-data').querySelectorAll('.fk-item').map(row => row.textContent);
  assert.match(rows[1], /^缺少地址没有用来收货依赖：账号准备$/);
  assert.match(rows[2], /^查不到配额连接断开$/);
  assert.match(ui.find('fk-data').textContent, /已具备 1，缺少 1，查不到 1/);
  assert.match(ui.find('fk-groups').textContent, /基础（1）示例流程其他（1）只读流程/);
  const search = ui.find('fk-search');
  search.value = '只读'; await search.fire('input');
  assert.equal(ui.find('fk-groups').querySelectorAll('.fk-flow').length, 1);
  assert.match(ui.find('fk-info').textContent, /示例流程走一遍需要的数据账号 · 已具备步骤（2 步）提交核对/);
  assert.equal(ui.find('fk-environment').hidden, true);
});

test('外面已选的对象优先；不在可选范围时要求重新选；外面不让换时保持原样并说明', async t => {
  const chosen = await open(t, {}, {subject: () => 's2'});
  assert.ok(chosen.log.gets.includes('/api/flows/data?subject=s2'));
  assert.deepEqual(chosen.log.subjects, []);
  chosen.page.stop(); t.mock.timers.reset();
  let outside = 'other';
  const ui = await open(t, {}, {subject: () => outside, onSubject: id => { if (id === 's1') throw new Error('有未确认的操作'); outside = id; }});
  assert.match(ui.find('fk-subject').textContent, /当前选的是 other，不能用来跑流程/);
  assert.equal(ui.button('一键跑完').disabled, true);
  const pick = async id => { const select = ui.find('fk-subject').querySelector('select'); select.value = id; await select.fire('change'); await settle(); };
  await pick('s1');
  assert.match(ui.find('fk-notice').textContent, /没有切换测试账号：有未确认的操作/);
  assert.equal(ui.button('一键跑完').disabled, true);
  await pick('s2');
  assert.equal(ui.button('一键跑完').disabled, false);
  outside = 's1'; await ui.page.refresh();
  assert.equal(ui.find('fk-subject').querySelector('select').value, 's1');
});

test('参数表单：带默认值；必填、位数、范围不对时不提交；数额按字符串原样提交', async t => {
  const ui = await open(t, runner([{}]).routes);
  assert.deepEqual(['标题', '数额', '次数', '方式', '备注'].map(name => ui.field(name).children[1].value), ['默认标题', '10.50', '2', 'x', '']);
  for (const [name, value, reason] of [['标题', '  ', '请填写'], ['标题', '一二三四五六七', '最多 6 个字'], ['数额', '1e3', '请填写普通数字，例如 10.50'], ['数额', '010', '请填写普通数字，例如 10.50'], ['数额', '1.001', '最多 2 位小数'],
    ['数额', '0.00', '不能小于 0.01'], ['数额', '9007199254740993.11', '不能大于 9007199254740993.10'], ['次数', '1.5', '请填写整数'], ['次数', '6', '不能大于 5']]) {
    const before = ui.field(name).children[1].value;
    await ui.type(name, value);
    await ui.click('一键跑完');
    assert.equal(ui.field(name).querySelector('.fk-error').textContent, reason);
    await ui.type(name, before);
  }
  assert.deepEqual([ui.log.posts, ui.log.prompts], [[], []]);
  await ui.type('数额', '9007199254740993.10');
  await ui.type('方式', 'y');
  await ui.click('一键跑完');
  const {requestId, ...body} = ui.log.posts[0].body;
  assert.ok(requestId);
  assert.deepEqual(body, {id: 'DEMO-1', background: true, stepwise: false, confirmLive: 'DEMO-1',
    flow: {subject: 's1', params: {title: '默认标题', amount: '9007199254740993.10', count: 2, mode: 'y', memo: ''}}});
  assert.match(ui.log.prompts[0], /「示例流程」[^]*测试账号：一号[^]*一键跑完/);
});

test('切换流程再回来，填过的参数还在；只读流程不弹窗也不带写入确认', async t => {
  const ui = await open(t, runner([{}]).routes);
  const pick = async name => { ui.host.querySelectorAll('.fk-flow').find(node => node.textContent === name).fire('click'); await settle(); };
  await ui.type('标题', '改过');
  await pick('只读流程'); await pick('示例流程');
  assert.equal(ui.field('标题').children[1].value, '改过');
  await pick('只读流程'); await ui.click('一键跑完');
  assert.equal(ui.log.prompts.length, 0);
  assert.equal('confirmLive' in ui.log.posts[0].body, false);
});

test('不能执行的流程按钮不可用并写明原因', async t => {
  const ui = await open(t, {'/api/flows': overview({groups: [{name: '基础', flows: [{...FLOW, blocked: '环境没有启动'}]}]})});
  assert.equal(ui.button('一键跑完').disabled, true);
  assert.equal(ui.button('逐步执行').disabled, true);
  assert.match(ui.find('fk-actions').textContent, /现在不能执行：环境没有启动/);
  ui.button('一键跑完').fire('click'); await settle();
  assert.equal(ui.log.posts.length, 0);
});

test('一键准备：逐项进度；部分失败时写明哪项失败，并重新检查数据', async t => {
  let job = {status: 'running', progress: {items: [{id: 'b', name: '地址', status: 'running'}, {id: 'd', name: '额度', status: 'pending'}]}};
  const ui = await open(t, {'/api/flows/prepare': {executionId: 'p1'}, '/api/execution/job': () => ({id: 'p1', ...job})});
  await ui.click('一键准备');
  const {requestId, ...body} = ui.log.posts[0].body;
  assert.ok(requestId);
  assert.deepEqual(body, {subject: 's1', confirmLive: 's1'});
  assert.match(ui.log.prompts[0], /将准备数据：地址。\n测试账号：一号/);
  assert.match(ui.find('fk-run-body').textContent, /正在准备地址等待额度/);
  assert.equal(ui.button('一键跑完').disabled, true);
  assert.equal(ui.log.gets.some(url => url.startsWith('/api/flows/live')), false);
  const checks = () => ui.log.gets.filter(url => url.startsWith('/api/flows/data')).length, before = checks();
  job = {status: 'failed', result: {ok: false, status: 'failed', error: '有 1 项没有准备好', items: [{id: 'b', name: '地址', status: 'ready', detail: '已创建'}, {id: 'd', name: '额度', status: 'failed', detail: '接口拒绝'}]}};
  await ui.tick();
  assert.match(ui.find('fk-run-head').textContent, /准备数据 · 一号失败.*有 1 项没有准备好/);
  assert.match(ui.find('fk-run-body').textContent, /已具备地址已创建失败额度接口拒绝/);
  assert.ok(checks() > before);
  assert.equal(ui.button('一键跑完').disabled, false);
});

test('查不到的数据不能当成缺少去准备', async t => {
  const ui = await open(t, {'/api/flows/data': {items: [{id: 'c', name: '配额', status: 'unknown', detail: '连接断开', needs: [], preparable: true}]}});
  assert.equal(ui.button('一键准备').disabled, true);
  assert.equal(ui.button('准备'), undefined);
});

test('只准备一项时只提交这一项；没有同意时不提交', async t => {
  const ui = await open(t, {'/api/flows/prepare': {executionId: 'p1'}, '/api/execution/job': {id: 'p1', status: 'running'}}, {answers: [false]});
  await ui.click('准备');
  assert.equal(ui.log.posts.length, 0);
  await ui.click('准备');
  assert.deepEqual(ui.log.posts[0].body.items, ['b']);
});

test('逐步执行：醒目显示下一步，可继续、可跑完剩余；已完成步骤随时看报文，刷新步骤不丢已读内容', async t => {
  const back = runner([live([step(1, '提交'), pending(2, '核对'), pending(3, '收尾')], '核对'),
    live([step(1, '提交'), step(2, '核对', {ok: null, status: 'incomplete', durationMs: undefined, detail: '执行中断，本步结果未知'}), pending(3, '收尾')]),
    live([step(1, '提交'), step(2, '核对'), pending(3, '收尾')], '收尾'), passedJob]);
  const ui = await open(t, {...back.routes, '/api/flows/step': () => { back.move(); return {}; }});
  await ui.click('逐步执行');
  assert.equal(ui.log.posts[0].body.stepwise, true);
  assert.equal(ui.find('fk-next').textContent, '下一步：核对');
  assert.ok(ui.find('fk-run').className.includes('is-waiting'));
  const first = ui.host.querySelectorAll('.step-item')[0];
  await first.children[0].fire('click'); first.open = true; await settle();
  assert.ok(ui.log.gets.includes('/api/flows/live-evidence?job=job1&step=S01'));
  assert.match(first.textContent, /POST\/demo/);
  await ui.click('继续下一步');
  const next = ui.log.posts.at(-1);
  assert.deepEqual([next.url, next.body.job, next.body.action, next.body.turn], ['/api/flows/step', 'job1', 'next', 3]);
  assert.equal(ui.find('fk-next'), null);
  assert.match(ui.find('fk-run-head').textContent, /正在执行：核对/);
  const rows = ui.host.querySelectorAll('.step-item');
  assert.equal(rows[0], first, '没变化的步骤整行沿用');
  assert.match(rows[1].textContent, /执行中/);
  assert.doesNotMatch(rows[1].textContent, /未完成|未执行|中断/);
  assert.match(rows[2].textContent, /还没有执行到/);
  back.move(); await ui.tick();
  assert.equal(ui.find('fk-next').textContent, '下一步：收尾');
  await ui.click('剩下的一口气跑完');
  assert.equal(ui.log.posts.at(-1).body.action, 'rest');
  assert.match(ui.find('fk-run-head').textContent, /示例流程 · 一号通过用时 1.5 秒/);
  const last = ui.host.querySelectorAll('.step-item')[1];
  await last.children[0].fire('click'); await settle();
  assert.ok(ui.log.gets.includes('/api/history/step-evidence?caseResultId=34&step=S02'), '结束后报文走历史接口');
  assert.equal(saved.size, 0);
});

test('执行中看不到占位编号；原始 JSON 里也没有', async t => {
  const ui = await open(t, runner([live([step(1, '提交')], '核对')]).routes);
  await ui.click('逐步执行');
  const raw = ui.find('step-raw'); raw.open = true;
  assert.doesNotMatch(raw.textContent, /caseResultId/);
});

test('等待中可以取消；取消没成功时说明并可再点', async t => {
  const back = runner([live([step(1, '提交'), pending(2, '核对')], '核对'),
    {job: {status: 'cancelled', result: {id: 'DEMO-1', ok: null, status: 'incomplete', executionStatus: 'cancelled', subs: [step(1, '提交'), pending(2, '核对')]}}}]);
  let broken = true;
  const ui = await open(t, {...back.routes, '/api/execution/cancel': () => { if (broken) return failure(500, '服务忙'); back.move(); return {status: 'cancel_requested'}; }});
  await ui.click('逐步执行');
  await ui.click('取消');
  assert.match(ui.find('fk-run-head').textContent, /取消没有成功（服务忙）/);
  broken = false;
  await ui.click('取消');
  assert.deepEqual(ui.log.posts.at(-1).body, {id: 'job1'});
  assert.match(ui.find('fk-run-head').textContent, /示例流程 · 一号已取消/);
  assert.match(ui.host.querySelectorAll('.step-item')[1].textContent, /核对○未执行/);
  assert.equal(ui.button('一键跑完').disabled, false);
});

test('继续时返回 409：说明现在没有在等，重新读进度，不自动重发', async t => {
  const ui = await open(t, {...runner([live([step(1, '提交')], '核对')]).routes, '/api/flows/step': failure(409, '没有在等')});
  await ui.click('逐步执行');
  await ui.click('继续下一步');
  assert.match(ui.find('fk-run-head').textContent, /现在没有在等的步骤/);
  assert.equal(ui.log.posts.filter(post => post.url === '/api/flows/step').length, 1);
});

test('实时接口 404 不算出错：任务没结束就继续等，结束了读任务结果', async t => {
  const back = runner([{}, passedJob]);
  const ui = await open(t, back.routes);
  await ui.click('一键跑完');
  assert.match(ui.find('fk-run-head').textContent, /正在执行/);
  assert.doesNotMatch(ui.host.textContent, /会话已结束|暂时/);
  back.move(); await ui.tick();
  assert.match(ui.find('fk-run-head').textContent, /通过/);
  assert.equal(ui.host.querySelectorAll('.step-item').length, 2);
});

test('刷新页面后接回等待中的任务并能继续；存储内容损坏或不可用时页面照常', async t => {
  const back = runner([live([step(1, '提交')], '核对'), passedJob]);
  const routes = {...back.routes, '/api/flows/step': () => { back.move(); return {}; }};
  const before = await open(t, routes);
  await before.click('逐步执行');
  const record = JSON.parse([...saved.values()][0]);
  assert.deepEqual([record.jobId, record.body], ['job1', undefined]);
  before.page.stop(); t.mock.timers.reset();
  const after = await open(t, routes, {keep: true});
  assert.equal(after.find('fk-next').textContent, '下一步：核对');
  assert.equal(after.log.posts.length, 0, '接回不重新提交');
  await after.click('继续下一步');
  assert.match(after.find('fk-run-head').textContent, /通过/);
  after.page.stop(); t.mock.timers.reset();
  for (const bad of ['{', '"x"', '{"kind":"other","requestId":"r","jobId":"j"}', '{"kind":"run","jobId":"j"}']) {
    saved = new Map([['platform.flowKit.task.v1', bad]]);
    const ui = await open(t, routes, {keep: true});
    assert.equal(ui.find('fk-run').hidden, true, bad);
    ui.page.stop(); t.mock.timers.reset();
  }
  storageBroken = true;
  const ui = await open(t, runner([live([], '提交')]).routes, {keep: true});
  await ui.click('逐步执行');
  assert.equal(ui.find('fk-next').textContent, '下一步：提交');
  storageBroken = false;
});

test('连点只提交一次；确认弹窗打开期间也不能再点', async t => {
  const ui = await open(t, {...runner([live([step(1, '提交')], '核对')]).routes, '/api/flows/step': {}});
  const node = ui.button('一键跑完');
  node.fire('click'); node.fire('click'); ui.button('逐步执行').fire('click'); await settle();
  assert.equal(ui.log.prompts.length, 1);
  assert.equal(ui.log.posts.length, 1);
  const next = ui.button('继续下一步');
  next.fire('click'); next.fire('click'); await settle();
  assert.equal(ui.log.posts.filter(post => post.url === '/api/flows/step').length, 1);
});

test('提交结果不明时停下，不自动重发；使用人确认时沿用同一个编号，刷新页面后也一样', async t => {
  let submit = () => new Error('网络断开');
  const routes = {...runner([live([], '提交')]).routes, '/api/run-case': () => submit()};
  const ui = await open(t, routes);
  await ui.click('一键跑完');
  await ui.tick(10000);
  assert.equal(ui.log.posts.length, 1);
  assert.match(ui.find('fk-run-head').textContent, /提交结果未确认.*网络断开/);
  assert.equal(ui.button('一键跑完').disabled, true);
  ui.page.stop(); t.mock.timers.reset();
  const again = await open(t, routes, {keep: true});
  assert.equal(again.log.posts.length, 0);
  submit = () => failure(409, '暂时不受理');
  await again.click('确认提交结果');
  assert.match(again.find('fk-run-head').textContent, /提交结果未确认/, '重试时的拒绝不能证明上次没有执行');
  submit = () => ({executionId: 'job1'});
  await again.click('确认提交结果');
  assert.equal(again.find('fk-next').textContent, '下一步：提交');
  assert.deepEqual(new Set(again.log.posts.map(post => post.raw)), new Set([ui.log.posts[0].raw]));
});

test('接口报错写明原因：目录、数据、提交被拒绝、查进度失败、任务不存在', async t => {
  const broken = await open(t, {'/api/flows': failure(500, '目录坏了')});
  assert.match(broken.find('fk-notice').textContent, /流程目录读取失败：目录坏了重试/);
  broken.table['/api/flows'] = overview(); await broken.click('重试');
  assert.equal(broken.find('fk-notice').hidden, true);
  broken.page.stop(); t.mock.timers.reset();
  let job = () => failure(500, '任务库忙');
  const ui = await open(t, {'/api/flows/data': failure(500, '数据库连不上'), '/api/run-case': failure(400, '参数不对'), '/api/execution/job': () => job()});
  assert.match(ui.find('fk-data').textContent, /数据清单读取失败：数据库连不上/);
  assert.doesNotMatch(ui.find('fk-data').textContent, /缺少/);
  await ui.click('一键跑完');
  assert.match(ui.find('fk-run-head').textContent, /没有执行.*参数不对/);
  assert.equal(saved.size, 0);
  ui.table['/api/run-case'] = {executionId: 'job1'};
  await ui.click('一键跑完');
  assert.match(ui.find('fk-run-head').textContent, /暂时查不到进度.*任务库忙/);
  assert.equal(ui.button('不再跟踪'), undefined);
  await ui.tick(); await ui.tick();
  assert.ok(ui.button('不再跟踪'));
  job = () => failure(404, '任务不存在'); await ui.tick(5000);
  assert.match(ui.find('fk-run-head').textContent, /查不到这次任务.*请到运行历史核实/);
});

test('恶意文字只当文字显示，网址只接受 http', async t => {
  const attack = '<img src=x onerror=alert(1)>';
  const ui = await open(t, {...runner([live([step(1, attack, {detail: attack})], attack)]).routes,
    '/api/flows': overview({subject: {label: attack, default: 's1', items: [{id: 's1', name: attack, tag: attack}]},
      groups: [{name: attack, flows: [{...FLOW, name: attack, summary: attack, steps: [attack]}]}],
      environment: {name: attack, state: 'running', detail: attack, here: false, url: 'javascript:alert(1)', log: [attack]}}),
    '/api/flows/data': {items: [{id: 'a', name: attack, status: attack, detail: attack, help: attack}]}});
  assert.match(ui.find('fk-data').textContent, /查不到 1/);
  await ui.click('逐步执行');
  assert.match(ui.find('fk-data').textContent, /^任务执行中/);
  assert.equal(ui.find('fk-next').textContent, '下一步：'+attack);
  assert.ok(ui.host.textContent.split(attack).length > 12);
  assert.equal(ui.host.querySelectorAll('img').length+ui.host.querySelectorAll('a').length, 0);
});

test('环境卡片：显示状态和日志，运行中且不在本页时给入口；停止要确认，启动后轮询到结束再刷新目录', async t => {
  const running = {name: '临时环境', state: 'running', detail: '可用', url: 'http://localhost:9000/', here: false, canStart: false, canStop: true, log: ['一', '二']};
  let now = {...running, state: 'starting', canStop: false, log: ['启动中']};
  const ui = await open(t, {'/api/flows': () => overview({environment: now}), '/api/flows/environment': body => {
    if (body) now = body.action === 'stop' ? {...running, state: 'stopped', canStop: false, canStart: true} : now;
    return now; }}, {answers: [false, true]});
  assert.match(ui.find('fk-environment').textContent, /临时环境正在启动可用启动中/);
  now = running;
  const before = ui.log.gets.filter(url => url === '/api/flows').length;
  await ui.tick(2000);
  assert.match(ui.find('fk-environment').textContent, /运行中(?!.*一\n二)/);
  assert.ok(ui.log.gets.filter(url => url === '/api/flows').length > before);
  assert.equal(ui.find('fk-environment').querySelector('a').href, 'http://localhost:9000/');
  await ui.click('停止');
  assert.equal(ui.log.posts.length, 0);
  await ui.click('停止');
  const {requestId, ...body} = ui.log.posts[0].body;
  assert.deepEqual(body, {action: 'stop', confirm: 'stop'});
  assert.match(ui.find('fk-environment').textContent, /未启动/);
  assert.ok(ui.button('启动'));
});

test('停止后不再请求，也不再改页面', async t => {
  const ui = await open(t, runner([live([], '提交')]).routes);
  await ui.click('逐步执行');
  const count = ui.log.gets.length;
  ui.page.stop(); await ui.tick(10000);
  assert.equal(ui.log.gets.length, count);
});

test('组件不依赖页面元素编号，不拼 HTML', () => {
  const source = fs.readFileSync(path.join(__dirname, '../assets/flow-kit/flow-kit.js'), 'utf8');
  assert.doesNotMatch(source, /innerHTML|outerHTML|insertAdjacentHTML|getElementById|document\.write|parseFloat/);
});
