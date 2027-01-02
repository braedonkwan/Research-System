"use strict";
// Topics, sources and model output are untrusted, so every node is built with textContent.

const $ = (id) => document.getElementById(id);
const state = { id: null, run: null, runs: null, tab: "", signature: "", fresh: false, lost: false, refocus: false, timer: 0, load: 0, listing: 0, startProblem: "" };

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key in node) node[key] = value;
    else node.setAttribute(key, value);
  }
  node.append(...children.filter((child) => child !== null && child !== ""));
  return node;
}

function setText(node, text) {
  if (node.textContent !== text) node.textContent = text;
}

// Make the children of parent match parts, each [key, build, update]. Nodes whose key is still
// wanted stay in place, so a live update keeps open details, selected text and focus.
function sync(parent, parts) {
  const old = new Map(Array.from(parent.children, (node) => [node.syncKey, node]));
  const focused = document.activeElement;
  const nodes = parts.filter(Boolean).map(([key, build, update]) => {
    const node = old.get(key) || build();
    old.delete(key);
    node.syncKey = key;
    update?.(node);
    return node;
  });
  old.forEach((node) => node.remove());
  nodes.forEach((node, index) => {
    if (parent.children[index] !== node) parent.insertBefore(node, parent.children[index] || null);
  });
  if (focused !== document.activeElement && parent.contains(focused)) focused.focus({ preventScroll: true });
}

const announce = (text) => setText($("announcer"), text);

async function api(path, data) {
  const options = data && {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
  };
  let response;
  try {
    response = await fetch("/api/" + path, options);
  } catch {
    throw new Error("The app's server is not answering. Start it again with: python app.py");
  }
  const result = await response.json().catch(() => null);
  if (!response.ok || result === null) {
    const message = result?.error || `The app's server sent a reply that could not be read (status ${response.status}).`;
    throw Object.assign(new Error(message), { status: response.status });
  }
  return result;
}

// Run work once at a time. The button stays focusable, unlike a disabled one, so the keyboard keeps its place.
async function attempt(button, problem, work) {
  if (button.getAttribute("aria-disabled") === "true") return;
  button.setAttribute("aria-disabled", "true");
  problem.textContent = "";
  try {
    await work();
  } catch (error) {
    problem.textContent = error.message;
  } finally {
    button.setAttribute("aria-disabled", "false");
  }
}

const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;
const active = (run) => run.status === "running" || run.status === "stopping";
const hasSearch = (run) => !run.offline || run.pdfs.length > 0;
const runPath = (run, action) => `runs/${encodeURIComponent(run.id)}/${action}`;

// Markdown

