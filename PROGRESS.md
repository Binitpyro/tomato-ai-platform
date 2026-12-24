# Progress

A box is ticked only after its tests were seen to pass. The deadline is Saturday 26 Dec 2026.

## Foundations

- [x] Repo skeleton, dependencies, env template
- [x] Shared contracts in `common/`, with unit tests
- [x] Database schema and migration runner, tested on a real Postgres
- [x] Every service healthy under `docker compose up`
- [x] Commit hooks and CI: ruff, pytest, gitleaks

## Tue 22 Dec: gateway that works live

- [x] Public repo, CI, Compose, Caddy and the server; a hello-world deployed
- [x] Provider probe: stream usage, tool-call format and ids, limits; models picked
- [x] Models with INR prices from `models.toml` at every start; three example teams with `scripts/demo_teams.py`
- [x] Chat completions plain, streamed and with tools; gateway tool-call ids; headers held until the first chunk; `/v1/models`
- [x] `/api/eval/team` and `/api/eval/providers` behind the env flag
- [x] OpenAI SDK tests through the public URL: 66 checks passed on 23 Dec, with Groq and Gemini, the chaos header and the test hooks
- [x] Gateway overhead measured at 50 streams: 30 ms added at p95 on the development PC (16 ms in a second run)
- [x] Under 50 ms on the live server with 50 real customers: 27 ms at p95 on 23 Dec. 50 streams without any pause are too many for its size: 361 ms, 1,055 ms before streaming got cheaper

## Wed 23 Dec: routing, resilience, limits

- [x] Overhead fix after the server missed the target: aiohttp below httpx, and pieces that arrive together leave together
- [x] Three policies; `auto` and unknown models routed by policy
- [x] Third and fourth provider
- [x] Retries, backoff, per-model timeouts, fallback before the first byte, attempt cap
- [x] Global and team breakers with a half-open probe; lenient chaos header
- [x] Per-key rpm, ₹ and token budgets with reservation, OpenAI-style 429s
- [x] Fault tests: 429, 500, timeout, slow stream, parallel requests on a tiny budget

## Thu 24 Dec: guardrails and traces

- [x] Redaction, streaming-safe restore, redacted logs
- [x] Blocked topics, calibrated; JSON-schema output with one repair
- [x] Trace queue, Redis Stream, worker, traces table
- [x] Dashboard: p50, p95, error rate, spend by team, breakers, provider quota left

## Fri 25 Dec: cache, registry, evals

- [x] Routes: a policy and a list of models per route (`routes` table, `X-Tomato-Route`). The brief asks for it, and no wave had it
- [x] Exact-match cache, then semantic cache
- [x] Cache threshold calibrated on 30 paraphrase and 30 near-miss pairs
- [x] Prompt versions, labels and promotion without a deploy
- [x] Eval runner, 20-case refund dataset, 2 x 2 report; first real run on the live server on 23 Dec, 80 answers

## Sat 26 Dec: agent, MCP, submit

- [x] Refund agent, orders database, tools, chat page, session traces
- [x] MCP server live (moved ahead of the admin pages): on the server since 23 Dec, it asks for its token
- [x] Admin pages for teams, keys, budgets and policies
- [x] Load test at 50 streams; numbers and architecture in the README
- [x] Full chaos and hook run against the live URL: on 24 Dec 66 of 67 checks passed. The other one asked for a tool and forbade it at once, only of Gemini; with its question corrected it passes
- [ ] Submitted

## Sun 27 Dec: buffer

- [x] Fix what the live runs found: the Groq key on the server lacked its first four letters, and Cloudflare's model sometimes hangs, so it now gets 4 s
- [x] Personal data in Hindi, in both scripts and said aloud
- [x] Shadow traffic and A/B routing
- [ ] Rehearse the walkthrough

## Carry-over: found early, to be handled later

- [x] Cache: one embedding takes 18 ms on one core of the development PC, and the server will be slower. Give the lookup a time limit and count a slow one as a miss, or it breaks the 50 ms overhead target (R26)
- [x] Gemini adapter: a live test that the placeholder signature is accepted, for a tool call Groq started (R10)
- [x] Gemini adapter: the live test for two calls at once (R10)
- [x] Router: retry once on a 503, more time for the last candidate, and only 5 s for `gemini-3.1-flash-lite`, which hung in 7 of 65 calls. The other Gemini model fails as often, but at once (R2)
- [x] Hook: check `budget_inr` and `rpm` before inserting. Negative values, and ₹100,000,000 or more, are refused by the database with an ugly error
- [x] JSON output: models sometimes wrap the JSON in a code block although told not to (6 of 20 with GLM). Remove it before validating, or the repair call is wasted
- [x] Trace worker: call `ensure_trace_partitions(7)` every day, or traces stop being stored a week after the last restart
- [x] Trace worker: drop partitions older than 35 days
- [x] Trace worker: one bad row must not fail its whole batch
- [x] Router: count requests per model and minute or day in Redis, keep half of each day in reserve, and try one model per provider first (R1, R2). The order is in `CONTRACTS.md`
- [x] Cloudflare Workers AI: probe it as soon as there is a key, then add its model to the catalog (R2)
- [ ] From 26 Dec to 11 Jan nothing but the server uses the Groq and Gemini keys, and the uptime check calls `/healthz`, never a model (R1)
- [x] Pages: round `cache_threshold`, which reads back as 0.949999988

## Risks

Closed means a test or a measurement shows it, not that code exists.

- [x] R1 Free provider quota runs out
- [x] R2 Chaos leaves only one provider
- [x] R3 Breaker never opens under chaos
- [x] R4 Cache never hits
- [x] R5 Cache serves another customer's answer
- [x] R6 Blocked topics stop harmless requests
- [x] R7 Parallel requests slip past a budget
- [x] R8 Token counts differ from the provider's
- [x] R9 OpenAI compatibility gaps
- [x] R10 Fallback breaks tool conversations
- [x] R11 Streams arrive all at once
- [x] R12 Wrong status when everything fails
- [x] R13 The hook rejects an unusual body
- [x] R14 The open hook spends our quota
- [ ] R15 Provider keys leak
- [x] R16 Admin or MCP open to strangers
- [x] R17 Prompt template injection
- [x] R18 The server runs out of memory: all limits together are 3.5 of its 3.8 GB, and with 50 streams for 4 minutes the
  gateway stayed at 575 MB of its 1 GB (development PC, 24 Dec)
- [x] R19 Budgets reset on restart
- [x] R20 The disk fills up
- [x] R21 Trace events get stuck
- [ ] R22 The host disappears before results
- [x] R23 A placeholder is split across chunks
- [x] R24 Order ids are read as phone numbers
- [x] R25 The model rewrites a placeholder
- [x] R26 Gateway overhead above 50 ms (20 ms on the development PC, 27 ms on the server with 50 real customers)
- [x] R27 Slow models open the breaker by mistake
- [x] R28 Evals distort the numbers
- [x] R29 Day boundaries disagree
- [ ] R30 Scope slips
- [ ] R31 Code that cannot be explained
