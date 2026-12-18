const { test } = require("node:test");
const assert = require("node:assert");
const { formatText, escapeHtml } = require("../renderer/format.js");

test("escapeHtml escapes markup and both quote styles", () => {
  assert.strictEqual(escapeHtml(`<a href="x" title='y'>&</a>`),
    "&lt;a href=&quot;x&quot; title=&#39;y&#39;&gt;&amp;&lt;/a&gt;");
  assert.strictEqual(escapeHtml(null), "");
  assert.strictEqual(escapeHtml(undefined), "");
  assert.strictEqual(escapeHtml(0), "0");
});

test("attribute-breakout link payload renders as inert text", () => {
  const out = formatText('[x](" onmouseover="alert(1))');
  assert.ok(!out.includes("<a"), out);
  assert.ok(!out.includes('"'), "no raw quote survives: " + out);
  assert.ok(out.includes("&quot; onmouseover=&quot;alert(1"), out);
});

test("javascript: and other non-http links are not linked", () => {
  for (const payload of ["[x](javascript:alert(1))", "[x](JavaScript:alert(1))",
    "[x](data:text/html,hi)", "[x](/relative)", "[x](vbscript:msgbox)"]) {
    const out = formatText(payload);
    assert.ok(!out.includes("<a"), payload + " -> " + out);
  }
});

test("http(s) links become safe external anchors", () => {
  assert.strictEqual(formatText("see [docs](https://example.com/a?b=1&c=2)"),
    'see <a href="https://example.com/a?b=1&amp;c=2" target="_blank" rel="noopener noreferrer">docs</a>');
  assert.ok(formatText("[x](http://localhost:8000)").startsWith('<a href="http://localhost:8000"'));
});

test("raw HTML in model output is escaped", () => {
  assert.strictEqual(formatText("<img src=x onerror=alert(1)>"),
    "&lt;img src=x onerror=alert(1)&gt;");
});

test("normal markdown still renders", () => {
  assert.strictEqual(formatText("**bold** and *it* and `code`\nnext"),
    "<strong>bold</strong> and <em>it</em> and <code>code</code><br>next");
  assert.strictEqual(formatText("```js\nlet a = 1 < 2;\n```"),
    "<pre><code>let a = 1 &lt; 2;<br></code></pre>");
  assert.strictEqual(formatText(""), "");
  assert.strictEqual(formatText(null), "");
});