const link = (url, ...children) => /^https?:\/\//i.test(url)
  ? el("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, ...children) : el("span", {}, ...children);

const uncited = (text) => text.replace(/\uE000\d+\uE001/g, "");

const INLINE = new RegExp([
  "\\uE000(?<cite>\\d+)\\uE001",
  "(?<!`)(?<ticks>`+)(?!`)(?<code>.+?)(?<!`)\\k<ticks>(?!`)",
  "(?<math>\\$\\$.+?\\$\\$)",
  // One level of brackets inside the text, and of parentheses inside the address.
  "!?\\[(?<text>(?:\\\\.|\\[[^\\]]*\\]|[^\\[\\]\\\\])+)\\]\\(<?(?<url>https?://(?:[^()\\s<>]|\\([^()\\s<>]*\\))+)>?(?:\\s+\"[^\"]*\")?\\)",
  "<(?<address>https?://[^\\s<>]+)>",
  "\\*\\*(?!\\s)(?<bold>.+?)(?<!\\s)\\*\\*(?!\\*)",
  "(?<![\\p{L}\\p{N}_])__(?!\\s)(?<bold2>.+?)(?<!\\s)__(?![\\p{L}\\p{N}_])",
  "(?<![\\w*])\\*(?![\\s*])(?<italic>.+?)(?<![\\s*])\\*(?![\\w*])",
  "(?<![\\p{L}\\p{N}_])_(?![\\s_])(?<italic2>.+?)(?<![\\s_])_(?![\\p{L}\\p{N}_])",
  "(?<break>(?: {2,}|\\\\)\\n|<br\\s*/?>)",
  "<(?<script>su[bp])>(?<small>[^<]+)</\\k<script>>",
  "\\\\(?<escaped>[\\[\\]\\\\*_`<>#$|.+-])",
].join("|"), "gsu");

function inline(text, cite) {
  const nodes = [];
  let position = 0;
  for (const match of text.matchAll(INLINE)) {
    const found = match.groups;
    const bold = found.bold ?? found.bold2;
    const italic = found.italic ?? found.italic2;
    nodes.push(text.slice(position, match.index));
    position = match.index + match[0].length;
    if (found.cite) nodes.push(cite(Number(found.cite)));
    else if (found.code) nodes.push(el("code", { textContent: uncited(found.code).replace(/^ (.+) $/s, "$1") }));
    else if (found.math) nodes.push(uncited(found.math));
    else if (found.url) nodes.push(link(found.url, ...inline(found.text, () => "")));
    else if (found.address) nodes.push(link(found.address, found.address));
    else if (bold) nodes.push(el("strong", {}, ...inline(bold, cite)));
    else if (italic) nodes.push(el("em", {}, ...inline(italic, cite)));
    else if (found.break) nodes.push(el("br"));
    else if (found.script) nodes.push(el(found.script, {}, ...inline(found.small, cite)));
    else nodes.push(found.escaped);
  }
  nodes.push(text.slice(position));
  return nodes.filter((node) => node !== "");
}

const HEADING = /^\s*(#{1,6})\s+(.*?)(?:\s+#+)?\s*$/;
const FENCE = /^\s*(`{3,}|~{3,})[^`]*$/;
const RULE = /^\s*([-*_])(\s*\1){2,}\s*$/;
const QUOTE = /^\s*>\s?/;
const ITEM = /^(\s*)(?:([-*+])|(\d{1,9})[.)])\s+(.*)$/;
const indentOf = (line) => line.search(/\S|$/);
const isTable = (lines, index) => lines[index].includes("|")
  && /^[\s|:-]*-[\s|:-]*$/.test(lines[index + 1] || "") && lines[index + 1].includes("|");
const startsBlock = (lines, index) => [HEADING, FENCE, RULE, QUOTE].some((rule) => rule.test(lines[index])) || isTable(lines, index);

// A wrapped line such as "1998. The year" is not a list, so only 1 may start one inside a paragraph.
function endsParagraph(lines, index) {
  const item = lines[index].match(ITEM);
  return !lines[index].trim() || startsBlock(lines, index) || Boolean(item && (item[2] || item[3] === "1"));
}

function markdown(text, cite = () => "", top = 2) {
  // Endless blank space, from a model stuck in a loop, would freeze the page.
  text = text.replace(/[ \t]{100,}/g, " ".repeat(100)).replace(/(?:\r?\n[ \t]*){50,}/g, "\n\n");
  const lines = text.split(/\r?\n/).map((line) => line.replace(/^[ \t]+/, (space) => space.replace(/\t/g, "    ")));
  return el("div", { className: "prose" }, ...blocks(lines, cite, top));
}

// Output from a model stuck in a loop can nest thousands deep, which would exhaust the call stack.
const MAX_DEPTH = 20;

function blocks(lines, cite, top, depth = 0) {
  const nodes = [];
  let index = 0;
  while (index < lines.length) {
    const line = lines[index];
    const heading = line.match(HEADING);
    const fence = line.match(FENCE);
    if (!line.trim()) {
      index += 1;
    } else if (fence) {
      const code = [];
      const closes = (text) => text.trim().length >= fence[1].length && !text.trim().replaceAll(fence[1][0], "");
      for (index += 1; index < lines.length && !closes(lines[index]); index += 1) code.push(lines[index].slice(Math.min(indentOf(line), indentOf(lines[index]))));
      index += 1;
      nodes.push(el("pre", {}, el("code", { textContent: uncited(code.join("\n")) })));
    } else if (heading) {
      nodes.push(el("h" + Math.min(6, Math.max(top, heading[1].length + top - 2)), {}, ...inline(heading[2], cite)));
      index += 1;
    } else if (RULE.test(line)) {
      nodes.push(el("hr"));
      index += 1;
    } else if (isTable(lines, index)) {
      const row = (text, tag) => el("tr", {}, ...cells(text).map((cell) => el(tag, {}, ...inline(cell, cite))));
      const body = el("tbody");
      const table = el("table", {}, el("thead", {}, row(line, "th")), body);
      for (index += 2; index < lines.length && lines[index].includes("|"); index += 1) body.append(row(lines[index], "td"));
      nodes.push(el("div", { className: "table" }, table));
    } else if (depth < MAX_DEPTH && ITEM.test(line)) {
      const [node, next] = list(lines, index, cite, top, depth);
      nodes.push(node);
      index = next;
    } else if (depth < MAX_DEPTH && QUOTE.test(line)) {
      const quote = [];
      for (; index < lines.length && QUOTE.test(lines[index]); index += 1) quote.push(lines[index].replace(QUOTE, ""));
      nodes.push(el("blockquote", {}, ...blocks(quote, cite, top, depth + 1)));
    } else {
      const paragraph = [line];
      for (index += 1; index < lines.length && !endsParagraph(lines, index); index += 1) paragraph.push(lines[index]);
      nodes.push(el("p", {}, ...inline(paragraph.join("\n"), cite)));
    }
  }
  return nodes;
}

// Split a table row at its pipes, except escaped ones and those inside code.
function cells(row) {
  const parts = [""];
  for (const token of row.trim().replace(/^\|/, "").match(/\\\||(`+)(?!`).*?[^`]\1(?!`)|./gu) || []) {
    if (token === "|") parts.push("");
    else parts[parts.length - 1] += token.replaceAll("\\|", "|");
  }
  if (parts.length > 1 && !parts.at(-1).trim()) parts.pop();
  return parts.map((part) => part.trim());
}

function list(lines, index, cite, top, depth) {
  const first = lines[index].match(ITEM);
  // Models often indent nested lines by less than the width of the marker above them.
  const inner = first[1].length + 2;
  const node = first[2] ? el("ul") : el("ol", { start: Number(first[3]) });
  const skipBlank = (from) => {
    while (from < lines.length && !lines[from].trim()) from += 1;
    return from;
  };
  const belongs = (at) => {
    const next = skipBlank(at);
    if (next < lines.length && indentOf(lines[next]) >= inner) return true;
    return next === at && at < lines.length && Boolean(lines[at - 1].trim()) && !ITEM.test(lines[at]) && !startsBlock(lines, at);
  };
  for (let item = first; item;) {
    const body = [];
    let cut = lines[index].length - item[4].length;
    for (index += 1; belongs(index); index += 1) {
      body.push(lines[index]);
      if (indentOf(lines[index]) >= inner) cut = Math.min(cut, indentOf(lines[index]));
    }
    const content = blocks([item[4], ...body.map((line) => line.slice(Math.min(cut, indentOf(line))))], cite, top, depth + 1);
    const tight = content.filter((child) => child.tagName === "P").length === 1;
    node.append(el("li", {}, ...content.flatMap((child) => tight && child.tagName === "P" ? [...child.childNodes] : [child])));
    const next = skipBlank(index);
    item = lines[next]?.match(ITEM);
    if (!item || item[1].length < first[1].length || Boolean(item[2]) !== Boolean(first[2])) break;
    index = next;
  }
  return [node, index];
}

// Evidence

function highlighted(passage, quote) {
  const words = quote.match(/[\p{L}\p{N}]+/gu) || [];
  const node = el("p", { className: "passage" });
  // Allow the punctuation and spacing between words to differ from the model's copy.
  const match = words.length && passage.match(new RegExp(words.join("[^\\p{L}\\p{N}]+"), "iu"));
  if (match) node.append(passage.slice(0, match.index), el("mark", { textContent: match[0] }), passage.slice(match.index + match[0].length));
  else node.append(passage);
  return node;
}

function closeEvidence() {
  $("evidence").hidden = true;
  const pressed = document.querySelector(".cite[aria-pressed=true]");
  pressed?.setAttribute("aria-pressed", "false");
  pressed?.focus({ preventScroll: true });
}

function showEvidence(run, citation, button) {
  document.querySelectorAll(".cite").forEach((node) => node.setAttribute("aria-pressed", String(node === button)));
  const source = run.sources.find((item) => item.id === citation.source);
  $("evidence").replaceChildren(
    el("button", { type: "button", textContent: "Close", onclick: closeEvidence }),
    el("h2", { textContent: source.title }),
    el("div", { className: "quiet", textContent: source.kind }),
    highlighted(citation.passage, citation.quote),
    source.url.startsWith("#pdf-") ? "" : link(source.url, "Open source"),
  );
  $("evidence").scrollTop = 0;
  $("evidence").hidden = false;
  $("evidence").focus({ preventScroll: true });
  // On narrow screens the panel covers the lower half of the page.
  const covered = button.getBoundingClientRect().bottom > $("evidence").getBoundingClientRect().top;
  if (covered && getComputedStyle($("evidence")).position === "fixed") button.scrollIntoView();
}

// Views

function guideParts(run) {
  if (!run.body) {
    return [["empty", () => el("p", { className: "quiet" }), (node) => setText(node, active(run)
      ? "The guide appears here once the discussion is finished. Follow it live under Discussion."
      : "No guide yet. Continue this run to finish it.")]];
  }
  return [
    !run.guide && ["previous", () => el("p", { className: "quiet", textContent: "This is the previous guide. A new one replaces it when this run finishes." })],
    [JSON.stringify([run.body, run.citations]), () => guide(run)],
  ];
}

function guide(run) {
  let count = 0;
  const text = run.body.replace(/[\uE000\uE001]/g, "").replace(/<a id="pdf-\d+-page-\d+"><\/a>/g, "")
    .replace(/\[\[(\d+)\]\]\([^)\s]+\)/g, (whole, number) => Number(number) === run.citations[count]?.number ? `\uE000${count++}\uE001` : whole);
  return markdown(text, (index) => {
    const citation = run.citations[index];
    const button = el("button", { type: "button", className: "cite", textContent: citation.number, "aria-pressed": "false",
      "aria-label": `Show evidence from source ${citation.number}` });
    button.onclick = () => button.getAttribute("aria-pressed") === "true" ? closeEvidence() : showEvidence(run, citation, button);
    return button;
  });
}

