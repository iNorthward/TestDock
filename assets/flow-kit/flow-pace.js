/* 让执行过程看得清：很多步骤几十毫秒就做完，直接显示会一闪而过。这里只决定“什么时候显示”：每一步先显示执行中，
 * 至少停一小会儿再给出它的真实结果；结果、用时、说明都原样，不改动。真正执行慢的步骤不会被再拖慢。
 *
 * FlowPace.create() 返回 show(steps, ended)：每次取到进度调用一次，走一拍。
 *   ended    后端已经结束；步骤很多时一次多显示几步
 *   返回     {steps 现在该显示的样子, pending 还有做完但没显示的, current 正在显示的步骤编号} */
((root) => {
  'use strict';
  const STAY_MS = 600;  // “执行中”至少停留的时间；页面每秒取一次进度，所以大约每秒走一步
  const TURNS = 8;      // 后端已经结束时，剩下的步骤最多用这么多拍显示完

  const isRunning = step => step.running === true;
  const isFinished = step => step.executed !== false && !isRunning(step);
  const bare = step => ({label: step.label, kind: step.kind, stepId: step.stepId, ok: null, status: 'incomplete', detail: ''});

  function create({now = () => Date.now()} = {}) {
    const seen = new Set();
    let current = null, since = 0, batch = 0;
    const hiddenIn = steps => steps.filter(step => step.stepId && step.kind !== 'setup' && isFinished(step) && !seen.has(step.stepId));

    return function show(steps, ended = false) {
      let hidden = hiddenIn(steps);
      if (hidden.length && current === hidden[0].stepId && now()-since >= STAY_MS) {
        if (ended) batch ||= Math.ceil(hidden.length/TURNS);
        for (const step of hidden.slice(0, batch || 1)) seen.add(step.stepId);
        hidden = hiddenIn(steps);
      }
      const next = (hidden[0] || steps.find(isRunning))?.stepId || null;
      if (next !== current) [current, since] = [next, now()];
      const later = new Set(hidden.map(step => step.stepId));
      return {pending: hidden.length > 0, current, steps: steps.map(step => {
        if (hidden.length && step.stepId === current) return {...bare(step), running: true};
        if (later.has(step.stepId) || hidden.length && isRunning(step)) return {...bare(step), executed: false};
        return step;
      })};
    };
  }

  const api = {create};
  root.FlowPace = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(globalThis);
