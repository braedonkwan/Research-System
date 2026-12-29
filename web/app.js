"use strict";
// Topics, sources and model output are untrusted, so every node is built with textContent.

const $ = (id) => document.getElementById(id);
const state = { id: null, run: null, tab: "guide", signature: "", timer: 0, load: 0 };

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key in node) node[key] = value;
    else node.setAttribute(key, value);
  }
  node.append(...children.filter((child) => child !== null && child !== ""));
  return node;
}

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
  const result = await response.json();
  if (!response.ok) throw new Error(result.error);
  return result;
}

const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;
const active = (run) => run.status === "running" || run.status === "stopping";
const hasSearch = (run) => !run.offline || run.pdfs.length > 0;

// Markdown

const link = (url, text) => el("a", { href: url, target: "_blank", rel: "noopener noreferrer", textContent: text });

const INLINE = new RegExp([
  "\\uE000(\\d+)\\uE001",                          // 1: citation placeholder
  "`([^`]+)`",                                     // 2: code
  "\\[((?:\\\\.|[^\\]\\\\])+)\\]\\((https?://[^)\\s]+)\\)", // 3, 4: link
  "\\*\\*(.+?)\\*\\*(?!\\*)",                      // 5: bold
  "(?<![\\w*])\\*(?![\\s*])(.+?)(?<![\\s*])\\*(?![\\w*])", // 6: italic
  "\\\\([\\[\\]\\\\*_`<>])",                       // 7: escaped character
].join("|"), "gu");

function inline(text, cite) {
  const nodes = [];
  let position = 0;
  for (const match of text.matchAll(INLINE)) {
    nodes.push(text.slice(position, match.index));
    position = match.index + match[0].length;
    if (match[1] !== undefined) nodes.push(cite(Number(match[1])));
    else if (match[2] !== undefined) nodes.push(el("code", { textContent: match[2] }));
    else if (match[3] !== undefined) nodes.push(link(match[4], match[3].replace(/\\(.)/g, "$1")));
    else if (match[5] !== undefined) nodes.push(el("strong", {}, ...inline(match[5], cite)));
    else if (match[6] !== undefined) nodes.push(el("em", {}, ...inline(match[6], cite)));
    else nodes.push(match[7]);
  }
  nodes.push(text.slice(position));
  return nodes.filter((node) => node !== "");
}

const ITEM = /^(\s*)(?:([-*+])|(\d+)[.)])\s+(.*)$/;