function discussionParts(run) {
  const parts = run.plan.map((step, index) => ["round " + index, () => el("section", { className: "round" }), (section) => sync(section, [
    ["question " + step.question, () => el("h2", { textContent: step.question })],
    ["search " + step.query, () => el("div", { className: "quiet", textContent: `Round ${index + 1}` + (hasSearch(run) ? `. Searched "${step.query}"` : "") })],
    ...run.transcript.slice(index * 2, index * 2 + 2).map((turn, speaker) => [speaker + turn, () => {
      const split = turn.indexOf(": ");
      return el("div", { className: "turn" }, el("h3", { textContent: turn.slice(0, split) }), markdown(turn.slice(split + 2), undefined, 4));
    }]),
  ])]);
  if (active(run) || state.fresh) parts.push(progressPart(run));
  else if (!run.guide) parts.push(["end", () => el("p", { className: "quiet" }), (node) => setText(node, run.plan.length ? LABELS[run.status] + "." : "The discussion has not started.")]);
  return parts;
}

function sourcesParts(run) {
  const isPDF = (source) => source.url.startsWith("#pdf-");
  return [
    run.pdfs.length && ["pdfs", () => el("div", {}, el("h2", { textContent: "Indexed PDFs" }),
      el("ol", {}, ...run.pdfs.map((pdf) => el("li", { textContent:
        `${pdf.name} · ${plural(pdf.pages, "page")} · ${plural(pdf.passages, "passage")}` }))),
      el("h2", { textContent: "Retrieved sources" }))],
    !run.sources.length && ["empty", () => el("p", { className: "quiet", textContent: hasSearch(run)
      ? "No matching passages found yet." : "Web searches were skipped and no PDFs were attached." })],
    ...run.sources.map((source) => ["source " + source.id, () => el("article", { className: "source" },
      el("h2", {}, isPDF(source) ? source.title : link(source.url, source.title)),
      el("div", { className: "quiet", textContent: `S${source.id}. ${source.kind}` }),
      el("details", {}, el("summary"))), (article) => {
      const details = article.lastChild;
      setText(details.firstChild, plural(source.passages.length, "retrieved passage"));
      // Passages are only ever added to a source.
      for (const text of source.passages.slice(details.children.length - 1)) details.append(el("p", { className: "passage", textContent: text }));
    }]),
  ];
}

