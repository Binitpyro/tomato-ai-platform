# Contracts

The interfaces every service relies on. The code is the exact version; this page says what it means.
A change here goes through `main` first, on its own, before anyone builds on it.

## Public API (fixed)

| What | Contract |
| --- | --- |
| `POST /v1/chat/completions` | OpenAI-compatible, with `stream: true` and `tools`. Key in `Authorization: Bearer`. |
| `X-Tomato-Chaos: fail-provider=<name>` | That provider counts as failing for this request, and the request must still succeed. Case and spaces do not matter, several names are separated by commas, and unknown names are ignored. |
| `POST /api/eval/team` | Optional `{"rpm", "budget_inr", "blocked_topics"}`. Creates a team with one key and returns `{"api_key"}`. |
| `GET /api/eval/providers` | `{"providers": ["<name>", ...]}`: exactly the names the chaos header accepts. |
| Unknown model names, such as `auto` | Routed by the team's policy. |

With `response_format`, a stream arrives in one piece after the JSON was checked. A schema with `patternProperties`,
or with a `$ref` to another document, is a 400.

The two `/api/eval/*` hooks exist only when `TOMATO_EVAL_HOOKS=1`.

Our own additions, all optional:

| What | Meaning |
| --- | --- |
| `prompt` in the body: `{"id", "variables", "version"?, "label"?}` | Use a prompt from the registry (`extra_body` in the OpenAI SDK). Header form: `X-Tomato-Prompt: <id>`. The id is the prompt's name within the team; only teams of kind `eval` may name another team's prompt, as `<team>/<prompt>`. Missing, unknown or wrong variables are a 400, an unknown prompt, version or label is a 404. |
| `model` set to a route name, or `X-Tomato-Route: <name>` | Use that route's policy and models instead of the team default. Every team has the routes `cheapest`, `fastest` and `best`, and more from the table `routes`, where an empty list of models means all. A route never leaves its list, so give it models of at least two providers: with one, nobody can take over when that provider fails, or when the chaos header names it. The header wins, and an unknown name in it is a 400. |
| `X-Tomato-Session: <id>` | Groups the steps of one agent run in the traces. |
| `POST /agent/api/chat {"message", "session"?, "stream"?}` | One message to the refund agent. The answer is described in `refund_agent/main.py`. |
| `/mcp` with `Authorization: Bearer <MCP_TOKEN>` | MCP server (streamable HTTP) with the read-only tools `spend_by_team`, `health`, `live_prompt` and `eval_summary`. |
| `Cache-Control: no-cache` | Skip the cache, both reading and writing. |
| `X-Tomato-Cache: hit` in the response | The answer came from the cache. |
| `POST /v1/feedback {"trace_id", "score"}` | A vote on an answer: `trace_id` is its `X-Request-Id`, `score` is 1 or -1. The last vote counts. Only for requests of the same team, all others are a 404. Counts for the requests per minute. |

## Order of a request

1. Key lookup
2. Requests per minute
3. Fill in the registry prompt
4. Redact personal data, pick the arm of an A/B test, then check blocked topics
5. Reserve the worst-case cost against the budget
6. Cache: exact match, then similar meaning
7. Pick candidate models
8. Call, retry, fall back
9. Relay the stream
10. Validate JSON output, restore personal data for the caller only, and write the cache just before the last event
11. After the last byte: settle the budget, emit the trace, then perhaps send a copy to a shadow candidate

The hot path ends when step 10 sends its last byte. Step 3 comes before step 4 because prompt
variables can hold personal data.

## Shared code (`common/`)