function markdown(text, cite = () => "") {
  const lines = text.split(/\r?\n/);
  const root = el("div", { className: "prose" });
  let index = 0;
  while (index < lines.length) {
    const line = lines[index];
    const heading = line.match(/^(#{1,6})\s+(.*)$/);
    if (!line.trim()) {
      index += 1;
    } else if (/^\s*```/.test(line)) {
      const code = [];
      for (index += 1; index < lines.length && !/^\s*```/.test(lines[index]); index += 1) code.push(lines[index]);
      index += 1;
      root.append(el("pre", {}, el("code", { textContent: code.join("\n") })));
    } else if (heading) {
      const level = Math.min(4, Math.max(2, heading[1].length));
      root.append(el("h" + level, {}, ...inline(heading[2], cite)));
      index += 1;
    } else if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) {
      root.append(el("hr"));
      index += 1;
    } else if (line.includes("|") && /^[\s|:-]*-[\s|:-]*$/.test(lines[index + 1] || "") && lines[index + 1].includes("|")) {
      const cells = (row, tag) => el("tr", {}, ...row.trim().replace(/^\||\|$/g, "").split("|")
        .map((cell) => el(tag, {}, ...inline(cell.trim(), cite))));
      const table = el("table", {}, cells(line, "th"));
      for (index += 2; index < lines.length && lines[index].includes("|"); index += 1) table.append(cells(lines[index], "td"));
      root.append(el("div", { className: "table" }, table));
    } else if (ITEM.test(line)) {
      index = list(lines, index, root, cite);
    } else if (/^\s*>/.test(line)) {
      const quote = [];
      for (; index < lines.length && /^\s*>/.test(lines[index]); index += 1) quote.push(lines[index].replace(/^\s*>\s?/, ""));
      root.append(el("blockquote", {}, ...inline(quote.join(" "), cite)));
    } else {
      const paragraph = [line];
      for (index += 1; index < lines.length && lines[index].trim() && !/^(#{1,6}\s|\s*```|\s*>)/.test(lines[index])
        && !ITEM.test(lines[index]); index += 1) paragraph.push(lines[index]);
      root.append(el("p", {}, ...inline(paragraph.join(" "), cite)));
    }
  }
  return root;
}

function list(lines, index, parent, cite) {
  const first = lines[index].match(ITEM);
  const indent = first[1].length;
  const node = first[2] ? el("ul") : el("ol", { start: Number(first[3]) });
  parent.append(node);
  while (index < lines.length) {
    const item = lines[index].match(ITEM);
    if (item && item[1].length > indent + 1 && node.lastChild) {
      index = list(lines, index, node.lastChild, cite);
    } else if (item && item[1].length >= indent && Boolean(item[2]) === Boolean(first[2])) {
      node.append(el("li", {}, ...inline(item[4], cite)));
      index += 1;
    } else if (!lines[index].trim() && ITEM.test(lines[index + 1] || "")) {
      index += 1;
    } else if (!item && /^\s+\S/.test(lines[index]) && node.lastChild) {
      node.lastChild.append(" ", ...inline(lines[index].trim(), cite));
      index += 1;
    } else {
      break;
    }
  }
  return index;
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
  if (pressed) {
    pressed.setAttribute("aria-pressed", "false");
    pressed.focus();
  }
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
}

// Views

function guideView(run) {
  if (!run.body) {
    return el("p", { className: "quiet", textContent: active(run)
      ? "The guide appears here once the discussion is finished. Follow it live under Discussion."
      : "No guide yet. Continue this run to finish it." });
  }
  const view = el("div");
  if (!run.guide) view.append(el("p", { className: "quiet", textContent: "This is the previous guide. A new one replaces it when this run finishes." }));
  let count = 0;
  const text = run.body.replace(/<a id="pdf-\d+-page-\d+"><\/a>/g, "")
    .replace(/\[\[\d+\]\]\([^)\s]+\)/g, (whole) => count < run.citations.length ? `\uE000${count++}\uE001` : whole);
  view.append(markdown(text, (index) => {
    const citation = run.citations[index];
    if (!citation) return "";
    const button = el("button", { type: "button", className: "cite", textContent: citation.number, "aria-pressed": "false",
      "aria-label": `Show evidence from source ${citation.number}` });
    button.onclick = () => showEvidence(run, citation, button);
    return button;
  }));
  return view;
}

function discussionView(run) {
  const view = el("div");
  run.plan.forEach((step, index) => {
    const round = el("section", { className: "round" },
      el("h2", { textContent: step.question }),
      el("div", { className: "quiet", textContent: `Round ${index + 1}` + (hasSearch(run) ? `. Searched "${step.query}"` : "") }));
    for (const turn of run.transcript.slice(index * 2, index * 2 + 2)) {
      const split = turn.indexOf(": ");
      round.append(el("div", { className: "turn" }, el("h3", { textContent: turn.slice(0, split) }), markdown(turn.slice(split + 2))));
    }
    view.append(round);
  });
  if (active(run)) view.append(el("p", { className: "quiet", role: "status", textContent: stage(run) }));
  else if (!run.plan.length) view.append(el("p", { className: "quiet", textContent: "The discussion has not started." }));
  return view;
}

function sourcesView(run) {
  const view = el("div");
  if (run.pdfs.length) {
    view.append(el("h2", { textContent: "Indexed PDFs" }),
      el("ol", {}, ...run.pdfs.map((pdf) => el("li", { textContent:
        `${pdf.name} · ${plural(pdf.pages, "page")} · ${plural(pdf.passages, "passage")}` }))),
      el("h2", { textContent: "Retrieved sources" }));
  }
  if (!run.sources.length) {
    view.append(el("p", { className: "quiet", textContent: hasSearch(run)
      ? "No matching passages found yet." : "Web searches were skipped and no PDFs were attached." }));
  }
  view.append(...run.sources.map((source) => el("article", { className: "source" },
    el("h2", {}, source.url.startsWith("#pdf-") ? source.title : link(source.url, source.title)),
    el("div", { className: "quiet", textContent: `S${source.id}. ${source.kind}` }),
    el("details", {}, el("summary", { textContent: plural(source.passages.length, "retrieved passage") }),
      ...source.passages.map((text) => el("p", { className: "passage", textContent: text }))))));
  return view;
}

