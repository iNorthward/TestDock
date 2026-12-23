const test = require('node:test');
const assert = require('node:assert/strict');
const {create} = require('../assets/flow-kit/flow-pace.js');

const done = (stepId, more = {}) => ({stepId, label: stepId, kind: 'step', ok: true, status: 'passed', detail: '说明', durationMs: 5, ...more});
const later = stepId => ({stepId, label: stepId, kind: 'step', ok: null, status: 'incomplete', executed: false, detail: ''});
const running = stepId => ({stepId, label: stepId, kind: 'step', ok: null, status: 'incomplete', detail: '', running: true});
const look = view => view.steps.map(step => step.running ? '执行中' : step.executed === false ? '未执行' : step.status).join(' ');
function open() {
  let time = 0;
  const show = create({now: () => time});
  return (steps, ended, ms = 1000) => { time += ms; return show(steps, ended); };
}

test('瞬间做完的一步先显示执行中，停够了再给出原样的结果', () => {
  const tick = open(), steps = [done('S01'), later('S02')];
  const first = tick(steps);
  assert.deepEqual([look(first), first.pending, first.current], ['执行中 未执行', true, 'S01']);
  assert.deepEqual([first.steps[0].durationMs, first.steps[0].detail], [undefined, ''], '结果先不露出来');
  assert.equal(look(tick(steps, false, 100)), '执行中 未执行');
  const second = tick(steps);
  assert.deepEqual([look(second), second.pending, second.steps[0]], ['passed 未执行', false, steps[0]]);
});

test('后端已经结束也逐个显示；失败照样显示，准备步骤不拖时间', () => {
  const tick = open(), steps = [done('P', {kind: 'setup'}), done('S01'), done('S02', {ok: false, status: 'failed'}), later('S03')];
  const views = [tick(steps, true), tick(steps, true), tick(steps, true)];
  assert.deepEqual(views.map(look), ['passed 执行中 未执行 未执行', 'passed passed 执行中 未执行', 'passed passed failed 未执行']);
  assert.deepEqual(views.map(view => view.pending), [true, true, false]);
});

test('真正执行慢的步骤不再拖慢；步骤很多时一次多显示几步', () => {
  const slow = open();
  slow([running('S01'), later('S02')]);
  assert.equal(look(slow([done('S01'), running('S02')], false, 30000)), 'passed 执行中');
  const many = open(), steps = Array.from({length: 40}, (_, index) => done('S'+index));
  let turns = 1;
  while (many(steps, true).pending) assert.ok(++turns <= 10);
  assert.ok(turns > 5);
});
