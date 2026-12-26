# Tomato AI platform

One OpenAI-compatible gateway between Tomato's 40 product teams and their LLM providers, with
routing and fallback, budgets, guardrails, a semantic cache, a prompt registry, evals and traces.
A refund agent runs on it as proof.

**Live:** <https://tomato-ai-platform.centralindia.cloudapp.azure.com>

| Look at | Where | Login |
| --- | --- | --- |
| Dashboard: latency, error rate, spend by team | [/dashboard](https://tomato-ai-platform.centralindia.cloudapp.azure.com/dashboard) | none, it shows totals only |
| Refund agent: chat, and what happened behind it | [/agent/](https://tomato-ai-platform.centralindia.cloudapp.azure.com/agent/) | none |
| Traces, prompts, evals, teams and keys | `/traces`, `/prompts`, `/evals`, `/teams` | `viewer` |
| A/B tests and shadow traffic: is another model better? | `/experiments` | `viewer` |
| MCP server | `/mcp` | token `tomato-viewer` |

**Test logins:** user `viewer`, password `tomato-viewer`. It sees every page and changes nothing, so it is public on
purpose. A team with a key of its own comes from `POST /api/eval/team`, without a login.

## Try it in a minute

```sh
SITE=https://tomato-ai-platform.centralindia.cloudapp.azure.com
KEY=$(curl -s -X POST $SITE/api/eval/team | sed 's/.*"api_key":"\([^"]*\)".*/\1/')

# Any OpenAI client works. "auto" routes by the team's policy.
curl -N $SITE/v1/chat/completions -H "Authorization: Bearer $KEY" \
  -d '{"model": "auto", "stream": true, "messages": [{"role": "user", "content": "Hello!"}]}'

# The same with a broken provider: another one answers.
curl -i $SITE/v1/chat/completions -H "Authorization: Bearer $KEY" \
  -H "X-Tomato-Chaos: fail-provider=groq" \
  -d '{"model": "best", "messages": [{"role": "user", "content": "Hello!"}]}'
```

```python
from openai import OpenAI

client = OpenAI(base_url=f"{SITE}/v1", api_key=KEY)
client.chat.completions.create(
    model="auto",  # or "cheapest", "fastest", "best", a route of the team, or a model
    messages=[],
    extra_body={
        "prompt": {"id": "refund-agent", "variables": {"complaint": "...", "order": "..."}}
    },
)
```

An assistant can ask about the platform, for example "which team spent the most yesterday?":

```sh
claude mcp add --transport http tomato $SITE/mcp --header "Authorization: Bearer tomato-viewer"
```

## Architecture

Six services behind Caddy, with Postgres and Redis. The gateway is the only one on the path of a request, and the only
one with provider keys. **[ARCHITECTURE.md](ARCHITECTURE.md)** has the diagram, the way of one request, the data model
and the trade-offs.

## Feature status

| | Feature | Status | Where to see it |
| --- | --- | --- | --- |
| M1 | Gateway with streaming and tool calls, keys per team | works | `POST /v1/chat/completions`, three providers live |
| M2 | Policies, retries, fallback, circuit breaker | works | `X-Tomato-Chaos`, `/teams` for the policies |
| M3 | ₹ and token budgets, requests per minute | works | `/teams`, 429s with `rate_limit_exceeded` or `budget_exceeded` |
| M4 | Semantic cache, apart for each team | works, careful on purpose | Header `X-Tomato-Cache`, hit rate on `/dashboard` |
| M5 | Personal data, blocked topics, JSON repair | works | `/traces` shows the hidden text |
| M6 | Prompt registry and evals | works | `/prompts`, `/evals` |
| M7 | Traces and dashboard | works | `/traces`, `/dashboard` |
| M8 | Refund agent | works | `/agent/`, its steps in `/traces` |
| G1 | Admin pages | works | `/teams` |
| G2 | Load test | works, 20 ms at p95 | [loadtest/](loadtest/README.md) |
| G3 | Shadow traffic | works, off by default | `/experiments` |
| Bonus | MCP server, A/B tests, personal data in Hindi | works | `/mcp`, `/experiments`, any chat request |

**Known limits:** names and street addresses are not hidden. Blocked topics are found by meaning in English only, and by
their words in other languages. The free provider quotas can run out on a busy day; the answer is then a clear 429.

## Four questions

**Where does the hot path end?** With the last byte to the caller. The final charge and the trace come
after it. A trace goes into a queue in memory, from there into a Redis Stream, and a worker stores it.
If any of that is slow or gone, traces are counted as lost and no request waits.

**How does the circuit breaker open and close?** It opens after 5 failures in a row, or when half of at
least 5 calls in 30 s failed (429, 5xx, timeout). For 30 s the provider goes to the back of the line.
Then exactly one request tests it: success closes the breaker, failure doubles the pause, up to 5
minutes. Failures from the chaos header count only for the team that sent it, so a test never takes a
provider away from the others.

**What stops the cache from serving a wrong answer?** The team, model, system prompt, earlier turns and
tools must be identical. So must every word of the question, except "the", "please" and a few set
phrases, so order 1234 never gets the answer for order 1243. Then the meaning has to be close enough.
Requests with personal data are never stored, and neither are cut or filtered answers. Promoting a prompt
deletes its entries.

**What breaks first at 10 times the traffic?** The free provider quotas, then writing traces to
Postgres, then the single Redis. The gateway itself keeps nothing between requests, so more copies
can run side by side.

**Trying another model.** An A/B test gives it a share of a route's real requests, and the same person always
gets the same model. Shadow traffic sends it copies after the customer has the answer. The page compares errors,
votes (`POST /v1/feedback`), time and price, and gives no verdict before the planned number of requests is reached.

## Measured

**Speed.** With 50 streams at once for 2 minutes, the gateway adds **20 ms at p95** (target: under 50) and
11 ms at p50, without one error in 2,935 answers. Every question was new, so the cache could not help. This was
on a development PC with invented providers.

**On the live server, with real models:** 50 customers on another computer asked three questions each over the internet.
The gateway added **27 ms at p95** and 6 ms at p50, and 35 ms at p95 in the five seconds when all of them began; 22, 5 and
35 ms in a second run. They saw the first words after 0.5 s (p50). Free quotas ran out on the way: 6 of 150 requests
failed in the first run and 3 in the second, seven of them because our router gave up too early. That is fixed since.

The same small server is too slow for 50 streams that never pause: 361 ms, with the load generator and the invented
provider on the same two processor threads. [loadtest/](loadtest/README.md) has the methods and all numbers.

**Cache.** In 225 pairs of questions that look alike but need different answers, **none got a wrong one**.
Similarity alone would have been wrong 128 times. The price is that only 25 of 70 rephrased questions are
found. Identical ones always are. Most pairs helped to choose the rules, but 40 were written afterwards: 0 of 25
wrong, 9 of 15 found. `scripts/calibrate_cache.py` repeats the measurement.

**Prompts and models.** The first evaluation on the live server, 23 December 2026: 20 refund cases for two versions of
the prompt and two models, 80 answers, no errors.

| Prompt | Model | Right | p50 | ₹ for 100 answers |
| --- | --- | ---: | ---: | ---: |
| Version 1 (live) | `gemini/gemini-3.5-flash-lite` | 17 of 20 | 1.7 s | 3.50 |
| Version 2 | `gemini/gemini-3.5-flash-lite` | 17 of 20 | 1.4 s | 4.33 |
| Version 1 (live) | `cloudflare/glm-4.7-flash` | 10 of 20 | 1.5 s | 0.56 |
| Version 2 | `cloudflare/glm-4.7-flash` | 8 of 20 | 1.7 s | 0.73 |

The model matters: 34 of 40 against 18 of 40. Version 2 costs more and is not better, so version 1 stays. Twenty cases are
too few to tell 10 from 8. The refund agent is safer than these numbers: there the model only has to understand the
complaint, and plain code (`refund_agent/policy.py`) decides. All 8 of its example cases came out right with GLM.

## Run it locally

```sh
cp .env.example .env          # fill in the keys of at least two providers
docker compose up --build     # http://localhost
```

Without any key or internet, with invented providers, and admin login `admin` / `mock`:

```sh
docker compose -f docker-compose.yml -f docker-compose.mock.yml up --build
```

Three example teams with a few real questions each, for a new site whose pages are still empty:

```sh
docker compose exec control .venv/bin/python -m scripts.demo_teams
```

`TOMATO_EVAL_HOOKS=1` switches the test hooks on, `POST /api/eval/team` and `GET /api/eval/providers`.
All other settings are explained in [.env.example](.env.example), and
[deploy/AZURE.md](deploy/AZURE.md) sets up a server.

## Tests

```sh
uv sync --all-groups
uv run pytest tests/unit                       # needs nothing running
uv run pytest -m "not live and not stack"      # needs Postgres and Redis
export ADMIN_USER=admin ADMIN_PASSWORD=mock MCP_TOKEN=mock VIEWER_PASSWORD=look
uv run pytest tests/grader                     # like the assignment's tests, on the mock stack
scripts/smoke.sh http://localhost              # eleven quick checks of any deployment
```

No test calls a real provider, except the few marked `live`, which only run when asked for.

## AI usage log

I directed this project and built it with **Claude Code** (Anthropic). I gave the direction: the goals, the rules it had to
follow, the order of the work and the main decisions. I approved every update of the live site. Claude Code wrote nearly
all of the code, the tests and the documents under that direction.

| When | What the AI did | What I did |
| --- | --- | --- |
| 21 and 22 Dec | Turned the brief into a plan with a list of risks. Wrote the shared code, the gateway, routing, budgets, guardrails, traces and the dashboard | Chose the providers, the server and its cost limit, strict budgets, hiding by pattern, and what is public. Made the accounts, keys and the server |
| 23 Dec | Wrote the cache, prompt registry, evals, refund agent, admin pages, MCP server, A/B tests and shadow traffic. Reviewed the code for security and speed | Repaired a wrong key on the server, asked for a load test from my own PC as real customers would use it, approved every update of the live site |
| 24 Dec | Tested the live site with all chaos and limit tests, and corrected documents | Set up the outside uptime check, practised explaining the code |
| 26 Dec | Wrote ARCHITECTURE.md, this log and the look-only login | Decided to publish the look-only login |

- **How it worked:** several Claude sessions, each on its own branch and files. One main session reviewed and merged them.
- **What kept it honest:** automatic tests against fake providers, a copy of the graders' tests, a secret scan on every commit,
  and measurements instead of guesses. [DECISIONS.md](DECISIONS.md) has each decision with what was rejected.
- **AI inside the product:** Groq, Gemini and Cloudflare models answer the requests. `bge-small` runs in the gateway, for
  the cache and the blocked topics. In the refund agent a model only understands the complaint; plain code decides.

## Good to know

- Days and months are Indian ones (IST), and money is in rupees at list price, also on free tiers.
- Prices and limits of the models are in [common/models.toml](common/models.toml).
- Blocked topics are found by their words in any language, and by their meaning in English only.
- An answer from the cache costs nothing, so repeating one question never uses up a budget.
- With `response_format`, a stream arrives in one piece, after the JSON was checked.

More: [CONTRACTS.md](CONTRACTS.md) has the interfaces, [DECISIONS.md](DECISIONS.md) every decision with
its reason and what was rejected, and [PROGRESS.md](PROGRESS.md) the state of the work.
