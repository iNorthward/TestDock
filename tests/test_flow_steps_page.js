// 流程步骤接到两个平台页面：只在启用时加载，关闭时页面不变。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const Module = require('node:module');
const vm = require('node:vm');

const read = name => fs.readFileSync(path.join(__dirname, '..', name), 'utf8');
const slice = (text, from, to) => text.slice(text.indexOf(from), text.indexOf(to));
const settle = async () => { for (let i = 0; i < 30; i++) await new Promise(resolve => setImmediate(resolve)); };

class Node {
  constructor(tag) { this.tagName = tag; this.children = []; this.listeners = {}; this.dataset = {}; this.style = {}; this.text = ''; this.className = ''; }
  set textContent(value) { this.children = []; this.text = String(value); }
  get textContent() { return this.text + this.children.map(child => child.textContent).join(''); }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.text = ''; this.children = nodes; }
  setAttribute() {}
  addEventListener(type, listener) { (this.listeners[type] ||= []).push(listener); }
  click() { for (const listener of this.listeners.click || []) listener({}); }
  all(match, found = []) { for (const child of this.children) { if (match(child)) found.push(child); child.all(match, found); } return found; }
}

function browser(routes) {
  const body = new Node('body'), calls = [];
  const values = new Map();
  Object.assign(globalThis, {
    document: {head: new Node('head'), createElement: tag => new Node(tag), querySelectorAll: () => body.all(node => node.dataset.rerun)},
    confirm: () => true,
    fetch: async (url, init = {}) => {
      calls.push([init.method || 'GET', url]);
      const [status, payload] = await routes(url, init);
      const text = JSON.stringify(payload);
      return {ok: status < 400, status, text: async () => text, json: async () => JSON.parse(text)};
    },
  });
  Object.defineProperty(globalThis, 'sessionStorage', {configurable: true, value: {
    getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, value), removeItem: key => values.delete(key)}});
  return {body, calls, fetch: globalThis.fetch};
}
const run = id => ({id, cases: [
  {id: 'DEMO-A', caseResultId: 11, ok: true, status: 'passed', hasEvidence: true, subs: [{label: '下单', ok: true, status: 'passed', stepId: 'S01', kind: 'step'}]},
  {id: 'DEMO-B', caseResultId: 12, ok: false, status: 'failed', hasEvidence: true, subs: [{label: '付款', ok: false, status: 'failed', stepId: 'S01', kind: 'step'}]},
]});

test('显示一次运行的步骤，可只看一条；后一次读取覆盖前一次；失败写明原因', async () => {
  const waiting = [];
  const {body, fetch} = browser(url => url.endsWith('id=9') ? [404, {ok: false, error: 'run 不存在'}]
    : url.endsWith('id=1') ? new Promise(resolve => waiting.push(() => resolve([200, {ok: true, data: run(1)}]))) : [200, {ok: true, data: run(2)}]);
  const flow = await require('../assets/flow-steps/page.js').open();
  assert.equal(globalThis.fetch, fetch, '加载组件后不改变页面原来的请求方式');
  const box = new Node('div');
  body.append(box);
  const slow = flow.showRun(box, 1);
  await flow.showRun(box, 2, 'DEMO-B');
  await settle();
  waiting[0]();
  await slow;
  assert.match(box.textContent, /DEMO-B/);
  assert.doesNotMatch(box.textContent, /DEMO-A/);
  assert.equal(await flow.showRun(box, 9), false, '告诉页面读取失败，可以再试');
  assert.match(box.textContent, /步骤读取失败：run 不存在/);
});

