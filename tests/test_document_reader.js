// The manual reader renders repository Markdown; text stays text and links stay on http(s).
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const script = fs.readFileSync(path.join(__dirname, '../assets/document-reader.js'), 'utf8');

function reader(pathname = '/docs/guides/sample.md') {
  const start = script.indexOf('const esc=');
  const end = script.indexOf('function mdTableRows(');
  const context = vm.createContext({ URL, location: { pathname, origin: 'http://localhost:8801' }, decodeURIComponent });
  vm.runInContext(script.slice(start, end) + '\nthis.mdInline = mdInline; this.documentPath = documentPath;', context);
  return context;
}

test('reader resolves the manual it was opened for', () => {
  assert.equal(reader('/whitepaper').documentPath, 'docs/architecture/TEST_PLATFORM_ARCHITECTURE.md');
  assert.equal(reader('/docs/guides/%E6%8C%87%E5%8D%97.md').documentPath, 'docs/guides/指南.md');
});

test('inline markup is rendered and everything else is escaped', () => {
  const { mdInline } = reader();
  assert.equal(mdInline('**bold** and `a<b>`'), '<strong>bold</strong> and <code>a&lt;b&gt;</code>');
  assert.equal(mdInline('<img src=x onerror=alert(1)>'), '&lt;img src=x onerror=alert(1)&gt;');
});

test('links resolve against the document and keep http(s) only', () => {
  const { mdInline } = reader();
  assert.equal(mdInline('[next](../onboarding/QUICKSTART.md)'),
    '<a href="http://localhost:8801/docs/onboarding/QUICKSTART.md">next</a>');
  assert.equal(mdInline('[site](https://example.invalid/a?b=1&c=2)'),
    '<a href="https://example.invalid/a?b=1&amp;c=2">site</a>');
  for (const target of ['javascript:void0', 'JAVASCRIPT:void0', 'data:text/html,x', 'vbscript:x']) {
    assert.equal(mdInline(`[x](${target})`), 'x', target);
  }
});

test('a link target cannot close its attribute', () => {
  const html = reader().mdInline('[x](https://example.invalid/" onmouseover="alert(1))');
  assert.doesNotMatch(html.replace(/"[^"]*"/g, '""'), /<[^>]*\son\w+=/);
});
