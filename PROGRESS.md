# Progress

A box is ticked only after its tests were seen to pass. The deadline is Saturday 26 Dec 2026.

## Foundations

- [x] Repo skeleton, dependencies, env template
- [x] Shared contracts in `common/`, with unit tests
- [x] Database schema and migration runner, tested on a real Postgres
- [x] Every service healthy under `docker compose up`
- [x] Commit hooks and CI: ruff, pytest, gitleaks

## Tue 22 Dec: gateway that works live

- [ ] Public repo, CI, Compose, Caddy and the server; a hello-world deployed
- [x] Provider probe: stream usage, tool-call format and ids, limits; models picked
- [ ] Teams, keys and models seeded with INR prices
- [x] Chat completions plain, streamed and with tools; gateway tool-call ids; headers held until the first chunk; `/v1/models`
- [x] `/api/eval/team` and `/api/eval/providers` behind the env flag
- [ ] OpenAI SDK tests through the public URL
- [x] Gateway overhead measured at 50 streams: 30 ms added at p95 on the development PC (16 ms in a second run)
- [ ] The same measurement on the live server

## Wed 23 Dec: routing, resilience, limits

- [x] Overhead fix: not needed on the development PC. Decide again after the measurement on the server
- [ ] Three policies; `auto` and unknown models routed by policy
- [ ] Third and fourth provider
- [ ] Retries, backoff, per-model timeouts, fallback before the first byte, attempt cap
- [ ] Global and team breakers with a half-open probe; lenient chaos header
- [ ] Per-key rpm, ₹ and token budgets with reservation, OpenAI-style 429s
- [ ] Fault tests: 429, 500, timeout, slow stream, parallel requests on a tiny budget

## Thu 24 Dec: guardrails and traces

- [ ] Redaction, streaming-safe restore, redacted logs
- [ ] Blocked topics, calibrated; JSON-schema output with one repair
- [ ] Trace queue, Redis Stream, worker, traces table
- [ ] Dashboard: p50, p95, error rate, spend by team, breakers, provider quota left

## Fri 25 Dec: cache, registry, evals

- [ ] Exact-match cache, then semantic cache
- [ ] Cache threshold calibrated on 30 paraphrase and 30 near-miss pairs
- [ ] Prompt versions, labels and promotion without a deploy
- [ ] Eval runner, 20-case refund dataset, 2 x 2 report

## Sat 26 Dec: agent, MCP, submit

- [ ] Refund agent, orders database, tools, chat page, session traces
- [ ] MCP server live (moved ahead of the admin pages)
- [ ] Admin pages for teams, keys, budgets and policies
- [ ] Load test at 50 streams; numbers and architecture in the README
- [ ] Full chaos and hook run against the live URL
- [ ] Submitted

## Sun 27 Dec: buffer

- [ ] Fix what the live run found
- [ ] Shadow traffic, Hindi PII, A/B routing, as time allows
- [ ] Rehearse the walkthrough

## Carry-over: found early, to be handled later

- [ ] Cache: one embedding takes 18 ms on one core of the development PC, and the server will be slower. Give the lookup a time limit and count a slow one as a miss, or it breaks the 50 ms overhead target (R26)
- [x] Gemini adapter: a live test that the placeholder signature is accepted, for a tool call Groq started (R10)
- [ ] Gemini adapter: the live test for two calls at once. Google answered 503 three times in a row, so it has no result yet
- [ ] Router: on 22 Dec `gemini-3.1-flash-lite` failed or took more than 12 s in 5 of 10 tries, `gemini-3.5-flash-lite` in none, although two took more than 10 s. So prefer the second, retry once on a 503, and do not give up the last candidate after 10 s when nobody else is left (R2)
- [x] Hook: check `budget_inr` and `rpm` before inserting. Negative values, and ₹100,000,000 or more, are refused by the database with an ugly error
- [ ] JSON output: models sometimes wrap the JSON in a code block although told not to (6 of 20 with GLM). Remove it before validating, or the repair call is wasted
- [ ] Trace worker: call `ensure_trace_partitions(7)` every day, or traces stop being stored a week after the last restart
- [ ] Trace worker: drop partitions older than 35 days
- [ ] Trace worker: one bad row must not fail its whole batch
- [ ] Router: count requests per model and minute or day in Redis, keep half of each day in reserve, and try one model per provider first (R1, R2). The order is in `CONTRACTS.md`
- [x] Cloudflare Workers AI: probe it as soon as there is a key, then add its model to the catalog (R2)
- [ ] From 26 Dec to 11 Jan nothing but the server uses the Groq and Gemini keys, and the uptime check calls `/healthz`, never a model (R1)
- [ ] Pages: round `cache_threshold`, which reads back as 0.949999988

## Risks

Closed means a test or a measurement shows it, not that code exists.

- [ ] R1 Free provider quota runs out
- [ ] R2 Chaos leaves only one provider
- [ ] R3 Breaker never opens under chaos
- [ ] R4 Cache never hits
- [ ] R5 Cache serves another customer's answer
- [ ] R6 Blocked topics stop harmless requests
- [ ] R7 Parallel requests slip past a budget
- [x] R8 Token counts differ from the provider's
- [x] R9 OpenAI compatibility gaps
- [x] R10 Fallback breaks tool conversations
- [x] R11 Streams arrive all at once
- [x] R12 Wrong status when everything fails
- [x] R13 The hook rejects an unusual body
- [ ] R14 The open hook spends our quota
- [ ] R15 Provider keys leak
- [ ] R16 Admin or MCP open to strangers
- [ ] R17 Prompt template injection
- [ ] R18 The server runs out of memory
- [ ] R19 Budgets reset on restart
- [ ] R20 The disk fills up
- [ ] R21 Trace events get stuck
- [ ] R22 The host disappears before results
- [ ] R23 A placeholder is split across chunks
- [ ] R24 Order ids are read as phone numbers
- [ ] R25 The model rewrites a placeholder
- [ ] R26 Gateway overhead above 50 ms (met on the development PC, still to be measured on the server)
- [ ] R27 Slow models open the breaker by mistake
- [ ] R28 Evals distort the numbers
- [ ] R29 Day boundaries disagree
- [ ] R30 Scope slips
- [ ] R31 Code that cannot be explained