test('重跑期间按钮停用并通知页面，结束后只回调一次；页面忙时点了也不提交', async () => {
  const {body, calls} = browser(url => {
    if (url.startsWith('/api/history/steps')) return [200, {ok: true, data: run(2)}];
    if (url.startsWith('/api/history/rerun-check')) return [200, {ok: true, data: {allowed: true, caseId: 'DEMO-A', options: {}}}];
    if (url === '/api/history/rerun') return [200, {ok: true, data: {executionId: 'job-1'}}];
    return [200, {ok: true, data: {status: 'done', result: {ok: true, status: 'passed', runId: 3}}}];
  });
  const locks = [], finished = [];
  let busy = true;
  const flow = await globalThis.FlowSteps.open({isBusy: () => busy, onLock: locked => locks.push(locked), onFinished: result => finished.push(result)});
  const box = new Node('div');
  body.append(box);
  await flow.showRun(box, 2);
  const buttons = () => body.all(node => node.dataset.rerun);
  assert.deepEqual(buttons().map(node => node.disabled), [true, true]);
  buttons()[0].click();
  await settle();
  assert.equal(calls.length, 1);
  busy = false;
  flow.sync();
  assert.deepEqual(buttons().map(node => node.disabled), [false, false]);
  buttons()[0].click();
  buttons()[1].click();
  assert.deepEqual(buttons().map(node => node.disabled), [true, true]);
  await settle();
  assert.equal(calls.filter(([method]) => method === 'POST').length, 1);
  assert.deepEqual(locks, [true, false]);
  assert.deepEqual(finished, [{ok: true, status: 'passed', runId: 3}]);
  assert.deepEqual(buttons().map(node => node.disabled), [false, false]);
});

test('页面正忙时不重试没有确认的重跑，恢复查询不受限制', async () => {
  let busy = true;
  const {calls} = browser(url => url === '/api/history/rerun' ? [200, {ok: true, data: {executionId: 'job-1'}}]
    : [200, {ok: true, data: {status: 'done', result: {ok: true, status: 'passed'}}}]);
  const resume = async saved => {
    sessionStorage.setItem('platform.historyRerun', JSON.stringify({caseId: 'DEMO-A', body: {caseResultId: 11, requestId: 'r-1'}, ...saved}));
    const flow = await globalThis.FlowSteps.open({isBusy: () => busy});
    const press = async () => { flow.node.all(node => node.tagName === 'button')[0].click(); await settle(); };
    await press();
    return {flow, press};
  };
  const {flow, press} = await resume({});
  assert.deepEqual(calls, []);
  assert.match(flow.node.textContent, /页面正在执行其他案例，结束后再重试/);
  busy = false;
  await press();
  assert.equal(calls[0][1], '/api/history/rerun');
  calls.length = 0;
  busy = true;
  await resume({jobId: 'job-2'});
  assert.deepEqual(calls, [['GET', '/api/execution/job?id=job-2']]);
});

const panelSlice = (from, to) => slice(read('test-platform/panel.html'), from, to);

test('组件就绪前，没有确认的重跑先锁住执行；项目没启用时不受旧编号影响', () => {
  const source = panelSlice('function hasPendingRerun(', 'function renderCases(');
  const state = (globals, saved) => {
    const nodes = {}, row = {dataset: {runCase: 'allowed'}};
    const context = vm.createContext({activeRun: null, watching: false, selectedSuite: 's', allCases: [{suite: 's', mode: 'safe'}], inGroup: () => true, caseResults: new Map(), flowSteps: null, flowStepsOff: false,
      sessionStorage: {getItem: () => saved}, $: id => nodes[id] ||= {}, document: {querySelectorAll: () => [row]}, ...globals});
    vm.runInContext(source, context);
    context.syncRunButtons();
    return [row.disabled, nodes['batch-safe'].disabled];
  };
  assert.deepEqual(state({}, null), [false, false]);
  assert.deepEqual(state({}, '{}'), [true, true]);
  assert.deepEqual(state({flowStepsOff: true}, '{}'), [false, false]);
  assert.deepEqual(state({flowSteps: {isLocked: () => false, sync() {}}}, '{}'), [false, false]);
  assert.deepEqual(state({flowSteps: {isLocked: () => true, sync() {}}}, null), [true, true]);
});