| File | Gives you |
| --- | --- |
| `config.py` | `get_settings()`. Each field is the environment variable of the same name. Secrets are `SecretStr`, so printing settings is safe. `IST` is the timezone for every date boundary. |
| `service.py` | `create_app(name, lifespan)`: migrations, `app.state.settings`, `app.state.db`, `app.state.redis`, error handlers and `/healthz`. Background tasks go in `lifespan`. |
| `db.py` | `create_pool()` (jsonb becomes Python objects), `give_up_after(seconds, query)` for queries on the hot path, `redis_or_none(call)` for Redis on the hot path, and the migration runner. |
| `schemas.py` | `ChatRequest`, `ChatResponse`, `ChatChunk`. Unknown fields are dropped and null means "not sent". `chunk.sse()` and `SSE_DONE` write the stream. |
| `errors.py` | `raise GatewayError(code, message, headers)`. The codes are the keys of `CODES`. `.sse()` sends the same error inside a stream. |
| `providers/base.py` | `ProviderAdapter`, `ProviderError`, `FailureKind`, `classify_status()`, `new_tool_call_id()`. |
| `trace.py` | `new_trace()`, `emit(event)`, `trace_queue.next_batch()`, and `to_json()` / `from_json()` for the Redis Stream. |
| `pii.py` | `PrivateData()` for one request: `hide()`, `hide_json()` for tool arguments, `restore()`. `StreamRestorer` for text in pieces. `redact(text)` for logs. Never store or log a `PrivateData`. |
| `pricing.py` | `ModelInfo`, `cost_inr()`, `load_catalog()`. Prices and free-tier limits live in `models.toml`. |

### Provider adapters

`name`, `models`, `async complete(req) -> ChatResponse`, `stream(req) -> AsyncIterator[ChatChunk]`.
The router sets `req.model` to the provider's own model name and enforces the time limits. The seven
rules an adapter must follow are in the `ProviderAdapter` docstring.

### Order of candidates

1. The models of the route. The one the caller named, if it is among them, keeps first place in the steps below. Then the others, sorted by the policy of the route.
2. Remove what cannot serve the request: no tools, no JSON, no pictures, context too small, provider named in the chaos header.
3. Remove models that have used up `rpm_limit` or `rpd_limit`, unless `FREE_TIER_LIMITS=0`. If that leaves nothing, answer 429 with `Retry-After`.
4. Each provider's first model before anyone's second.
5. To the back, in this order: models past half of `rpd_limit` (most requests left first), models of a provider with an open breaker and paused models, `last_resort` models. A model the caller named goes there only when it is paused or its provider has an open breaker because of real failures. The team's own chaos tests do not move it.

At most five attempts. A `last_resort` model always gets the last one. A model that was too slow is asked once more, without its own time limit, when the free quota of all others turns out to be used up.

A 429 from a provider pauses that model only, because their limits are per model. A timeout, or a 5xx twice in a row, pauses it for 30 s.

What each provider really sends, measured on 22 Dec 2026 with `scripts/probe_providers.py`:

| Provider | Measured | So the adapter must |
| --- | --- | --- |
| Groq | Usage comes twice: inside `x_groq`, then in a last chunk with empty `choices`. The gpt-oss models add `reasoning` and `channel` to the delta | Read only the top-level `usage`, and drop both fields |
| Gemini | Usage is repeated in every chunk, next to the content. `finish_reason` is `stop` even when it calls a tool. Tool-call deltas have no `index` | Keep the last usage, send `tool_calls` as the finish reason, and number the calls |
| Gemini | Answers 400 when an earlier tool call in the conversation has no `extra_content.google.thought_signature`, which is every call another provider made | Pass a real signature through unchanged, and add Google's documented placeholder `skip_thought_signature_validator` when it is missing |
| NVIDIA | Usage is in the last chunk, which for qwen4 also holds content. qwen4 splits tool arguments over several deltas | Not expect empty `choices` next to usage, and pass split arguments on as they come |
| Groq gpt-oss | They always reason, and that counts towards `max_tokens`. With 10 tokens the text is empty, `finish_reason` is `length` and the status is 200 | Treat an answer with no text and no tool call as a failed attempt |
| Groq, Cloudflare | Groq refuses tools together with a JSON schema, and Cloudflare's GLM then calls the tool for ever | Ask for the schema in a system message instead |
| Gemini | Does not know `parallel_tool_calls` | Drop every call after the first when the caller sent `false` |
| Cloudflare | Answers 400 to some requests that all others accept, and has no `/models` | Let the next provider try after a 400 |
| OpenRouter | The last chunk has usage and a non-empty `choices`. Busy free models answer 429 without `Retry-After` | Use a default cooldown when no wait is given |