function stage(run) {
  if (run.status === "stopping") return "Stopping after the current step.";
  if (run.draft) return "Checking each statement against its source.";
  if (run.transcript.length >= run.rounds * 2) return "Writing the guide.";
  const round = Math.floor(run.transcript.length / 2) + 1;
  if (run.plan.length < round) return `Round ${round} of ${run.rounds}. Choosing a question${hasSearch(run) ? " and finding sources" : ""}.`;
  return `Round ${round} of ${run.rounds}. ${run.transcript.length % 2 ? "The critical analyst" : "The researcher"} is responding.`;
}

function summary(run) {
  const rounds = Math.floor(run.transcript.length / 2);
  const parts = [active(run) ? `${rounds} of ${plural(run.rounds, "round")} finished` : plural(rounds, "round"), plural(run.sources.length, "source")];
  if (run.pdfs.length) parts.push(plural(run.pdfs.length, "PDF"));
  if (run.guide && run.check.statements && hasSearch(run)) parts.push(`${run.check.confirmed} of ${run.check.statements} statements confirmed`);
  return parts.join(", ");
}

function download(run) {
  const url = URL.createObjectURL(new Blob([`# ${run.topic}\n\n${run.body}\n`], { type: "text/markdown" }));
  el("a", { href: url, download: run.id + ".md" }).click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function action(label, className, work) {
  const button = el("button", { type: "button", className, textContent: label });
  button.onclick = async () => {
    button.disabled = true;
    try {
      await work();
    } catch (error) {
      $("problem").textContent = error.message;
      button.disabled = false;
    }
  };
  return button;
}

function render() {
  const run = state.run;
  const busy = active(run);
  const typed = $("question") ? { value: $("question").value, focused: document.activeElement === $("question") } : null;
  const scroll = $("main").scrollTop;
  const tab = document.activeElement?.dataset?.tab;
  $("evidence").hidden = true;
  document.title = `${run.topic} - Research System`;

  const bar = el("div", { className: "bar" });
  const proceed = (data) => async () => { await api(`runs/${encodeURIComponent(run.id)}/continue`, data); state.tab = "discussion"; await refresh(); };
  if (run.status === "running") bar.append(action("Stop", "", async () => { await api(`runs/${encodeURIComponent(run.id)}/stop`, {}); await refresh(); }));
  if (!busy && !run.guide) bar.append(action("Continue", "primary", proceed({})));
  if (run.body) bar.append(action("Download Markdown", "", async () => download(run)));
  // The discussion shows its own live status after the latest turn.
  const status = busy ? (state.tab === "discussion" ? "" : stage(run)) : run.status === "failed" ? run.error : run.status === "paused" ? "Paused. Everything so far is saved." : "";

  const views = { guide: guideView, discussion: discussionView, sources: sourcesView };
  const names = { guide: "Guide", discussion: "Discussion", sources: "Sources" };
  const tabs = el("div", { className: "tabs", role: "tablist" }, ...Object.keys(views).map((name) => {
    const button = el("button", { type: "button", role: "tab", textContent: names[name], "aria-selected": String(state.tab === name) });
    button.dataset.tab = name;
    button.onclick = () => { state.tab = name; render(); };
    return button;
  }));

  const column = el("div", { className: "column" },
    el("h1", { textContent: run.topic }),
    el("div", { className: "quiet", textContent: summary(run) }),
    status ? el("p", { className: run.status === "failed" ? "bad" : "", role: "status", textContent: status }) : "",
    bar.childNodes.length ? bar : "",
    el("p", { id: "problem", className: "bad", role: "alert" }),
    tabs,
    el("div", { role: "tabpanel" }, views[state.tab](run)));

  if (!busy && run.guide) {
    const input = el("input", { type: "text", id: "question", maxLength: 500, required: true, value: typed?.value || "" });
    const send = el("button", { className: "primary", textContent: "Research this" });
    const form = el("form", { className: "ask" },
      el("label", { htmlFor: "question", textContent: "Ask a follow-up question" }),
      el("div", {}, input, send),
      el("p", { className: "quiet", textContent: "Adds one round on your question, then rewrites the guide. The current file is kept." }));
    form.onsubmit = async (event) => {
      event.preventDefault();
      send.disabled = true;
      try {
        await proceed({ question: input.value })();
      } catch (error) {
        $("problem").textContent = error.message;
        $("problem").scrollIntoView({ block: "center" });
        send.disabled = false;
      }
    };
    column.append(form);
  }
  $("main").replaceChildren(column);
  $("main").scrollTop = scroll;
  if (typed?.focused) $("question")?.focus();
  if (tab) document.querySelector(`[data-tab="${tab}"]`)?.focus();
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
  $("evidence").hidden = true;
  const topic = el("input", { type: "text", id: "topic", maxLength: 500, required: true, placeholder: "How do glaciers form?" });
  const rounds = el("input", { type: "number", id: "rounds", min: 1, max: 100, value: 4, required: true });
  const files = el("input", { type: "file", id: "pdfs", accept: ".pdf,application/pdf", multiple: true });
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
    el("div", { className: "quiet", textContent: "Each round explores one question. More rounds go deeper and take longer." }),
    el("label", { htmlFor: "pdfs", textContent: "PDF sources (optional)" }),
    el("div", { className: "files" }, files, clear), names,
    el("div", { className: "quiet" }, limits, "Text is indexed locally for this run. The model receives opening excerpts and matching passages. Web queries may include terms from your PDFs."),
    el("label", { className: "check" }, offline, el("span", { textContent: "Skip web searches. Attached PDFs will still be searched." })),
    send, problem);
  form.onsubmit = async (event) => {
    event.preventDefault();
    send.disabled = true;
    problem.textContent = "";
    try {
      const selected = Array.from(files.files);
      const max = await allowed;
      if (max && (selected.length > max.files || selected.reduce((sum, file) => sum + file.size, 0) > max.bytes)) {
        throw new Error(limits.textContent);
      }
      if (selected.length) send.textContent = "Indexing PDFs…";
      const data = { topic: topic.value, rounds: Number(rounds.value), offline: offline.checked };
      if (selected.length) data.pdfs = await Promise.all(selected.map(readPDF));
      const { id } = await api("runs", data);
      state.tab = "discussion";
      location.hash = encodeURIComponent(id);
    } catch (error) {
      problem.textContent = error.message;
      send.textContent = "Start research";
      send.disabled = false;
    }
  };
  $("main").replaceChildren(el("div", { className: "column" }, el("h1", { textContent: "What do you want to understand?" }), form));
  topic.focus();
}