// The position in the run, and what is happening there.
function stage(run) {
  if (run.status === "stopping") return ["Stopping after the current step.", ""];
  if (run.draft) return ["", "Checking each statement against its source."];
  if (run.transcript.length >= run.rounds * 2) return ["", "Writing the guide."];
  const round = Math.floor(run.transcript.length / 2) + 1;
  return [`Round ${round} of ${run.rounds}.`, run.plan.length < round ? `Choosing a question${hasSearch(run) ? " and finding sources" : ""}.`
    : `${run.transcript.length % 2 ? "The critical analyst" : "The researcher"} is responding.`];
}

function progress(run) {
  if (state.fresh) return "The guide is ready.";
  const [position, step] = stage(run);
  const activity = (run.activity || "").trim().replace(/\.+$/, "");
  if (!activity) return `${position} ${step}`.trim();
  const sentence = activity + (/[.!?]"?$/.test(activity) ? "" : ".");
  return sentence.startsWith("Round ") && run.status === "running" ? sentence : `${position} ${sentence}`.trim();
}

const progressPart = (run) => ["progress", () => el("div", { className: "progress" }), (node) => sync(node, [
  ["text", () => el("span"), (text) => setText(text, progress(run))],
  state.fresh && ["read", () => el("button", { type: "button", textContent: "Read the guide", onclick: () => {
    selectTab("guide");
    $("tab-guide").scrollIntoView({ block: "start" });
  } })],
])];

function summary(run) {
  const rounds = Math.floor(run.transcript.length / 2);
  const parts = [active(run) ? `${rounds} of ${plural(run.rounds, "round")} finished` : plural(rounds, "round"), plural(run.sources.length, "source")];
  if (run.pdfs.length) parts.push(plural(run.pdfs.length, "PDF"));
  if (run.guide && run.check.statements && hasSearch(run)) parts.push(`${run.check.confirmed} of ${run.check.statements} statements confirmed`);
  return parts.join(", ");
}

const fullGuide = (run) => `# ${run.topic}\n\n${run.body}\n`;

function download() {
  const url = URL.createObjectURL(new Blob([fullGuide(state.run)], { type: "text/markdown" }));
  el("a", { href: url, download: state.run.id + ".md" }).click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function copy(event) {
  const button = event.currentTarget;
  try {
    await navigator.clipboard.writeText(fullGuide(state.run));
  } catch {
    throw new Error("The browser did not allow copying. Use Download Markdown instead.");
  }
  button.textContent = "Copied";
  announce("Markdown copied.");
  setTimeout(() => { button.textContent = "Copy Markdown"; }, 2000);
}

async function proceed(data) {
  const { id } = state.run;
  await api(runPath(state.run, "continue"), data);
  if (state.id !== id) return renderLibrary(); // The reader has opened something else meanwhile.
  state.tab = "discussion";
  await refresh();
}

async function stop() {
  await api(runPath(state.run, "stop"), {});
  await refresh();
}

function confirmDelete() {
  const run = state.run;
  const problem = el("p", { className: "bad", role: "alert" });
  const confirm = el("button", { type: "button", className: "danger", textContent: "Delete run" });
  const dialog = el("dialog", { "aria-labelledby": "delete-title", "aria-describedby": "delete-text" },
    el("h2", { id: "delete-title", textContent: "Delete this run?" }),
    el("div", { id: "delete-text" },
      el("p", {}, el("strong", { textContent: run.topic })),
      el("p", { textContent: `This removes the saved discussion and its sources${run.pdfs.length ? ", including the text indexed from your PDFs" : ""}. It cannot be undone.` }),
      el("p", { textContent: (run.body ? "Finished guides stay in the output folder." : "This run has no finished guide, so nothing from it is kept.")
        + (run.pdfs.length ? " Your original PDF files are not touched." : "") })),
    problem,
    el("div", { className: "bar" }, el("button", { type: "button", textContent: "Cancel", onclick: () => dialog.close() }), confirm));
  confirm.onclick = () => attempt(confirm, problem, async () => {
    await api(runPath(run, "delete"), {});
    dialog.close();
    if (state.id === run.id) {
      history.replaceState(null, "", location.pathname);
      await navigate();
    } else {
      await renderLibrary();
    }
    announce(`Deleted "${run.topic}".`);
  });
  dialog.onclose = () => dialog.remove();
  $("main").append(dialog);
  dialog.showModal();
}

const actionPart = (label, className, work) => [label, () => {
  const button = el("button", { type: "button", className, textContent: label });
  button.onclick = (event) => attempt(button, $("problem"), () => work(event));
  return button;
}];

const TABS = { guide: ["Guide", guideParts], discussion: ["Discussion", discussionParts], sources: ["Sources", sourcesParts] };

function selectTab(name) {
  state.tab = name;
  render();
  $("tab-" + name).focus({ preventScroll: true });
}

function tabList() {
  const names = Object.keys(TABS);
  const node = el("div", { className: "tabs", role: "tablist", "aria-label": "Parts of this run" }, ...names.map((name) =>
    el("button", { type: "button", role: "tab", id: "tab-" + name, "aria-controls": "panel-" + name, textContent: TABS[name][0], onclick: () => selectTab(name) })));
  node.onkeydown = (event) => {
    const index = names.indexOf(state.tab);
    const next = { ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: names.length - 1 }[event.key];
    if (next === undefined || event.ctrlKey || event.altKey || event.metaKey) return;
    event.preventDefault();
    selectTab(names[(next + names.length) % names.length]);
  };
  return node;
}

function askForm() {
  const input = el("input", { type: "text", id: "question", maxLength: 500, required: true });
  const send = el("button", { className: "primary", textContent: "Research this" });
  const problem = el("p", { className: "bad", role: "alert" });
  const form = el("form", { className: "ask" },
    el("label", { htmlFor: "question", textContent: "Ask a follow-up question" }),
    el("div", {}, input, send),
    el("p", { className: "quiet", textContent: "Adds one round on your question, then rewrites the guide. The current file is kept." }), problem);
  form.onsubmit = (event) => {
    event.preventDefault();
    attempt(send, problem, () => proceed({ question: input.value }));
  };
  return form;
}

function render() {
  const run = state.run;
  const busy = active(run);
  const holdsFocus = () => [$("main"), $("evidence")].some((area) => !area.hidden && area.contains(document.activeElement));
  const hadFocus = state.refocus || holdsFocus();
  state.tab ||= run.body ? "guide" : "discussion";
  if (state.tab === "guide") state.fresh = false;
  document.title = `${run.topic} - Research System`;

  // The discussion shows its own live progress after the latest turn.
  const live = (busy || state.fresh) && state.tab !== "discussion";
  const parts = [
    ["title", () => el("h1", { textContent: run.topic })],
    ["summary", () => el("div", { className: "quiet" }), (node) => setText(node, summary(run))],
    live && progressPart(run),
    run.status === "failed" && ["error " + run.error, () => el("p", { className: "bad", textContent: run.error })],
    run.status === "paused" && ["paused", () => el("p", { textContent: "Paused. Everything so far is saved." })],
    ["bar", () => el("div", { className: "bar" }), (bar) => sync(bar, [
      run.status === "running" && actionPart("Stop", "", stop),
      !busy && !run.guide && actionPart("Continue", "primary", () => proceed({})),
      run.body && actionPart("Copy Markdown", "", copy),
      run.body && actionPart("Download Markdown", "", download),
      !busy && actionPart("Delete", "", confirmDelete),
    ])],
    ["problem", () => el("p", { id: "problem", className: "bad", role: "alert" })],
    ["tabs", tabList, (tabs) => tabs.childNodes.forEach((tab) => {
      const selected = tab.id === "tab-" + state.tab;
      tab.setAttribute("aria-selected", String(selected));
      tab.tabIndex = selected ? 0 : -1;
    })],
    ...Object.entries(TABS).map(([name, [, view]]) => ["panel " + name,
      () => el("div", { role: "tabpanel", id: "panel-" + name, tabIndex: 0, "aria-labelledby": "tab-" + name }), (panel) => {
        panel.hidden = name !== state.tab;
        sync(panel, view(run));
      }]),
    !busy && run.guide && ["ask", askForm],
  ];
  sync($("main"), [["run", () => el("div", { className: "column" }), (column) => sync(column, parts)]]);

  if (!$("evidence").hidden && (state.tab !== "guide" || !document.querySelector(".cite[aria-pressed=true]"))) closeEvidence();
  if (hadFocus && !holdsFocus()) $("tab-" + state.tab).focus({ preventScroll: true });
  state.refocus = false;
}

function readPDF(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error(`Could not read ${file.name}.`));
    reader.onload = () => resolve({ name: file.name, data: reader.result.split(",")[1] });
    reader.readAsDataURL(file);
  });
}

