"use k6 = v2.3.0";
"use k6 with k6/x/sse = v0.2.0";
// How much time does the gateway add to a streamed answer? README.md says how to run this.
//
// 50 streams run at once, first straight against the mock provider, then through the gateway.
// Both get the same answer at the same pace, so the difference is what the gateway added.
import { sleep } from "k6";
import exec from "k6/execution";
import http from "k6/http";
import { Counter, Trend } from "k6/metrics";
// Plain k6 hands over a response when it is complete, and its "waiting" time stops at the first
// header, which may be long before the first token. This module calls us for every event instead.
import sse from "k6/x/sse";

const MOCK = __ENV.MOCK_URL || "http://mock:8000";
const GATEWAY = __ENV.GATEWAY_URL || "http://gateway:8000";
const RUN_SECONDS = Number(__ENV.LOAD_SECONDS || 120);
// Both runs talk to the same model. The gateway tries the model we name first.
const PROVIDER = "groq";
const PROVIDER_MODEL = "openai/gpt-oss-20b";
const OUR_MODEL = "groq/gpt-oss-20b"; // its name in common/models.toml
const STREAMS = 50;
const ANSWER = { tokens: 200, seconds: 2 };
const TARGET_MS = 50;

const scenario = (name, startTime) => ({
  executor: "constant-vus",
  exec: name,
  vus: STREAMS,
  duration: `${RUN_SECONDS}s`,
  startTime,
  gracefulStop: "10s", // let the last answers finish
});

export const options = {
  scenarios: {
    direct: scenario("direct", "0s"),
    gateway: scenario("gateway", `${RUN_SECONDS + 10}s`),
  },
  thresholds: { errors: ["count==0"] }, // k6 then exits with an error code
  summaryTrendStats: ["count", "p(50)", "p(95)", "p(99)"],
};

const times = {
  direct: { first: new Trend("direct_first"), total: new Trend("direct_total") },
  gateway: { first: new Trend("gateway_first"), total: new Trend("gateway_total") },
};
const errors = new Counter("errors");

const JSON_BODY = { "Content-Type": "application/json" };

// Runs once, before the streams. The key it returns is handed to every stream.
export function setup() {
  http.put(`${MOCK}/_mock/${PROVIDER}`, JSON.stringify(ANSWER), { headers: JSON_BODY });

  // A team whose limits this test cannot reach.
  const limits = JSON.stringify({ rpm: 100000, budget_inr: 100000 });
  const team = http.post(`${GATEWAY}/api/eval/team`, limits, { headers: JSON_BODY });
  if (team.status !== 200) {
    throw new Error(`/api/eval/team answered ${team.status}. Is TOMATO_EVAL_HOOKS=1? ${team.body}`);
  }
  return team.json("api_key");
}

export function direct() {
  measure("direct", `${MOCK}/${PROVIDER}/v1/chat/completions`, "mock", PROVIDER_MODEL);
}

export function gateway(key) {
  measure("gateway", `${GATEWAY}/v1/chat/completions`, key, OUR_MODEL);
}

function measure(run, url, key, model) {
  // Spread the starts over one answer. Otherwise all 50 would ask in the same instant, every time.
  const warmUp = exec.vu.iterationInScenario === 0;
  if (warmUp) sleep(Math.random() * ANSWER.seconds);

  const result = stream(url, key, model);
  if (result.problem) {
    errors.add(1);
    console.error(`${run}: ${result.problem}`);
    sleep(1); // do not hammer a server that refuses
    return;
  }
  if (warmUp) return; // opening the first connections is slow, and happens once after a restart
  times[run].first.add(result.first);
  times[run].total.add(result.total);
}

// Ask one question and time the answer in milliseconds, from sending it to the first piece of text
// and to the end.
function stream(url, key, model) {
  const params = {
    method: "POST",
    headers: { ...JSON_BODY, Authorization: `Bearer ${key}` },
    body: JSON.stringify({
      model,
      stream: true,
      max_tokens: ANSWER.tokens,
      messages: [{ role: "user", content: question() }],
    }),
    timeout: "30s",
  };
  let first = 0;
  let finished = false;
  let failure = "";
  const start = Date.now();
  const response = sse.open(url, params, (client) => {
    client.on("event", ({ data }) => {
      if (data === "[DONE]") finished = true;
      else if (!first && data && JSON.parse(data).choices?.[0]?.delta?.content) first = Date.now();
    });
    client.on("error", (error) => {
      failure = failure || String(error.error ? error.error() : error);
    });
  });
  const total = Date.now() - start;

  let problem = "";
  if (response.status !== 200) problem = `status ${response.status} ${response.error} ${failure}`;
  else if (!first || !finished) problem = `the stream broke off: ${failure}`;
  // A cached answer costs no provider time and would make the gateway look fast.
  else if (response.headers["X-Tomato-Cache"] === "hit") problem = "answered from the cache";
  return { problem, first: first - start, total };
}

// Ten random words, so that no two questions are equal or even similar and no cache can help.
// No digits: the gateway could take them for a phone number.
const WORDS = (
  "anchor bakery candle desert engine feather glacier harbour island jungle kettle ladder magnet " +
  "needle orchard pepper quarry ribbon saddle temple umbrella valley window yogurt zebra bridge " +
  "copper dragon elbow forest garlic hammer insect jacket kitten lemon mirror nectar oyster piano"
).split(" ");

function question() {
  return Array.from({ length: 10 }, () => WORDS[Math.floor(Math.random() * WORDS.length)]).join(" ");
}

// Replaces k6's own summary with a table that can be pasted into the README.
export function handleSummary({ metrics }) {
  if (!metrics.direct_first?.values.count || !metrics.gateway_first?.values.count) {
    return { stdout: "\nNO RESULT: one of the two runs has no good answer. The errors above say why.\n" };
  }
  const at = (name, point) => metrics[name].values[point];
  const row = (label, value) =>
    `| ${label} | ${["p(50)", "p(95)", "p(99)"].map((p) => Math.round(value(p))).join(" | ")} |`;
  const added = (part) => (p) => at(`gateway_${part}`, p) - at(`direct_${part}`, p);
  const worst = Math.max(added("first")("p(95)"), added("total")("p(95)"));
  const failed = metrics.errors?.values.count ?? 0;

  return {
    stdout: `
${STREAMS} parallel streams for ${RUN_SECONDS} s, first without and then with the gateway

| Milliseconds | p50 | p95 | p99 |
| --- | ---: | ---: | ---: |
${row("First token, provider alone", (p) => at("direct_first", p))}
${row("First token, through the gateway", (p) => at("gateway_first", p))}
${row("**First token, added**", added("first"))}
${row("Whole answer, provider alone", (p) => at("direct_total", p))}
${row("Whole answer, through the gateway", (p) => at("gateway_total", p))}
${row("**Whole answer, added**", added("total"))}

Answers timed: ${at("direct_first", "count")} alone, ${at("gateway_first", "count")} through the gateway
Errors: ${failed}
Added at p95: ${Math.round(worst)} ms, target under ${TARGET_MS} ms: ${
      failed === 0 && worst < TARGET_MS ? "MET" : "NOT MET"
    }
`,
  };
}