const LABELS = { running: "Researching now", stopping: "Stopping", paused: "Paused", failed: "Stopped by an error" };

async function renderLibrary() {
  const runs = await api("runs");
  $("runs").replaceChildren(...runs.map((run) => {
    const button = el("button", { type: "button" }, el("strong", { textContent: run.topic }),
      el("span", { textContent: LABELS[run.status] || new Date(run.updated * 1000).toLocaleDateString(undefined, { dateStyle: "medium" }) }));
    if (run.id === state.id) button.setAttribute("aria-current", "page");
    button.onclick = () => { state.tab = "guide"; location.hash = encodeURIComponent(run.id); };
    return button;
  }));
}

async function refresh() {
  clearTimeout(state.timer);
  const id = state.id;
  const load = ++state.load;
  if (!id) return;
  try {
    const run = await api("runs/" + encodeURIComponent(id));
    if (load !== state.load) return;
    const signature = JSON.stringify([run.status, run.error, run.rounds, run.plan.length, run.transcript.length, run.sources.length, run.draft.length, run.guide]);
    if (signature !== state.signature) {
      if (state.run?.id === id && active(state.run) && run.status === "done") state.tab = "guide";
      state.run = run;
      state.signature = signature;
      render();
      await renderLibrary();
    }
  } catch (error) {
    if (load !== state.load) return;
    state.signature = "";
    if ($("problem")) $("problem").textContent = error.message;
    else $("main").replaceChildren(el("div", { className: "column" }, el("p", { className: "bad", textContent: error.message })));
  }
  if (load === state.load && (!state.run || active(state.run))) state.timer = setTimeout(refresh, 1500);
}

async function navigate() {
  state.id = decodeURIComponent(location.hash.slice(1)) || null;
  state.run = null;
  state.signature = "";
  $("main").replaceChildren();
  $("main").scrollTop = 0;
  if (state.id) {
    await refresh();
  } else {
    clearTimeout(state.timer);
    state.load += 1;
    renderNew();
    await renderLibrary();
  }
}

async function showModel() {
  const status = await api("status");
  $("model").textContent = status.problem || `Using ${status.model} (${status.label})`;
  $("model").className = status.problem ? "bad" : "quiet";
}

$("new").onclick = () => { if (location.hash) location.hash = ""; else renderNew(); };
addEventListener("hashchange", () => navigate().catch(report));
addEventListener("keydown", (event) => { if (event.key === "Escape" && !$("evidence").hidden) closeEvidence(); });
const report = (error) => { $("model").textContent = error.message; $("model").className = "bad"; };
navigate().catch(report);
showModel().catch(report);
setInterval(() => showModel().catch(report), 30000);