function renderNew() {
  document.title = "Research System";
  const topic = el("input", { type: "text", id: "topic", maxLength: 500, required: true, placeholder: "How do glaciers form?" });
  const rounds = el("input", { type: "number", id: "rounds", min: 1, max: 100, value: 4, required: true, "aria-describedby": "rounds-hint" });
  const files = el("input", { type: "file", id: "pdfs", accept: ".pdf,application/pdf", multiple: true, "aria-describedby": "pdfs-hint" });
  const limits = el("span");
  const allowed = api("pdf-limits").then(({ files, bytes }) => {
    limits.textContent = `Up to ${files} searchable PDFs, ${bytes / 1024 ** 2} MiB total. `;
    return { files, bytes };
  }).catch(() => null);
  const clear = el("button", { type: "button", textContent: "Clear", hidden: true });
  const names = el("div", { className: "quiet" });
  files.onchange = () => {
    clear.hidden = !files.files.length;
    names.textContent = files.files.length > 1 ? Array.from(files.files, file => file.name).join(", ") : "";
  };
  clear.onclick = () => { files.value = ""; files.onchange(); };
  const offline = el("input", { type: "checkbox", id: "offline" });
  const send = el("button", { className: "primary", textContent: "Start research" });
  const problem = el("p", { className: "bad", role: "alert" });
  const form = el("form", {},
    el("label", { htmlFor: "topic", textContent: "Topic or question" }), topic,
    el("label", { htmlFor: "rounds", textContent: "Rounds" }), rounds,
    el("div", { id: "rounds-hint", className: "quiet", textContent: "Each round explores one question. More rounds go deeper and take longer." }),
    el("label", { htmlFor: "pdfs", textContent: "PDF sources (optional)" }),
    el("div", { className: "files" }, files, clear), names,
    el("div", { id: "pdfs-hint", className: "quiet" }, limits, "Text is indexed locally for this run. The model receives opening excerpts and matching passages. Web queries may include terms from your PDFs."),
    el("label", { className: "check" }, offline, el("span", { textContent: "Skip web searches. Attached PDFs will still be searched." })),
    send, problem);
  form.onsubmit = async (event) => {
    event.preventDefault();
    await attempt(send, problem, async () => {
      const selected = Array.from(files.files);
      const max = await allowed;
      if (max && (selected.length > max.files || selected.reduce((sum, file) => sum + file.size, 0) > max.bytes)) {
        throw new Error(limits.textContent);
      }
      if (selected.length) send.textContent = "Indexing PDFs…";
      const data = { topic: topic.value, rounds: Number(rounds.value), offline: offline.checked };
      if (selected.length) data.pdfs = await Promise.all(selected.map(readPDF));
      state.startProblem = "";
      try {
        const { id } = await api("runs", data);
        if (form.isConnected) location.hash = encodeURIComponent(id);
        else await renderLibrary();
      } catch (error) {
        // Indexing takes a while. If the reader has left this form, report the failure beside the library.
        if (!form.isConnected) state.startProblem = error.message;
        drawLibrary();
        throw error;
      }
    });
    send.textContent = "Start research";
  };
  $("main").replaceChildren(el("div", { className: "column" }, el("h1", { textContent: "What do you want to understand?" }), form));
  topic.focus();
}

