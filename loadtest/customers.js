"use k6 = v2.3.0";
"use k6 with k6/x/sse = v0.2.0";
// 50 customers on this computer talk to the live site, over the internet and with real models.
// README.md says how to run it. overhead.js measures the gateway alone, with an invented provider.
import { sleep } from "k6";
import http from "k6/http";
import { Counter, Trend } from "k6/metrics";
import sse from "k6/x/sse";

const SITE = __ENV.SITE; // without a slash at the end
const CUSTOMERS = 50;
const QUESTIONS = 3; // each. 150 answers are about a tenth of what Cloudflare gives away in a day

export const options = {
  scenarios: {
    customers: {
      executor: "per-vu-iterations",
      vus: CUSTOMERS,
      iterations: QUESTIONS,
      maxDuration: "3m",
    },
  },
  summaryTrendStats: ["count", "p(50)", "p(95)", "max"],
};

const first = new Trend("first_text");
const whole = new Trend("whole_answer");
const errors = new Counter("errors");
const cached = new Counter("cached");

export function setup() {
  const headers = { "Content-Type": "application/json" };
  const limits = JSON.stringify({ rpm: 10000, budget_inr: 100 });
  const team = http.post(`${SITE}/api/eval/team`, limits, { headers });
  if (team.status !== 200) throw new Error(`/api/eval/team answered ${team.status}`);
  return { key: team.json("api_key"), startedAt: new Date().toISOString() };
}

export default function ({ key }) {
  // All 50 ask within the first second. Later everybody has a pace of their own.
  sleep(__ITER === 0 ? Math.random() : 3 + Math.random() * 5);

  const params = {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${key}` },
    body: JSON.stringify({
      model: "auto",
      stream: true,
      max_tokens: 200,
      messages: [{ role: "user", content: question() }],
    }),
    timeout: "60s",
  };
  let firstAt = 0;
  let finished = false;
  let failure = "";
  const start = Date.now();
  const response = sse.open(`${SITE}/v1/chat/completions`, params, (client) => {
    client.on("event", ({ data }) => {
      if (data === "[DONE]") finished = true;
      else if (!firstAt && data && JSON.parse(data).choices?.[0]?.delta?.content) firstAt = Date.now();
    });
    client.on("error", (error) => {
      failure = failure || String(error.error ? error.error() : error);
    });
  });
  if (response.status !== 200 || !firstAt || !finished) {
    errors.add(1);
    console.error(`status ${response.status} ${failure}`);
    return;
  }
  first.add(firstAt - start);
  whole.add(Date.now() - start);
  if (response.headers["X-Tomato-Cache"] === "hit") cached.add(1);
}

const pick = (list) => list[Math.floor(Math.random() * list.length)];
const DISHES = ["masala dosa", "paneer tikka", "chicken biryani", "veg pulao", "butter naan", "idli",
  "fish curry", "chole bhature", "mango lassi", "gulab jamun", "dal makhani", "momos"];

function question() {
  const [dish, other] = [pick(DISHES), pick(DISHES)];
  const minutes = 10 + Math.floor(Math.random() * 80);
  return pick([
    `My ${dish} came ${minutes} minutes late and was cold. What can I do?`,
    `I ordered ${dish} but got ${other}. Write a short complaint for me.`,
    `Which drink goes well with ${dish}, and why?`,
    `Is ${dish} a good dinner for ${minutes} people, and how much should I order?`,
    `Explain in five sentences how ${dish} is made.`,
    `Suggest a menu for a family of ${2 + (minutes % 6)} that likes ${dish} and ${other}.`,
  ]);
}

export function handleSummary({ metrics, setup_data: data }) {
  const count = (name) => metrics[name]?.values.count ?? 0;
  if (!count("first_text")) return { stdout: "\nNO RESULT: not one good answer.\n" };
  const row = (label, name) =>
    `| ${label} | ${["p(50)", "p(95)", "max"].map((p) => Math.round(metrics[name].values[p])).join(" | ")} |`;
  return {
    stdout: `
${CUSTOMERS} customers, ${QUESTIONS} questions each, against ${SITE}, from ${data.startedAt}

| Milliseconds, seen by the customer | p50 | p95 | longest |
| --- | ---: | ---: | ---: |
${row("First words", "first_text")}
${row("Whole answer", "whole_answer")}

Good answers: ${count("first_text")}, from the cache: ${count("cached")}, errors: ${count("errors")}
`,
  };
}