test('首页“流程测试”只列声明了 flow 的案例，其他入口照常按套件列', () => {
  const page = read('test-platform/panel.html');
  const source = panelSlice('function readRoute(', 'function enterSuite(');
  const shown = hash => {
    const views = [], context = vm.createContext({location: {hash}, selectedSuite: '', flowOnly: false, loadedSuite: null, packId: 'p', selectedSeries: 'all', onlyFailed: false,
      sessionStorage: {getItem: () => null}, $: () => ({classList: {toggle() {}}}), renderNavigation() {}, view: name => views.push(name)});
    vm.runInContext(source, context);
    context.readRoute();
    return [views[0], [{id: 'a', suite: 's', flow: true}, {id: 'b', suite: 's'}, {id: 'c', suite: 't', flow: true}].filter(context.inGroup).map(c => c.id).join('')];
  };
  assert.deepEqual(shown('#/flows'), ['cases', 'ac']);
  assert.deepEqual(shown('#/cases/s'), ['cases', 'ab']);
  assert.deepEqual(shown('#/cases/'), ['cases', 'abc']);
  assert.equal(shown('#/home')[0], 'home');
  assert.match(page, /id="flow-card" href="#\/flows"[^>]* hidden>/);
});

test('刷新后直接停在资源页：能力读回来后重新打开该页', () => {
  assert.match(read('test-platform/panel.html'), /if\(location\.hash==='#\/resources'\)\{if\(resourceDefinition\.enabled\)readRoute\(\);else location\.hash='\/home';\}/);
});

test('目录还没读回来时，组件加载完不重画列表，保存的筛选条件不丢', () => {
  assert.match(read('test-platform/panel.html'), /if\(loadedSuite!==null\)renderCases\(\);/);
  assert.match(read('test-platform/panel.html'), /onLock:\(\)=>syncRunButtons\(\)/);
});

test('工作台的步骤读取失败后，收起再展开会重试，成功后不再重复读取', async () => {
  const results = [false, true, true];
  let reads = 0;
  const context = vm.createContext({document: {createElement: tag => new Node(tag)}, flowSteps: {showRun: async () => results[reads++]}});
  vm.runInContext(panelSlice('function flowStepDetail(', 'async function openFlowSteps('), context);
  const detail = context.flowStepDetail(1, 'DEMO-A');
  for (let i = 0; i < 4; i++) {
    detail.open = true;
    for (const listener of detail.listeners.toggle) listener({});
    await settle();
  }
  assert.equal(reads, 2);
});

test('项目没有启用时，两个页面都不加载组件，读不到开关时历史照常', async () => {
  for (const name of ['test-platform/panel.html', 'test-platform/insights.html']) assert.doesNotMatch(read(name), /<(script|link)[^>]*flow-steps/);
  assert.match(read('test-platform/panel.html'), /if\(data\.flowSteps\)flowStepsReady\|\|=openFlowSteps\(\)/);
  const source = slice(read('assets/insights.js'), 'let flowStepsReady=null', 'function attachFlowSteps(');
  for (const reply of [async () => ({flowSteps: false}), async () => ({}), async () => { throw new Error('断网'); }]) {
    // 沙箱里没有动态加载能力，一旦尝试加载就会报错并打印警告。
    const warnings = [];
    const context = vm.createContext({api: reply, console: {warn: (_label, error) => warnings.push(error.message)}});
    vm.runInContext(source, context);
    assert.equal(await context.openFlowSteps(), null);
    assert.deepEqual(warnings.filter(text => text !== '断网'), []);
  }
});

test('关闭时工作台按原样显示结果，启用后改为读取步骤', () => {
  const source = slice(read('test-platform/panel.html'), 'function renderResult(', 'function flowStepDetail(');
  const render = flowSteps => {
    const root = new Node('div'), shown = [], caseResults = new Map();
    const context = vm.createContext({flowSteps, caseResults, packId: 'p', sessionStorage: {setItem() {}}, $: () => root,
      document: {createElement: tag => new Node(tag)}});
    vm.runInContext(source, context);
    context.renderResult({id: 'DEMO-A', ok: true, status: 'passed', runId: 4});
    return {root, shown, stored: caseResults.get('DEMO-A')};
  };
  assert.match(render(null).root.textContent, /DEMO-A · passed/);
  const calls = [];
  const enabled = render({showRun: (_target, id) => calls.push(id)});
  assert.deepEqual(calls, [4]);
  assert.equal(enabled.stored.runId, 4);
});

