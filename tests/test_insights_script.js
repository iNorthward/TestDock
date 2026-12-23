// The insights page loads its behaviour from one external script, so it can be parsed and tested.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const page = fs.readFileSync(path.join(__dirname, '../test-platform/insights.html'), 'utf8');
const script = fs.readFileSync(path.join(__dirname, '../assets/insights.js'), 'utf8');

test('insights page has no inline script left', () => {
  const inline = [...page.matchAll(/<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/g)];
  assert.deepEqual(inline.map(match => match[1].trim()).filter(Boolean), []);
});

test('insights script is referenced once, after the markup it reads', () => {
  const tag = '<script src="/assets/insights.js"></script>';
  assert.equal(page.split(tag).length - 1, 1);
  assert.ok(page.indexOf(tag) > page.indexOf('</main>'));
  // It runs in place: deferring it would reorder it against the scripts in <head>.
  assert.doesNotMatch(page, /<script[^>]*insights\.js[^>]*\b(defer|async|type="module")/);
});

function markdownHelpers() {
  const escape = script.slice(script.indexOf('const esc = '), script.indexOf('\n', script.indexOf('const esc = ')));
  const start = script.indexOf('function mdInline(s){');
  const inline = script.slice(start, script.indexOf('\n}\n', start) + 2);
  const context = vm.createContext({});
  vm.runInContext(escape + '\n' + inline + '\nthis.esc = esc; this.mdInline = mdInline;', context);
  return context;
}

test('escaped text cannot close an attribute or open a tag', () => {
  const { esc } = markdownHelpers();
  assert.equal(esc(`<b a="1" c='2'>&`), '&lt;b a=&quot;1&quot; c=&#39;2&#39;&gt;&amp;');
});

test('report markdown links keep http and local targets only', () => {
  const { mdInline } = markdownHelpers();
  assert.equal(mdInline('[doc](https://example.invalid/a?b=1&c=2)'),
    '<a href="https://example.invalid/a?b=1&amp;c=2" target="_blank" rel="noopener">doc</a>');
  for (const target of ['/insights?tab=history', '#section', './report.md', '../reports/a.md', 'report.md']) {
    assert.match(mdInline(`[x](${target})`), /^<a href="/, target);
  }
  for (const target of ['javascript:alert(1)', 'JaVaScRiPt:alert(1)', 'java\tscript:alert(1)', ' data:text/html,x', 'vbscript:x']) {
    assert.doesNotMatch(mdInline(`[x](${target})`), /<a /, target);
  }
});

test('report markdown cannot break out of an attribute', () => {
  const { mdInline } = markdownHelpers();
  for (const text of ['[x](" onmouseover="alert(1))', '[[a" onmouseover="alert(1)]]', "[[a' onfocus='alert(1)|label]]"]) {
    const html = mdInline(text);
    // Whatever the text says, it stays inside a quoted value: no attribute appears outside the quotes.
    assert.equal((html.match(/"/g) || []).length % 2, 0, text);
    assert.doesNotMatch(html.replace(/"[^"]*"/g, '""'), /<[^>]*\son\w+=/, text);
  }
});

test('insights script parses as a classic script', () => {
  assert.doesNotThrow(() => new vm.Script(script, { filename: 'assets/insights.js' }));
  assert.doesNotMatch(script, /<\/?script/i);
});

async function flakyPage(answer) {
  const start = script.indexOf('async function loadFlaky(){');
  const node = tag => ({ tag, text: '', innerHTML: '', children: [], append(...items) { this.children.push(...items); },
    set textContent(value) { this.text = value; } });
  const box = node('section'), body = node('div'), seen = {};
  const context = vm.createContext({
    $: () => box, el: node, esc: String, insModStackEl: () => null, caseLinkHtml: id => id,
    appendInsMod: (stack, options) => { seen.desc = options.desc; return { bd: body }; },
    fetch: async () => ({ json: async () => answer }),
  });
  await vm.runInContext(script.slice(start, script.indexOf('\n}\n', start) + 2) + '\nloadFlaky();', context);
  return { desc: seen.desc, html: body.innerHTML + body.children.map(item => item.innerHTML + item.text).join('|'), box: box.innerHTML };
}

test('unstable cases without a version hook are shown as before', async () => {
  const row = { case_id: 'S-1', samples: 4, passed: 3, pass_rate: 0.75 };
  const page = await flakyPage({ ok: true, data: [row] });
  assert.equal(page.desc, '近 10 次执行内时通时不通的用例');
  assert.equal(page.html, '<thead><tr><th>用例 ID</th><th>样本数</th><th>通过</th><th>通过率</th><th>稳定度</th></tr></thead><tbody>'
    + '<tr><td>S-1</td><td class="num">4</td><td class="num">3</td><td class="num">75%</td>'
    + '<td><div class="bar"><i style="width:75%;background:var(--warn)"></i></div></td></tr></tbody>');
  assert.equal((await flakyPage({ ok: true, data: [] })).html,
    '<div class="empty">未检测到 flaky 用例（需累积多次回归后才有数据）。</div>');
  assert.equal((await flakyPage({ ok: false, error: '坏了' })).box, '<div class="empty">坏了</div>');
});

test('unstable cases with a version hook name the commit and what was left out', async () => {
  const row = { case_id: 'S-1', samples: 2, passed: 1, pass_rate: 0.5, sourceCommit: 'a'.repeat(40) };
  const page = await flakyPage({ ok: true, data: [row], compared: 2, excluded: 3 });
  assert.match(page.html, /参与统计 2 条；另有 3 条记录缺/);
  assert.match(page.html, /<th>源项目提交<\/th>/);
  assert.match(page.html, /<td>S-1<\/td><td>a{10}<\/td>/);
  assert.match((await flakyPage({ ok: true, data: [], compared: 1, excluded: 3 })).html, /不代表它们都稳定/);
});
