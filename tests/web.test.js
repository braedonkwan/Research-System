"use strict";
// Loads web/app.js with a minimal document. Run with: node --test tests/web.test.js
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

class Node {
  constructor(tag) {
    Object.assign(this, { tagName: tag.toUpperCase(), childNodes: [], attributes: {}, hidden: false, href: "", start: 1, className: "", onclick: null, value: "" });
  }
  get children() { return this.childNodes.filter((child) => child instanceof Node); }
  get textContent() { return this.childNodes.map((child) => child.textContent ?? child).join(""); }
  set textContent(text) { this.childNodes = text === "" ? [] : [String(text)]; }
  append(...nodes) { for (const node of nodes) this.insertBefore(node, null); }
  insertBefore(node, next) {
    node.parent?.childNodes.splice(node.parent.childNodes.indexOf(node), 1);
    this.childNodes.splice(next ? this.childNodes.indexOf(next) : this.childNodes.length, 0, node);
    if (node instanceof Node) node.parent = this;
  }
  remove() { this.parent.childNodes.splice(this.parent.childNodes.indexOf(this), 1); this.parent = null; }
  replaceChildren(...nodes) { this.childNodes = []; this.append(...nodes); }
  setAttribute(name, value) { this.attributes[name] = value; }
  getAttribute(name) { return this.attributes[name] ?? null; }
  contains() { return false; }
  focus() {}
}

function load(hash = "") {
  const byId = {};
  const context = vm.createContext({
    document: { createElement: (tag) => new Node(tag), getElementById: (id) => byId[id] ||= new Node("div"), activeElement: null },
    location: { hash }, fetch: () => new Promise(() => {}), addEventListener() {}, setInterval() {}, setTimeout, clearTimeout,
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname, "../web/app.js"), "utf8"), context);
  return (code, values = {}) => vm.runInContext(code, Object.assign(context, values));
}

const app = load();
const escape = (text) => text.replaceAll("&", "&amp;").replaceAll("<", "&lt;");
function html(node) {
  if (!(node instanceof Node)) return escape(String(node));
  const tag = node.tagName.toLowerCase();
  const extra = tag === "a" ? ` ${node.href}` : tag === "ol" && node.start !== 1 ? ` ${node.start}` : "";
  return `<${tag}${extra}>${node.childNodes.map(html).join("")}</${tag}>`;
}
const render = (text) => app("markdown(text)", { text }).childNodes.map(html).join("");
const same = (cases) => { for (const [text, wanted] of cases) assert.equal(render(text), wanted, text); };

test("inline formatting", () => same([
  ["_one_ *two* __three__ **four** ***five***", "<p><em>one</em> <em>two</em> <strong>three</strong> <strong>four</strong> <strong><em>five</em></strong></p>"],
  ["snake_case_name and 2 * 3 * 4 and 2 ** 3 ** 4", "<p>snake_case_name and 2 * 3 * 4 and 2 ** 3 ** 4</p>"],
  ["one  \ntwo\\\nthree\nfour", "<p>one<br></br>two<br></br>three\nfour</p>"],
  ["``a`b`` and `**c**`", "<p><code>a`b</code> and <code>**c**</code></p>"],
  ["CO<sub>2</sub> \\*plain\\* $$a_{1}*b*c$$", "<p>CO<sub>2</sub> *plain* $$a_{1}*b*c$$</p>"],
]));

test("links", () => same([
  ["([Ice](https://en.wikipedia.org/wiki/Ice_(water)))", "<p>(<a https://en.wikipedia.org/wiki/Ice_(water)>Ice</a>)</p>"],
  ["[a [b] **c**](https://x.org/a \"title\")", "<p><a https://x.org/a>a [b] <strong>c</strong></a></p>"],
  ["[a](javascript:alert(1)) <img src=x>", "<p>[a](javascript:alert(1)) &lt;img src=x></p>"],
]));

test("links from sources must be web addresses", () => {
  assert.equal(html(app('link("javascript:alert(1)", "a")')), "<span>a</span>");
});

test("tables", () => same([
  ["Values:\n| a \\| b | c |\n|---|---|\n| `x | y` | `p \\| q` |\n| 1 |  |",
    "<p>Values:</p><div><table><thead><tr><th>a | b</th><th>c</th></tr></thead><tbody>"
    + "<tr><td><code>x | y</code></td><td><code>p | q</code></td></tr><tr><td>1</td><td></td></tr></tbody></table></div>"],
]));