All of them end with `data: [DONE]`, report total = prompt + completion tokens, accept a tool-call id they
did not create, and (except Gemini, as above) accept a conversation with Gemini's extra field in it.

| Failure | Examples | Retry the same provider | Try the next one | Counts for the breaker |
| --- | --- | --- | --- | --- |
| `rate_limited` | 429 | no | yes | yes |
| `retryable` | 5xx, dropped connection | once | yes | yes |
| `timeout` | 408, too slow | no | yes | yes |
| `unavailable` | 401, 402, 403, 404, 413 | no | yes | no |
| `client_error` | other 4xx | no | no | no |

### Limits and budgets

- `rpm` counts accepted requests in the last 60 seconds. A refused request does not count. 0 refuses everything.
- Before the call, the budget holds back the price of the longest answer the caller allows (`Call.worst_cost_inr`)
  for the dearest model that can serve the request (`Router.able`) and that still fits. Our own estimate of the
  prompt is too low for digits and tools, so it counts 2.5 times, plus 250 tokens. Dearer models may then not
  answer: `Call.max_cost_inr`. If not even the cheapest fits, the answer is a 429 `budget_exceeded`.
- After the last byte the real cost replaces what was held. The team pays for the answer it got, not for failed
  attempts, and nothing when no answer began.
- What is held expires by itself, so a gateway that dies in the middle gives it back.
- Money in Redis is a whole number of millionths of a rupee, the same six places as in Postgres.
- `DAILY_SPEND_CAP_INR` is for all teams together. At the cap, teams of kind `normal` and `eval` are refused, and at
  twice the cap also those of kind `hook`.

- A caller who hangs up pays for what the provider had written by then.
- A JSON repair is a second request for the budget: the first answer is paid, then the repair is reserved.

When Redis is away, requests go on without limits, breakers and quotas (`redis_or_none`). After a failure nobody asks
it for 2 s, except for the work after the last byte.

One address may create 300 teams a minute through the hook.

### Mock providers

`docker compose -f docker-compose.yml -f docker-compose.mock.yml up --build` runs the whole platform with
no keys and no internet. `gateway/providers/mock.py` is a small separate service. The gateway reaches it
through its real adapters, so those are tested too. It is never a provider name of its own.

| Address on the mock | What it does |
| --- | --- |
| `/{provider}/v1/chat/completions`, `/{provider}/v1/models` | Answers like that provider, including its oddities from the table above |
| `PUT /_mock/{provider}` | Sets how it behaves from now on, see below |
| `DELETE /_mock` | Back to healthy, and forgets the recorded requests |
| `GET /_mock/requests` | Every body it received, oldest first, as `[{"provider", "body"}]`: shows what really left the gateway |
| `/healthz` | `{"service": "mock", "status": "ok"}` |

Body of `PUT /_mock/{provider}`, every field optional:

| Field | Meaning |
| --- | --- |
| `fault` | `none`, `429`, `500`, `401`, `timeout` (never answers), `slow_first_byte` (waits `delay_s`), `cut_stream` (drops the connection after a few chunks) or `no_usage` |
| `count` | How many requests the behaviour lasts, `reply` included. Left out: until it is reset |
| `retry_after` | Seconds for the `Retry-After` header of a 429 |
| `delay_s` | Wait before the first byte |
| `tokens`, `seconds` | Length and duration of a streamed answer. The load test uses 200 tokens over 2 seconds |
| `reply` | The exact text to answer with, for example broken JSON for the repair test |

A request that offers tools gets a tool call back, unless its last message is a tool result.

### Errors

A body above 2 MB is refused by Caddy with a 413 of the same shape.

