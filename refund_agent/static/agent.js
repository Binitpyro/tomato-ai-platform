// The chat page. Everything that a customer, a model or a tool wrote goes in as text (textContent),
// never as HTML.

const $ = (id) => document.getElementById(id);
const rupees = (n, digits = 2) => "₹" + n.toLocaleString("en-IN", { maximumFractionDigits: digits });
const number = (n) => n.toLocaleString("en-IN");

const DECISIONS = {
  approve: ["✓", "Full refund", "good"],
  partial: ["✓", "Partial refund", "good"],
  deny: ["✕", "No refund", "bad"],
  escalate: ["→", "A person takes over", "wait"],
  ask: ["…", "Nothing decided yet", "idle"],
};
// What a tool has done, because its step arrives when it is finished.
const TOOLS = {
  find_orders: "Found the orders",
  check_refund_policy: "Checked the refund rules",
  issue_refund: "Paid the refund",
  escalate: "Told a person",
};

let session = null; // the server names it with the first answer
let running = null; // stops the request that runs now

/** make("p", "note", "text", child, ...): an element. Strings become text. */
function make(tag, className, ...children) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  element.append(...children);
  return element;
}

function say(who, text, ...more) {
  const names = { customer: "You: ", agent: "Agent: ", "agent problem": "Problem: " };
  const speaker = make("span", "speaker", names[who]);
  $("chat").append(make("div", `said ${who}`, speaker, text, ...more));
}

// ---------------------------------------------------------------- one message

async function send(text, again = false) {
  if (running) return;
  running = new AbortController();
  const mine = running; // "New chat" replaces it, and then nothing of this answer may appear
  $("send").setAttribute("aria-disabled", "true");
  // The button that was pressed goes away now, and the keyboard must not start at the top again.
  if (document.activeElement.closest("#examples, #chat")) $("chat").focus({ preventScroll: true });
  $("examples").hidden = true;
  $("empty").hidden = true;
  if (!again) say("customer", text);
  $("progress").textContent = "Reading your message";
  const turn = new Turn(text);
  try {
    const result = await ask(text, mine.signal, (event) => {
      if (event.session) keep(event.session);
      turn.add(event);
      $("progress").textContent = progressOf(event);
    });
    keep(result.session);
    say("agent", result.customer_message);
    $("chat").append(bill(result, turn.steps));
  } catch (error) {
    if (mine.signal.aborted) return;
    const button = make("button", "", "Try again");
    button.type = "button";
    button.onclick = () => {
      if (running) return;
      send(text, true);
      button.parentElement.remove();
    };
    say("agent problem", error.message, button);
  } finally {
    if (running === mine) {
      running = null;
      $("progress").textContent = "";
      $("send").removeAttribute("aria-disabled");
      $("chat").lastElementChild.scrollIntoView({ block: "nearest" });
    }
  }
}

/** Sends the message, calls onStep for each step, and returns the result. */
async function ask(message, signal, onStep) {
  const lost = "The connection was lost. Please try again.";
  let response;
  try {
    response = await fetch("api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message, session, stream: true }),
      signal,
    });
  } catch {
    throw new Error(lost);
  }
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new Error(body?.error?.message ?? "The agent is not available. Please try again in a minute.");
  }
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let rest = "";
  while (true) {
    const { done, value } = await reader.read().catch(() => ({ done: true }));
    if (done) throw new Error(lost);
    const events = (rest + value).split("\n\n");
    rest = events.pop(); // the beginning of the next one
    for (const line of events) {
      const event = JSON.parse(line.slice("data: ".length));
      if (event.error) throw new Error(event.error.message);
      if (event.type === "result") return event;
      onStep(event);
    }
  }
}

function keep(id) {
  session = id;
  $("trace-link").href = "/session?id=" + encodeURIComponent(id);
  $("traces").hidden = false;
}

function progressOf(event) {
  if (event.type === "tool" && !event.result.error) return TOOLS[event.tool];
  return event.type === "message" ? "Asking the model" : "Working on it";
}

function bill(result, steps) {
  const [sign, name, colour] = DECISIONS[result.decision];
  const icon = make("span", "", sign + " ");
  icon.setAttribute("aria-hidden", "true");
  const total = make(
    "p", "total",
    make("span", colour, icon, name),
    make("span", "amount", rupees(result.amount_inr)),
  );
  const link = make("a", "jump", `See the ${steps} steps behind this`);
  link.href = "#behind-the-scenes";
  const why = result.decision === "ask" ? "" : result.reason;
  return make("div", "bill", total, make("p", "note", why), link);
}

