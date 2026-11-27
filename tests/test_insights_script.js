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
