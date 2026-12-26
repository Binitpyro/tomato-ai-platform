# Architecture

How the platform is built, where its data lives, and what each choice costs. The exact interfaces are in
[CONTRACTS.md](CONTRACTS.md), and every decision with its reason is in [DECISIONS.md](DECISIONS.md).

## Services

```mermaid
flowchart LR
    apps[Apps and OpenAI SDKs] --> caddy[Caddy<br>HTTPS]
    browser[Browser] --> caddy
    caddy --> gateway[Gateway<br>2 workers]
    caddy --> control[Control plane<br>dashboard, admin pages]
    caddy --> agent[Refund agent]
    caddy --> mcp[MCP server]
    agent -->|OpenAI SDK| gateway
    evals[Eval runner] -->|like any app| gateway
    gateway --> providers[Groq, Gemini, Cloudflare]
    gateway <-->|limits, budgets, breakers| redis[(Redis)]
    gateway <-->|keys, prompts, cache| pg[(Postgres<br>pgvector)]
    gateway -.->|traces, after the last byte| redis
    redis -.-> worker[Trace worker] -.-> pg
    control --> pg
    mcp -->|read only| pg
```

| Folder | What it is |
| --- | --- |
| `gateway/` | The hot path. `main.py` shows all steps in one function |
| `control/` | Dashboard, traces, prompt registry, evals and admin pages |
| `trace_worker/` | Redis Stream to Postgres, partitions, budgets after a loss of Redis |
| `eval_runner/` | Asks the gateway every question of a dataset and scores the answers |
| `refund_agent/` | The reference app. It reaches models only through the gateway |
| `mcp_server/` | Four read-only tools |
| `common/`, `migrations/` | What the services share |

Everything runs from one Docker Compose file, on a laptop as on the server (2 processors, 4 GB). Only the
gateway gets the provider keys. The dashboard and the MCP server use a database role that can only read.

## One request

```mermaid
sequenceDiagram
    participant A as App
    participant G as Gateway
    participant R as Redis
    participant P as Postgres
    participant L as LLM provider
    A->>G: POST /v1/chat/completions
    G->>G: key, from memory
    G->>R: requests per minute
    G->>G: fill in the stored prompt, hide personal data, refuse blocked topics
    G->>R: hold the worst-case price against the budget
    G->>P: cache: identical request, then the same question in other words
    G->>R: breakers and free quota, to order the models
    G->>L: call, retry once, fall back to the next provider
    L-->>G: stream
    G-->>A: stream, with the personal data put back
    G->>P: store a good answer in the cache
    G-->>A: last byte
    Note over G,P: The hot path ends here
    G-)R: real price, and the trace into a stream
    R-)P: trace worker, up to 500 traces at once
```

- **Fallback** works until the first word has reached the caller. After that the stream ends with an error, because
  two models cannot share one sentence.
- **JSON answers** (`response_format`) are held back until they fit the schema. If one does not, the model gets one
  chance to repair it.
- **A caller who hangs up** ends the call to the provider at once, and the team pays only for what was written until then.

## Data model

```mermaid
erDiagram
    teams ||--o{ api_keys : "has"
    teams ||--o{ routes : "has"
    teams ||--o{ prompts : "owns"
    teams ||--o{ cache_entries : "keeps apart"
    teams ||..o{ traces : "no foreign key"
    prompts ||--|{ prompt_versions : "has"
    prompts ||--o{ prompt_labels : "production, staging"
    prompt_versions ||--o{ prompt_labels : "is live as"
    prompts ||--o{ cache_entries : "promotion deletes"
    datasets ||--|{ dataset_items : "has"
    datasets ||--o{ eval_runs : "is used by"
    eval_runs ||--o{ eval_results : "has"
    dataset_items ||--o{ eval_results : "question"
    prompt_versions ||--o{ eval_results : "prompt"
    traces ||..o{ shadow_results : "no foreign key"
    traces ||..o{ feedback : "no foreign key"
```

| Table | Worth knowing |
| --- | --- |
| `teams` | Policy, monthly budgets in ₹ and tokens, blocked topics, cache threshold and lifetime |
| `api_keys` | Only the SHA-256 of a key. The key itself is shown once |
| `models` | Price, quality, abilities and free limits. Filled from [common/models.toml](common/models.toml) at every start |
| `routes` | A policy and a list of models under a name, with an optional A/B test or shadow model |
| `prompt_labels` | Promoting a version moves the label `production`. That is one update and no deploy |
| `cache_entries` | Answer, exact hash, context hash, words and numbers of the question, embedding (384 numbers) |
| `traces` | One partition per Indian day, kept for 35 days. No foreign keys, so inserts stay cheap |

| In Redis | Why there |
| --- | --- |
| Requests of the last minute, spent money, held money | Must change in one atomic step for all workers |
| Breakers, pauses, free quota per model | All workers must see a dead provider at once |
| Traces on their way to Postgres | A stream keeps them when the worker is away |

Redis writes a log to disk. If it still loses its data, the trace worker rebuilds this month's spend from the traces.

## Trade-offs

| Choice | What it gives | What it costs |
| --- | --- | --- |
| Python for the gateway | One language for all services, and code that is short to read | More processor time per stream than Go or Rust. 50 streams that never pause are too many for two processors |
| The worst-case price is held before each call | Parallel requests can never overspend a budget | A team near its limit is refused a little early |
| The cache compares words first and meaning second | None of 225 look-alike questions got a wrong answer | Only 25 of 70 rephrased questions are found |
| Personal data is found by pattern | Fast, and it works the same every time | Names and street addresses are not hidden |
| An open breaker moves a provider to the back instead of removing it | A request still has a chance when all breakers are open | It may meet a broken provider as its last try |
| Without Redis, requests go on | An outage of our own Redis does not stop 40 teams | No limits, budgets and breakers until it is back |
| Traces are written after the answer, from memory | No request ever waits for them | A killed gateway loses the few that had not left yet |
| No vector index | Exact results, because each group of possible matches is tiny | A group with very many entries would become slow |
| One server, one Redis, one Postgres | Cheap, and easy to run and to explain | No spare: when the server is down, the platform is down |
| Free provider tiers | No bill | Quotas run out first when traffic grows |

## When something breaks

| Broken | What callers notice |
| --- | --- |
| One provider | Nothing, another one answers. After five failures in a row it goes to the back of the line |
| All providers | A 429 or 502 in OpenAI's error format, which says what each one answered |
| Redis | Answers go on. Limits, budgets and breakers are off. Traces wait in memory, up to 10,000 per worker |
| Postgres | Keys used a moment ago keep working. The cache misses, and traces wait in Redis |
| Trace worker | Nothing. The dashboard is behind until it is back |

## At ten times the traffic

1. **Provider quotas** end first: paid keys with higher limits.
2. **Writing traces**: more trace workers, then a store made for this, such as ClickHouse.
3. **The single Redis**: split its keys by team.

The gateway keeps nothing between requests that another copy would need, so more copies can run side by side.
