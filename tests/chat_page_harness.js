// Runs a chat page's own <script> against a minimal DOM and a fake server, for
// tests/test_chat_pages.py. Plain Node, no packages.
//
// stdin: {script, action, outcome, answer}. `answer` is the bot's reply. `action` is "note", "like" or "dislike";
// `outcome` is the HTTP status that POST /notes returns, or "network-failure".
// stdout: what the visitor sees afterwards, and the body the page sent.
"use strict";
const vm = require("node:vm");

class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.parent = null;
    this.listeners = {};
    this.attributes = {};
    this.className = "";
    this.text = "";
    this.value = "";
    this.disabled = false;
    this.classList = { add: (name) => { this.className += " " + name; } };
  }
  appendChild(child) {
    child.remove();
    child.parent = this;
    this.children.push(child);
    return child;
  }
  remove() {
    if (this.parent) this.parent.children = this.parent.children.filter((c) => c !== this);
    this.parent = null;
  }
  get textContent() {
    return this.text + this.children.map((c) => c.textContent).join("");
  }
  set textContent(value) {
    for (const child of [...this.children]) child.remove();
    this.text = String(value);
  }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener(type, listener) { (this.listeners[type] ||= []).push(listener); }
  focus() {}
  // Resolves when the page's own (async) click handlers have finished.
  async click() {
    if (this.disabled) throw new Error("clicked a disabled " + this.tag);
    for (const listener of this.listeners.click || []) await listener({ preventDefault() {} });
  }
  all() { return this.children.flatMap((c) => [c, ...c.all()]); }
  find(what, test) {
    const found = this.all().filter(test);
    if (found.length !== 1) throw new Error(`expected one ${what}, found ${found.length}`);
    return found[0];
  }
  byClass(name) { return this.find("." + name, (e) => e.className.split(" ").includes(name)); }
  button(text) { return this.find(`button "${text}"`, (e) => e.tag === "button" && e.textContent === text); }
}

function reply(status, body) {
  return {
    status,
    ok: status >= 200 && status < 300,
    headers: { has: (name) => name === "Retry-After" && (status === 429 || status === 503) },
    json: async () => body,
  };
}

async function main({ script, action, outcome, answer }) {
  const byId = { chat: new Element("div"), question: new Element("textarea"), send: new Element("button") };
  const notes = [];
  async function fetch(url, options) {
    if (url.endsWith("/ask")) {
      return reply(200, { text: answer, found_in_kb: true, conversation_id: 7, session_id: "s" });
    }
    if (url !== "/notes" || options.method !== "POST") throw new Error("unexpected request: " + url);
    notes.push(JSON.parse(options.body));
    if (outcome === "network-failure") throw new TypeError("Failed to fetch");
    return reply(outcome, { detail: "technical detail" });
  }
  const document = {
    getElementById: (id) => byId[id],
    createElement: (tag) => new Element(tag),
    createTextNode: (text) => Object.assign(new Element("#text"), { text }),
  };
  vm.runInNewContext(script, { document, fetch });

  // Ask a question, so that the page itself adds the note controls.
  byId.question.value = "question";
  await byId.send.click();
  const actions = byId.chat.byClass("note-actions");
  const row = actions.parent;

  const markup = (e) => {
    const inner = e.text + e.children.map(markup).join("");
    if (e.tag === "a") return `<a ${e.href}>${inner}</a>`;
    return e.tag === "strong" ? `<b>${inner}</b>` : inner;
  };
  const bubble = markup(row.byClass("bubble"));

  let maxLength = null;
  if (action === "note") {
    await actions.button("💬 יש לך הערה?").click();
    const box = row.byClass("note-box");
    const input = box.find("textarea", (e) => e.tag === "textarea");
    maxLength = input.maxLength;
    input.value = "  my note  ";
    await box.button("שלח").click();
  } else {
    await actions.button(action === "like" ? "👍" : "👎").click();
  }

  const box = row.all().find((e) => e.className === "note-box");
  return {
    bubble,
    notes,
    maxLength,
    box: box ? box.textContent : null,
    controls: actions.textContent,
    buttons: actions.all().filter((e) => e.tag === "button").length,
    page: byId.chat.textContent,
  };
}

let input = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => { input += chunk; });
process.stdin.on("end", () => {
  main(JSON.parse(input)).then(
    (result) => process.stdout.write(JSON.stringify(result)),
    (error) => { console.error(error); process.exitCode = 1; },
  );
});