test("lists", () => same([
  ["1. a\n\n   more\n\n2. b\n   ```\n   x\n   ```\n3. c", "<ol><li><p>a</p><p>more</p></li><li>b<pre><code>x</code></pre></li><li>c</li></ol>"],
  ["1. a\n  - b\n    - c\n  - d\n2. e", "<ol><li>a<ul><li>b<ul><li>c</li></ul></li><li>d</li></ul></li><li>e</li></ol>"],
  ["- a\nb\n\nc", "<ul><li>a\nb</li></ul><p>c</p>"],
  ["3. a\n4. b", "<ol 3><li>a</li><li>b</li></ol>"],
  ["It began in\n1998. Then it ended.", "<p>It began in\n1998. Then it ended.</p>"],
]));

test("other blocks", () => same([
  ["> a\n>\n> - b", "<blockquote><p>a</p><ul><li>b</li></ul></blockquote>"],
  ["````\n```\nx\n```\n````\n## End ##", "<pre><code>```\nx\n```</code></pre><h2>End</h2>"],
  ["a\n---\nb", "<p>a</p><hr></hr><p>b</p>"],
]));

test("endless nesting does not break the page", () => {
  for (const marker of ["> ", "1. "]) assert.ok(render(marker.repeat(5000)).length > 5000);
});

test("citations become buttons, except inside code", () => {
  const link = "[[1]](https://x.org/a)";
  const citation = { number: 1, source: 1, quote: "q", passage: "p" };
  const run = { body: `**One ${link}.**\n\n\`two ${link}\` \uE0000\uE001 three ${link} [[9]](https://x.org/b)`, citations: [citation, citation, citation] };
  assert.equal(app("guide(run)", { run }).childNodes.map(html).join(""),
    "<p><strong>One <button>1</button>.</strong></p><p><code>two </code> 0 three <button>1</button> <a https://x.org/b>[9]</a></p>");
});

test("a live update keeps unchanged nodes in place", () => {
  const values = { parent: new Node("div") };
  const draw = (keys) => app("sync(parent, keys.map((key) => [key, () => el('p', { textContent: key })]))", { ...values, keys });
  draw(["a", "b", "c"]);
  const [a, , c] = values.parent.children;
  draw(["a", "d", "c", "e"]);
  assert.deepEqual(values.parent.children.map((node) => node.textContent), ["a", "d", "c", "e"]);
  assert.ok(values.parent.children[0] === a && values.parent.children[2] === c);
});

test("progress", () => {
  const run = { status: "running", rounds: 4, transcript: ["a", "b", "c"], plan: [1, 2], pdfs: [], draft: "" };
  const progress = (changes) => app("progress(run)", { run: { ...run, ...changes } });
  assert.equal(progress({}), "Round 2 of 4. The critical analyst is responding.");
  assert.equal(progress({ activity: 'Round 2 of 4. Critical Analyst on "Why?"' }), 'Round 2 of 4. Critical Analyst on "Why?"');
  assert.equal(progress({ draft: "x", activity: "Checking 4 statements against Glacier" }), "Checking 4 statements against Glacier.");
  assert.equal(progress({ status: "stopping", activity: "Writing the guide..." }), "Stopping after the current step. Writing the guide.");
});

test("server replies and addresses that cannot be read", async () => {
  const api = (body, ok, status) => app("api('runs')", { fetch: async () => ({ ok, status, json: async () => JSON.parse(body) }) });
  await assert.rejects(api("<h1>", false, 502), /could not be read \(status 502\)/);
  await assert.rejects(api("<h1>", true, 200), /could not be read/);
  await assert.rejects(api('{"error": "No such run."}', false, 404), { message: "No such run.", status: 404 });
  assert.equal(load("#%E0%A4%A")("currentId()"), "%E0%A4%A");
});

test("endless blank space does not freeze the page", () => {
  const started = Date.now();
  for (const text of ["# a" + " ".repeat(40000) + "b", "- a\n  b\n" + "\n".repeat(40000) + "  c", "a" + " ".repeat(40000) + "b"]) render(text);
  assert.ok(Date.now() - started < 1000);
});