| Code | Status | Type |
| --- | --- | --- |
| `invalid_request` | 400 | `invalid_request_error` |
| `blocked_topic` | 400 | `invalid_request_error` |
| `invalid_api_key` | 401 | `invalid_request_error` |
| `not_found` | 404 | `invalid_request_error` |
| `schema_validation_failed` | 422 | `invalid_response_error` |
| `rate_limit_exceeded` | 429 | `rate_limit_exceeded` |
| `budget_exceeded` | 429 | `insufficient_quota` |
| `internal_error` | 500 | `api_error` |
| `provider_unavailable` | 502 | `api_error` |

### Traces

`emit()` only puts the event on a bounded in-process queue. It never waits; when the queue is full
the event is dropped and `trace_queue.dropped` goes up. Text in an event is always redacted.

`latency_ms` of an attempt runs from the call until its last chunk, and `overhead_ms` is the total time
without the attempts. An attempt whose caller hung up before the first text has the outcome `cancelled`,
which says nothing about the provider.

### Experiments

`gateway/experiments.py` sends the traffic, `control/experiments.py` starts it and shows the results.

- **A/B test:** `routes.ab_split` with a `model` and without `ended_at`. `share` of the people get arm `b`, where
  that model is asked first and the others can still take over. The same `user`, else the same
  `X-Tomato-Session`, always gets the same arm; without both it is random. Requests that name a model
  of our catalog and chaos tests are in no arm.
- **Shadow traffic:** `routes.shadow_model` gets a redacted copy of `shadow_rate` of the good answers of
  teams of kind `normal`, after the last byte, at most 4 at once in each worker. Never copied: cached or
  failed answers, chaos tests, pictures. The team does not pay, but the daily cap counts it.
- **Admin API:** `GET /api/experiments/{route}`, and `POST` to `.../test {model, share_percent, points, version}`,
  `.../stop {version}` and `.../shadow {candidate, rate_percent, version}`.

## Redis keys

| Key | Holds |
| --- | --- |
| `rl:{key_id}`, `rl:hook:{ip}` | Sorted set of request times in the last 60 seconds |
| `rl:agent:{ip}`, `agent:day:{ip}` | Messages of one visitor to the refund agent: request times of the last 60 seconds, and the number in 24 hours |
| `spend:{team}:{yyyymm}`, `tok:{team}:{yyyymm}` | Money and tokens charged this month (IST) |
| `held:{team}` | Hash: trace id → `"<expires, unix s> <millionths of a rupee> <tokens>"`. Skip the expired ones |
| `spend:day:{yyyymmdd}` | Money charged to all teams today (IST), and what shadow traffic cost |
| `cb:{provider}`, `cb:{team}:{provider}` | Hash: real failures, and one team's chaos failures. No `state` field means closed, with `since, calls, failed, in_a_row`. Otherwise `state` is `open` or `half_open`, with `until` (unix s), `pause` (s) and `probe` (trace id) |
| `cool:{model}` | Exists while a model is paused, and holds the reason: `rate_limited`, `timeout` or `retryable` |
| `lat:{provider}:{model}` | Moving average of the time to the first text, in ms |
| `quota:{model}:minute`, `quota:{model}:day` | Hash: number of a 5 s or 1 h slice → requests we sent to a model, for `rpm_limit` and `rpd_limit`. Used today is the sum of all `day` fields |
| `cache:stats:{team}` | Hash with `hits` and `misses`. Requests that skip the cache are neither |
| `evals` | Stream without a consumer group. One entry, `run`, for each new run. It only wakes the runner, which finds its work in Postgres |
| `traces` | Stream with a consumer group. An entry has one field, `event`, and is deleted once it is stored, so the length is what still waits |
| `traces:dropped:{yyyymmdd}` | Trace events lost today (IST) on the way to Postgres |
| `budgets:checked` | Exists for 10 minutes after the spend counters were compared with the traces. Without it the trace worker compares them at once |
| `config` | Pub/sub channel. Any message means: forget all teams, keys, routes and prompts you keep in memory, because one of them changed |