// ---------------------------------------------------------------- behind the scenes

/** The steps of one message, in the panel. */
class Turn {
  constructor(text) {
    this.text = text;
    this.steps = this.calls = this.tokens = this.cost = this.ms = 0;
    this.list = make("ol");
    this.sum = make("p", "sum");
    this.sum.hidden = true;
    $("turns").append(make("div", "turn", this.list, this.sum));
  }

  add(event) {
    this.steps += 1;
    this.list.append(this[event.type](event));
  }

  message({ provider_saw }) {
    const hidden = provider_saw !== this.text;
    return step("message", hidden ? "The gateway hid personal data" : "Nothing personal to hide", [
      ["You wrote", this.text],
      ["Provider was shown", marked(provider_saw)],
    ]);
  }

  model(event) {
    this.calls += 1;
    this.tokens += event.tokens_in + event.tokens_out;
    this.cost += event.cost_inr ?? 0;
    this.ms += event.ms;
    this.sum.hidden = false;
    this.sum.textContent =
      `Together: ${this.calls} model ${this.calls === 1 ? "call" : "calls"}, ${number(this.tokens)} tokens, ` +
      `${rupees(this.cost, 4)}, ${(this.ms / 1000).toFixed(1)} s`;
    const price = event.cost_inr === null ? "price unknown" : rupees(event.cost_inr, 4);
    return step("model", `Model call ${event.step}`, [
      ["Answered by", `${event.model} (provider: ${event.provider ?? "unknown"})`],
      ["Used", `${number(event.tokens_in)} tokens in, ${number(event.tokens_out)} out, ${price}, ${number(event.ms)} ms`],
    ]);
  }

  tool(event) {
    const { tool, result, provider_saw } = event;
    const facts = [["Model wrote", marked(provider_saw)]];
    if (provider_saw !== event.arguments) facts.push(["Tool received", event.arguments]);
    if (result.error) facts.push(["Refused", result.error]);
    if (result.orders) facts.push(["Found", result.orders.map((order) => order.order_id).join(", ")]);
    if (result.why) facts.push(["Rules say", result.why]);
    if (result.refunded_inr) facts.push(["Paid", rupees(result.refunded_inr)]);
    const item = step(result.error ? "tool wrong" : "tool", `Tool ${tool}`, facts);
    if (!result.error) {
      const text = JSON.stringify(result, null, 2);
      item.append(make("details", "", make("summary", "", "Result of the tool"), make("pre", "", text)));
    }
    return item;
  }

  correction({ text }) {
    return step("wrong", "The answer did not fit what the tools did", [["Sent back", text]]);
  }
}

function step(className, title, facts) {
  const list = make("dl", "facts");
  for (const [name, value] of facts) list.append(make("dt", "", name), make("dd", "", value));
  return make("li", className, make("h3", "", title), list);
}

/** The text, with every placeholder such as [PHONE_1] highlighted. */
function marked(text) {
  const parts = text.split(/(\[(?:PHONE|EMAIL|AADHAAR|PAN|CARD|UPI)_\d+\])/);
  const nodes = parts.map((part, i) => (i % 2 ? make("mark", "", part) : part));
  return make("span", "", ...nodes);
}

// ---------------------------------------------------------------- the controls

function newChat() {
  running?.abort();
  running = session = null;
  $("chat").replaceChildren();
  $("turns").replaceChildren();
  $("progress").textContent = "";
  $("send").removeAttribute("aria-disabled");
  $("examples").hidden = $("empty").hidden = false;
  $("traces").hidden = true;
}

$("new").onclick = () => {
  newChat();
  $("message").focus();
};
$("form").onsubmit = (event) => {
  event.preventDefault();
  const text = $("message").value.trim();
  if (!text || running) return;
  $("message").value = "";
  send(text);
};
$("message").onkeydown = (event) => {
  // Enter sends and Shift+Enter makes a new line. Not while a Hindi keyboard still builds a word.
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    $("form").requestSubmit();
  }
};

for (const button of document.querySelectorAll("#examples button")) button.onclick = () => send(button.title);
