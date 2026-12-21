# Decisions

Newest last. Each entry: what was decided, why, and what was rejected.

## 22 Dec 2026: foundations

| Decision | Why | Rejected |
| --- | --- | --- |
| An open breaker moves a provider to the back of the line; only the provider named in the chaos header is excluded | Failing each provider in turn opens every breaker. Skipping open ones then leaves nobody, and the request fails although a healthy provider exists (simulated: 5 calls per provider, every call for the last one failed) | Skip a provider whenever its breaker is open |
| One retry per request and at most 5 attempts | With 4 attempts and a retry for each provider, two failing providers use up everything and the third is never tried | 4 attempts, one retry per provider |
| Requests per minute use a sliding 60-second window | "At most N in any minute" is exactly what the limit says. GCRA refills during slow calls: at 10 rpm with 3 s calls, the first 429 came on call 20 instead of 11 (simulated) | GCRA, fixed window |
| Fill in registry prompts before redacting | Prompt variables hold customer text, so the other order would send a phone number to the provider | Redact first |
| Requests that contained personal data, or sent `no-cache`, skip both cache layers | After redaction two customers' questions look the same, so even an exact match could serve one customer's answer to another | Check only before the similarity search |
| The chaos header skips the cache | A cached answer would hide the failure the test asks for, and the breaker would never see it | Treat chaos requests like any other |
| Traces are kept for 35 days | Month spend is rebuilt from traces when Redis loses it, so a whole month must be there | 14 days |
| 401, 402, 403, 404 and 413 from a provider move on to the next one | An expired key or a retired model is our problem with that provider, not the caller's mistake | Return every 4xx to the caller |
| Those statuses do not count for the breaker | 413 depends on the request, so one team's long prompts could otherwise open the breaker for everyone | Count every failure |
| A request can name its route: `model` or `X-Tomato-Route` | Policies are per route, so a request needs a way to pick one | One policy per team only |
| Trace primary key is (trace_id, started_at) | Postgres needs the partition column in every unique constraint. A replayed event has the same start time, so duplicates are still caught | trace_id alone |
| Ordinary indexes on the cache table, no vector index | The filters leave a handful of rows. An approximate vector index filters after its search and would miss valid hits | HNSW |
| Aadhaar and PAN are redacted by pattern, without checksum or holder-type checks | The brief asks for patterns, and numbers such as ABCDE1234F would slip past the stricter checks. Hiding a harmless number costs little, leaking a real one costs a lot | Verhoeff and holder-type validation |
| Teams made by the hook get ₹50 and 60 requests per minute by default | A test that loops over four providers passes 30 requests a minute easily. The budget and the daily cap still limit abuse | 30 per minute |
| The budget reservation is strict: a request whose worst case does not fit is refused, even a team's first | A budget is a promise. Bending it for the first request would allow overspending on purpose | Let one request through while nothing is spent |
| Four providers: Groq, Gemini, NVIDIA NIM, OpenRouter | One can fail and one can hit its rate limit, and two are still left. OpenRouter goes last because its free models allow only 50 requests a day | Two providers |
| Our own 429s carry `x-should-retry: false` | The OpenAI SDK otherwise waits up to a minute and retries by itself, hiding the limit from the caller | Rely on `Retry-After` |
| One `code` per error: `budget_exceeded`, with OpenAI's `insufficient_quota` as the `type` | An error has a single code field, and callers may match on either name | Two codes |
| Every service is a FastAPI app built by one function, workers included | One start-up path, one health check, one thing to explain | A separate loop script per worker |
| The dashboard is public and read-only, with totals only; every change needs a login | People can see that the platform works without being able to touch it or read any message | Everything behind a login |
| Server on Azure for Students, spend capped at $50 | No card needed, and the credit outlasts 11 January. Azure budgets only send alerts, so the machine size is what keeps the cost down | Google Cloud trial, a laptop behind a tunnel |
| Every foreign key deletes its children | Deleting a team, prompt or dataset just works. Traces have no foreign key, so history stays | Refuse to delete a parent that has children |
| No default partition for traces | Rows waiting in it would block creating that day's real partition. A missing day fails loudly instead | A catch-all partition |
| Creating a trace partition takes a lock | `IF NOT EXISTS` alone is not safe: 70 of 80 calls at the same moment failed without the lock | `IF NOT EXISTS` alone |
| The read-only role gets an explicit list of tables | A table added later stays private until someone grants it | Grant everything, then revoke |
| Local first: one Compose file is the product, and the server only runs a copy of it | Everything can be built, tested and shown on a laptop, with fake providers even offline. The server adds a host name and nothing else | Managed cloud services |
| The mock provider is a separate small service behind the real adapters | Tests then cover the adapter code and the network path too, and no mock name can appear in the API | A fake adapter inside the gateway |
| Only the gateway receives the provider keys | The agent, the dashboard and the workers never call a provider, so a hole in one of them cannot leak a key | The whole `.env` in every container |