test('重跑锁定时只改巡检页自己的按钮，并写明原因', () => {
  const inspect = {}, database = {textContent: '开始巡检', disabled: false};
  const document = {querySelectorAll: selector => selector.startsWith('#tab-inspect ') ? [inspect] : [inspect, database]};
  const source = slice(read('assets/insights.js'), 'function setInspectRunning(', 'function setPlanStepState(');
  const state = {locked: true};
  const run = new Function('document', 'flowSteps', 'let inspectRunning=false;' + source + 'return setInspectRunning;')(
    document, {isLocked: () => state.locked, sync() {}});
  run(false);
  assert.deepEqual([inspect.disabled, inspect.textContent], [true, '生成巡检报告']);
  assert.match(inspect.title, /有一次重跑还没有结束或确认/);
  state.locked = false;
  run(false);
  assert.deepEqual([inspect.disabled, inspect.title], [false, '']);
  assert.deepEqual(database, {textContent: '开始巡检', disabled: false});
});

test('流程页：没有登记（404）时沿用案例表格；登记了就返回条数，结果改从步骤接口取', async () => {
  const registry = {groups: [{name: '甲', flows: [{id: 'F1'}, {id: 'F2'}]}, {name: '乙', flows: [{id: 'F3'}]}]};
  const mounted = [];
  let reply = [404, {ok: false, error: 'not found'}];
  const {calls} = browser(() => reply);
  const flow = await globalThis.FlowSteps.open();
  assert.equal(await flow.openFlows(), null);
  reply = [200, {ok: true, data: registry}];
  const resolve = Module._resolveFilename;
  Module._resolveFilename = function (request, ...rest) {
    return resolve.call(this, request === '../step-timeline.js' ? path.join(__dirname, '../assets/flow-steps/step-timeline.js') : request, ...rest);
  };
  const kit = await flow.openFlows().finally(() => { Module._resolveFilename = resolve; });
  assert.equal(kit.total, 3);
  let refreshed = 0;
  globalThis.FlowKit = {mount: (target, options) => { mounted.push(options); return {refresh: () => { refreshed++; }}; }};
  kit.show('盒子');
  kit.show('盒子');
  assert.deepEqual([mounted.length, refreshed], [1, 1]);
  await mounted[0].fetch('/api/history/run?id=7');
  assert.equal(calls.at(-1)[1], '/api/history/steps?id=7');
  reply = [500, {ok: false, error: '出错'}];
  assert.equal((await flow.openFlows()).total, null, '暂时读不到时仍用流程页，由它说明原因并可重试');
});

test('工作台：有登记时“流程测试”换成流程页，其他入口仍是案例表格', () => {
  const source = panelSlice('function view(', 'function readRoute(');
  const shown = (name, flowOnly, flowKit) => {
    const nodes = {}, drawn = [];
    const context = vm.createContext({flowOnly, flowKit: flowKit && {show: () => drawn.push('流程页')}, selectedSuite: '', suites: [], resourceDefinition: {enabled: true}, setText() {},
      loadResources() {}, renderCases: () => drawn.push('案例表格'), location: {href: ''}, window: {}, $: id => nodes[id] ||= {classList: {toggle() {}}},
      document: {querySelector: () => ({}), querySelectorAll: () => []}});
    vm.runInContext('let currentView;'+source, context);
    context.view(name);
    return [drawn[0], nodes['case-view'].hidden, nodes['flow-view'].hidden];
  };
  assert.deepEqual(shown('cases', true, true), ['流程页', true, false]);
  assert.deepEqual(shown('cases', true, false), ['案例表格', false, true]);
  assert.deepEqual(shown('cases', false, true), ['案例表格', false, true]);
  assert.deepEqual(shown('home', true, true), [undefined, true, true]);
});