const LABELS = { running: "Researching now", stopping: "Stopping", paused: "Paused", failed: "Stopped by an error" };

async function renderLibrary() {
  const request = ++state.listing;
  const runs = await api("runs");
  if (request !== state.listing) return; // A later request knows more.
  state.runs = runs;
  drawLibrary();
}

function drawLibrary() {
  if (!state.runs) return;
  const filter = $("filter");
  filter.hidden = state.runs.length < 8 && !filter.value;
  const words = filter.value.toLowerCase().split(/\s+/);
  const shown = state.runs.filter((run) => words.every((word) => run.topic.toLowerCase().includes(word)));
  setText($("library-note"), state.startProblem ? `Your last research did not start. ${state.startProblem}` : !state.runs.length ? "No research yet. Your runs will be listed here." : shown.length ? "" : "No topic matches this filter.");
  sync($("runs"), shown.map((run) => [run.id, () => el("button", { type: "button", onclick: () => { location.hash = encodeURIComponent(run.id); } },
    el("strong", { textContent: run.topic }), el("span")), (button) => {
    setText(button.lastChild, LABELS[run.status] || new Date(run.updated * 1000).toLocaleDateString(undefined, { dateStyle: "medium" }));
    if (run.id === state.id) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }]));
}

// Spoken only when the run reaches another round or stage, not for every step.
function announceProgress(run, before) {
  const [position, step] = active(run) ? stage(run) : ["", ""];
  if (active(run)) announce(position || step);
  else if (before && active(before)) announce(run.status === "done" ? "The guide is ready." : `${LABELS[run.status]}. ${run.error}`);
}

