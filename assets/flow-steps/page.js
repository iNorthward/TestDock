/* 把步骤视图和重跑接到平台页面。只在项目启用流程步骤时由页面动态加载，未启用时页面不会请求本目录。 */
(function (root) {
  'use strict';

  function addStyle(href) {
    const style = root.document.createElement('link');
    style.rel = 'stylesheet';
    style.href = href;
    root.document.head.append(style);
  }

  /* 返回 {node, showRun, openFlows, sync, isLocked}。node 是重跑进度条，由页面放置。
   * isBusy：页面正在执行别的案例时返回 true；onLock：重跑开始或结束占用时通知页面；
   * onFinished(result)：每次重跑结束调用一次。 */
  async function open({isBusy = () => false, onLock = () => {}, onFinished = () => {}} = {}) {
    const document = root.document;
    addStyle('/assets/flow-steps/step-timeline.css');
    await import('./step-timeline.js');
    if (!root.PLATFORMExecution) {
      // 这个客户端加载时会替换全局 fetch；没有主动引入它的页面保持原来的请求方式。
      const original = root.fetch;
      await import('../execution-client.js');
      root.fetch = original;
    }
    await import('./history-rerun.js');
    const steps = root.StepTimeline;
    const fetcher = (url, init) => root.fetch(url, init);
    let storage = null, locked = false, latest = null;
    try { storage = root.sessionStorage; } catch (_) { /* 只在本页内保留编号 */ }

    const rerun = root.HistoryRerun.createRerun({
      fetcher, storage, poll: root.PLATFORMExecution.pollJob, confirm: message => root.confirm(message),
      onState(state) {
        latest = state;
        view.update(state);
        if (locked !== rerun.isLocked()) { locked = !locked; onLock(locked); }
        sync();
      },
      onFinished: result => onFinished(JSON.parse(steps.formatExact(result, 0))),
    });
    const view = root.HistoryRerun.createView({
      onResume() {
        // 恢复查询只读任务状态；重试可能真的开始执行，页面正忙时先不发。
        if (latest.phase === 'lost' || !isBusy()) rerun.resume();
        else view.update({...latest, notes: [...latest.notes, '页面正在执行其他案例，结束后再重试。']});
      },
      onCancel: () => rerun.cancel(), onForget: () => rerun.forget(), onDismiss: () => rerun.dismiss(),
    });
    // 贴住窗口底部，在哪一行点重跑都看得到进度。
    Object.assign(view.node.style, {position: 'sticky', bottom: '12px', zIndex: '30'});

    const blocked = () => rerun.isLocked() || Boolean(isBusy());
    function sync() {
      for (const node of document.querySelectorAll('[data-rerun]')) node.disabled = blocked();
    }
    function rerunButton(item) {
      const node = document.createElement('button');
      node.type = 'button';
      node.className = 'btn small';
      node.textContent = '重跑';
      node.setAttribute('aria-label', '重跑 '+item.id);
      node.dataset.rerun = '1';
      node.disabled = blocked();
      node.addEventListener('click', () => { if (!blocked()) rerun.start(item.caseResultId, item.id); });
      return node;
    }
    function note(text) {
      const node = document.createElement('p');
      node.className = 'muted';
      node.textContent = text;
      return node;
    }

    /* 在 target 里显示一次运行的步骤；给出 caseId 时只显示这一条。后一次调用覆盖前一次。
     * 读取失败返回 false，页面可以再次调用。 */
    const turns = new WeakMap();
    async function showRun(target, runId, caseId) {
      const turn = {};
      turns.set(target, turn);
      target.replaceChildren(note('正在读取步骤…'));
      let content, loaded = false;
      try {
        const run = await steps.getExact(fetcher, '/api/history/steps?id='+encodeURIComponent(String(runId)));
        const cases = caseId === undefined ? run.cases : run.cases.filter(item => item.id === caseId);
        content = cases.length ? steps.renderCases(cases, {fetcher, action: rerunButton}) : note('这次运行没有案例结果');
        loaded = true;
      } catch (error) { content = note('步骤读取失败：'+error.message); }
      if (turns.get(target) === turn) target.replaceChildren(content);
      return loaded;
    }

    /* 项目登记了通用流程时返回 {total, show(target)}，没有登记时返回 null。 */
    async function openFlows() {
      const reply = await steps.request(fetcher, '/api/flows').catch(() => ({status: 0}));
      if (reply.status === 404) return null;
      addStyle('/assets/flow-kit/flow-kit.css');
      await Promise.all([import('../flow-kit/flow-pace.js'), import('../flow-kit/flow-records.js')]);
      await import('../flow-kit/flow-kit.js');
      let page = null;
      // 流程页从运行详情里判断有没有留存报文，这里由步骤接口提供。
      const request = (url, init) => fetcher(url.replace(/^\/api\/history\/run\?/, '/api/history/steps?'), init);
      return {
        total: reply.ok ? reply.data.groups.reduce((sum, group) => sum+group.flows.length, 0) : null,
        show(target) {
          if (page) page.refresh();
          else page = root.FlowKit.mount(target, {fetch: request, subject: '', confirm: message => root.confirm(message)});
        },
      };
    }

    // 刷新页面或从另一页回来时，接着跟踪没有确认的重跑。
    rerun.restore();
    return {node: view.node, showRun, openFlows, sync, isLocked: rerun.isLocked};
  }

  root.FlowSteps = {open};
  if (typeof module !== 'undefined' && module.exports) module.exports = root.FlowSteps;
})(globalThis);