async function refresh() {
  clearTimeout(state.timer);
  const id = state.id;
  const load = ++state.load;
  if (!id) return;
  try {
    const run = await api("runs/" + encodeURIComponent(id));
    if (load !== state.load) return;
    const before = state.run;
    if (active(run)) state.fresh = false;
    else if (before && active(before)) state.fresh = run.status === "done";
    state.run = run;
    render();
    if (state.lost) $("problem").textContent = "";
    state.lost = false;
    announceProgress(run, before);
    const signature = JSON.stringify([run.status, run.transcript.length]);
    if (signature !== state.signature) {
      await renderLibrary();
      state.signature = signature;
    }
  } catch (error) {
    if (load !== state.load) return;
    state.lost = true;
    if ($("problem")) setText($("problem"), error.message);
    else sync($("main"), [["error", () => el("div", { className: "column" }, el("p", { className: "bad", role: "alert" })), (node) => setText(node.firstChild, error.message)]]);
    if (error.status === 404) return renderLibrary();
  }
  if (load === state.load && (!state.run || state.lost || active(state.run))) state.timer = setTimeout(refresh, 1500);
}

function currentId() {
  const id = location.hash.slice(1);
  try {
    return decodeURIComponent(id);
  } catch {
    return id; // A malformed address names no run, which the server then reports.
  }
}

async function navigate() {
  clearTimeout(state.timer);
  Object.assign(state, { id: currentId(), run: null, tab: "", signature: "", fresh: false, lost: false, load: state.load + 1,
    refocus: $("main").contains(document.activeElement) });
  $("evidence").hidden = true;
  $("main").replaceChildren();
  $("main").scrollTop = 0;
  announce("");
  drawLibrary();
  if (state.id) return refresh();
  renderNew();
  return renderLibrary();
}

async function showModel() {
  const status = await api("status");
  $("model").textContent = status.problem || `Using ${status.model} (${status.label})`;
  $("model").className = status.problem ? "bad" : "quiet";
}

const report = (error) => { $("model").textContent = error.message; $("model").className = "bad"; };
$("new").onclick = () => { if (location.hash) location.hash = ""; else renderNew(); };
$("skip").onclick = () => $("main").focus();
$("filter").oninput = drawLibrary;
addEventListener("hashchange", () => navigate().catch(report));
addEventListener("keydown", (event) => { if (event.key === "Escape" && !$("evidence").hidden) closeEvidence(); });
navigate().catch(report);
showModel().catch(report);
setInterval(() => showModel().then(renderLibrary).catch(report), 30000);
