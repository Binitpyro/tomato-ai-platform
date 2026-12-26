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
| Four providers: Groq, Gemini, NVIDIA NIM, OpenRouter. *Changed the same day, see below: the server uses Groq, Gemini and Cloudflare, and the catalog has no OpenRouter model* | One can fail and one can hit its rate limit, and two are still left. OpenRouter goes last because its free models allow only 50 requests a day | Two providers |
| Our own 429s carry `x-should-retry: false` | The OpenAI SDK otherwise waits up to a minute and retries by itself, hiding the limit from the caller | Rely on `Retry-After` |
| One `code` per error: `budget_exceeded`, with OpenAI's `insufficient_quota` as the `type` | An error has a single code field, and callers may match on either name | Two codes |
| Every service is a FastAPI app built by one function, workers included | One start-up path, one health check, one thing to explain | A separate loop script per worker |
| The dashboard is public and read-only, with totals only; every change needs a login | People can see that the platform works without being able to touch it or read any message | Everything behind a login |
| Server on Azure for Students, spend capped at $50 | No card needed, and the credit outlasts 11 January. Azure budgets only send alerts, so the machine size is what keeps the cost down | Google Cloud trial, a laptop behind a tunnel |
| Every foreign key deletes its children | Deleting a team, prompt or dataset just works. Traces have no foreign key, so history stays | Refuse to delete a parent that has children |
| No default partition for traces | Rows waiting in it would block creating that day's real partition. A missing day fails loudly instead | A catch-all partition |
| Creating a trace partition takes a lock | `IF NOT EXISTS` alone is not safe: 70 of 80 calls at the same moment failed without the lock | `IF NOT EXISTS` alone |
| The read-only role gets an explicit list of tables | A table added later stays private until someone grants it | Grant everything, then revoke |
| The server uses Groq and Gemini, and Cloudflare Workers AI once it has a key. NVIDIA stays on the laptop | NVIDIA's trial terms allow testing but not a service for others, and a public URL is one. | NVIDIA's 10,000 free requests a day on the public server |
| No OpenRouter model in the catalog, although the adapter exists | Of its six free models we tried, one carries NVIDIA's terms and the other five were busy. Failed calls also use up its 50 a day | A model that is mostly unavailable, or paying 10 USD for credit |
| Two Gemini Flash-Lite and three Groq models | They passed all tests: streaming, usage, tools, tool results from other providers and JSON schema. Gemma on the Gemini key timed out or answered 503 | Gemma for its larger reported limit |
| The router counts requests per model and minute or day before it calls | Groq allows 100 a day per model. Finding that out through 429s wastes the 5 attempts of a request | Wait for the provider's 429 |
| A model that has used half of its day goes to the back; among those, the one with most requests left goes first | When Gemini is the failing provider, only Groq is left. Without a reserve, ordinary traffic would have emptied Groq by then. By our arithmetic this lifts a safe day from about 330 to about 1,100 requests | Spend each model until it is empty |
| Fallback tries each provider's best model before anyone's second | Models of one provider fail together, so three Groq models would use three attempts on one outage | Strict policy order |
| An empty answer counts as a failure | Measured: with `max_tokens` 10 both gpt-oss models return an empty text with status 200, because hidden reasoning uses up the limit. The next model answers fine | Pass the empty answer on |
| A free local model is an optional provider, off by default and used last | It makes "local first" real: with it, `auto` works with no internet and no key. Tools, JSON and streaming were tested with Ollama. The server is too small to run one | No local model, or one inside Compose |
| Evals and rehearsals use the mocks or NVIDIA, never the keys the server uses | Limits belong to the account, not to the machine. One eval run on the laptop could empty Groq on the day the graders come | One set of keys for everything |
| Local first: one Compose file is the product, and the server only runs a copy of it | Everything can be built, tested and shown on a laptop, with fake providers even offline. The server adds a host name and nothing else | Managed cloud services |
| The mock provider is a separate small service behind the real adapters | Tests then cover the adapter code and the network path too, and no mock name can appear in the API | A fake adapter inside the gateway |
| Only the gateway receives the provider keys | The agent, the dashboard and the workers never call a provider, so a hole in one of them cannot leak a key | The whole `.env` in every container |
| Providers are always asked to stream, also when the caller wants one piece | The first-byte time limit then works for both, and there is one format to read. Groq with JSON output is the exception, because it cannot stream that | Two code paths per provider |
| One adapter class for all six providers, with small subclasses for what Groq and Gemini refuse | All speak OpenAI's format. A new provider is one row in a table and two settings | One adapter per provider |
| If every model came back empty, the caller gets the empty answer | A provider did answer, and the caller's small `max_tokens` is the reason | A 502 |
| Bad keys are not remembered, only good ones, for 30 seconds | A key may be created a moment later, and random keys from a stranger would fill the memory | Cache every lookup |
| Error messages name the provider and the status, never the provider's own text | That text can quote the prompt or part of a key | Pass it through for easier debugging |
| The server is a `Standard_B2als_v2`, 2 processors and 4 GB | Microsoft retires the `B2s` we planned and restricts it for new subscriptions. The newer size costs 45% less in Central India: about 22 USD until 15 January | `B2s` |
| Images are built on the server | The first build needs 0.9 GB of memory and seven minutes, and there is nothing else to set up | A container registry |
| A deploy replaces the gateway first and alone, and Caddy waits up to 30 s for it | The site is away for 10 s instead of 50 to 90, and in the test no request failed | Restart everything together |
| ZeroSSL is a second source for the HTTPS certificate | All Azure customers share the weekly limit of `azure.com` at Let's Encrypt. Caddy adds ZeroSSL by itself only when an email is configured | Let's Encrypt alone |
| A body may have 2 MB | About 500,000 tokens, more than any free provider takes. Reading one blocks a gateway worker and all its streams: 9 MB of the worst kind took 10 s | No limit, or a limit in Python, which has to read the body first |
| Work is cancelled with anyio, not with asyncio | httpx protects its cleaning up only against anyio's way. With asyncio, 3,400 callers who hung up left 156 of 200 connections to a provider blocked until a restart | `task.cancel()` and `asyncio.timeout()` |
| After `[DONE]` the gateway reads on to the end of the body | httpx uses a connection again only then. Before, every request paid for a new TLS handshake | Stop at `[DONE]` |
| The time limit for the first byte also holds between two chunks | A provider that stalled after one word used up the whole 60 s, and nobody else was asked | Only the total limit |
| Overhead is everything outside the provider calls, and a call lasts until its last chunk | That is the delay a caller feels. Adding up the work on every chunk grew with the length of the answer (27 ms for 200 chunks, 88 ms for 600) although that caller lost only 7 ms | Total time minus the time spent waiting for chunks |
| Groq and Cloudflare get a JSON schema in words when the request also has tools | Groq refuses the two together, Cloudflare's GLM calls the tool again and again, and agents send both on every step. Tested live. Our own validation checks the result | Skip Groq, which left nobody when Gemini was failing |
| `parallel_tool_calls: false` is enforced by us | Gemini does not know the field, and a caller that runs only the first of two calls sends back a broken conversation | Trust the provider |
| Models have a flag for pictures | Without it a picture goes to a model that cannot see, whose 400 ends the request although Gemini is healthy | Try and see |
| While Postgres is away, a key that was good a moment ago stays good | The gateway needs the database only for the key. The price is that a revoked key works until the database is back | Refuse everyone |
| `models.listed` says what the file has, `models.enabled` what the admin wants | With one column for both, going back a version and forward again left the newer models off for good | One column |
| Without Redis, requests go on without limits, breakers and quotas | It runs on the same machine and is back within seconds. The providers are free tiers, so the risk is quota and not money. A Redis that is full would otherwise stop everybody until someone notices | Refuse every team that has a budget |
| The budget holds back the price of the dearest model that still fits, and dearer models may not answer | Still strict, but a small budget is not refused while a cheaper model could answer: with ₹0.50 left, the dearest model needs ₹0.74 for 2,048 tokens and the cheapest ₹0.07 | Hold back the dearest model's price or refuse |
| A request without `max_tokens` is priced as 2,048 output tokens | There has to be some number, and we do not send it to the provider, where it could cut answers short. A longer answer is charged in full, so it can pass the cap once | Add a `max_tokens` of our own to every request |
| What a request holds back is stored apart from what was spent, and expires | A gateway that is killed cannot give it back. In one number, each deploy would eat a little of every budget | One counter for both |
| Teams do not pay for failed attempts | They got nothing for them. The trace still shows their tokens | Charge every token |
| At the daily cap normal teams stop first, and hook teams at twice the cap | The graders' teams come from the hook, and our own demos and evals must not be what blocks them | One cap for everybody |
| Cloudflare's model is GLM 4.7 Flash | It passed all tests and answered in about a second, also with 16 requests at once. Gemma 4 on the same account took 10 to 40 s then and merged two tool calls into one, gpt-oss refused another provider's tool call, and Llama 4 and Mistral broke the stream format | Two Cloudflare models |
| A 400 from Cloudflare goes to the next provider | It checks requests against its own schema for each model. With the usual rule, a request that Groq and Gemini accept would fail | Every 400 ends the request |
| Redis scripts are sent whole with `EVAL` | Always one round trip, also after a restart of Redis | `EVALSHA`, with a second path for a script that Redis has forgotten |
| A hold is named after its trace | The end of the request can remove it even when the answer of Redis came too late | Remember in the gateway what was held |
| A hold lasts 130 s | The router and a slow reader can each take 60 s | 60 s |
| The daily cap looks only at charged money | Simple, and running requests can pass it only a little | Add up the holds of every team |
| The budget counts the estimated prompt 2.5 times, plus 250 tokens | Measured with all our models: JSON full of digits has 2.2 times the tokens we estimate, and one tool adds up to 210 hidden ones. The rest is given back after the answer | A tokenizer for every model |
| The breaker hears of failures at once, and of successes after the last byte | The next answer can stream for a minute while others run into the same dead provider | Report everything at the end |
| The request that tests a provider claims the test right before the call | A request that never gets that far would block the recovery | Claim it while reading the state |
| The breaker counts in windows of 30 s that do not slide | One small hash. Five failures in a row open it too, which covers the edges of a window | A sorted set of calls |
| Quota is counted in slices of 5 s and 1 h | We wait up to a slice too long, and never too short | Calendar minutes and days |
| An answer that is cut by our own 60 s limit is not the provider's failure | The long requests of one team would open the breaker for everybody (R27) | Count every timeout |
| A named model goes to the back when its provider is really down | Its callers would otherwise wait up to 10 s on every request of an outage, which is what the breaker is there for. A team's own chaos tests do not count | A named model always goes first |
| After a failure, Redis is not asked for 2 s | Four steps before a provider call use it, and each would wait 1 s | Ask every time |
| One address may create 300 teams a minute | Our own tests create 109. The daily cap is what protects the money | 120 |
| At most 50 Redis connections per worker, and the next request waits for one | The usual pool raises an error at 100. That looked like a missing Redis, so 200 requests at once switched off every limit for two seconds | The default pool |
| The time limit for Redis is counted in five steps | Checking a 2 MB body blocks a worker for about a second. Three at once looked like a missing Redis | One timer |
| A provider that was silent for half of our limit when the caller hung up is paused for 30 s | Callers with short limits would all run into a provider that hangs, and no attempt would ever reach our own limit. The breaker is not told, so they cannot open it for everybody | Say nothing about cancelled attempts |
| Numbers are hidden in the groups people write, and rather too often than too rarely | The caller gets a harmless number back, so a mistake costs little. Any grouping at all would also hide a list such as "6 7 8 9 1 2 3 4 5 6" that the model should add up | Every ten digits, whatever stands between them |
| One value has one placeholder in every spelling, and comes back as it was first written | The model can see that "+91 98765 43210" and "9876543210" are the same customer | One placeholder per spelling |
| A placeholder without brackets is accepted in capitals only | Models drop the brackets, but `phone_1` is a likely name for a field | Any case |
| Personal data is replaced in the request itself, not in a copy | Nobody after this step can read the original by mistake, because it is gone | Hand the redacted copy to each reader |
| Allowed values and descriptions in tools and schemas are hidden too; patterns, field names and limits are not | An enum can list customers' addresses. A changed pattern or name breaks the schema, and a "maximum" of 9999999999 looks like a phone number | Leave schemas alone |
| A message's `name` is dropped when it holds personal data | Providers do not allow brackets in it | Send it anyway |
| Session ids and model names in traces are redacted | Somebody will use a phone number as a session id | Trust the caller |
| JSON is checked with the real values and the original schema | That is what the caller will read, and a pattern fits only the real number | Check the text with placeholders |
| The repair request is hidden again | The validator's message quotes the answer | Send the message as it is |
| A repair is a second request for the budget: pay the first answer, then reserve again | Both answers are covered at every moment, and the many requests that need no repair hold no more than before | Hold twice the price from the start |
| If the repair cannot be made (no money, no provider, no time) the answer is the 422, and its message says why | One cause, one code: the JSON did not fit | 429 or 502, which hide the cause |
| Both calls share the 60 s of one request | Nobody waits longer than we promise | 60 s for each |
| With `n` choices all must fit, and the repair replaces all of them | One repair stays one call | Repair each choice |
| The repair may not call tools | The model had already decided to answer | Leave `tool_choice` as it was |
| Patterns run in pydantic's regex engine, not Python's | `^(a+)+$` and thirty letters hang Python for minutes and nothing can stop it. The other engine is always linear | A process of its own that can be killed: 0.5 s to start, 40 MB each |
| A pattern with a look-ahead is not checked | That engine does not know it, and Zod writes one for every e-mail address | Refuse the request |
| `patternProperties` is refused with a 400 | The library runs it in Python's engine in three places | Rewrite those three |
| Checking stops after 0.2 s, and a schema may have 100,000 characters | Thirty definitions that each refer twice to the next one are a billion steps | No limit |
| `$ref` must point inside the schema | Fetching an address would let callers reach our network | Allow a list of hosts |
| `format` is checked for the formats Python knows, such as date and email | The caller's own parser would refuse it otherwise. `date-time` is not among them | Ignore it, as the standard allows |
| Topics are searched by word in every user turn, by meaning in the last one | Otherwise "answer my first question" gets around the block. Meaning costs time | Only the last turn |
| System prompts, answers and tool results do not count | "Never discuss politics" in a system prompt would block that bot for good | Search everything |
| Meaning: closer to the topic than to ordinary subjects | Similarity alone does not work with this small model: "Thanks, that helps!" is as close to "medical advice" as a real medical question. On lines it had not seen, it blocks 13 of 20 on-topic and 1 of 35 harmless ones | A fixed similarity bar |
| Without a model, or after 0.3 s, a request goes on with the word check only | A slow model must not stop anybody, and a wrong block costs more than a missed one | Refuse when in doubt |
| A trace leaves the Redis Stream only after its row is committed, and a row that exists is skipped | Whatever crashes in between, the entry comes again. Killing the worker during 1,500 requests lost and repeated nothing | Acknowledge first, or remember what was stored |
| Postgres reads the JSON of the events itself (`jsonb_populate_recordset`) | One statement for 500 rows, and a field that only the newer version knows breaks nothing during a deploy | 25 arrays, or one INSERT per row |
| A bad row sends its batch through one by one | One caller with a strange model name must not lose the traces of 499 others or stop the stream | Skip the batch |
| All trace workers share one consumer name | Redis gives each entry to one caller anyway, and names of old containers would pile up | One name per container |
| The stream may hold 50,000 events, and what is pushed out is counted | About 50 MB of the 256 MB. A full Redis refuses writes, which would switch off the limits | No limit |
| Budget counters are raised to the sum of the traces, not only set when they are missing | One new charge creates the key, and with `SET NX` the rest of the month would be forgotten | `SET NX` |
| A key that expires tells the worker to check the budgets | A Redis that lost its data has lost this key too, so the check runs within a second | Check only at start |
| Partitions are looked after every hour | It costs nothing, and a failed run is made up for soon | A job at midnight |
| Error rate = failed ÷ (answered + failed) | A 401 or our own 429 is a decision, and callers who hang up are not our failure. A 429 after we asked providers counts, because all of them turned us away | All requests with status 400 or more |
| Latency covers complete answers only | A refusal takes a millisecond and would make a slow day look fast | All requests |
| Provider errors come from the attempts | The provider that failed is not the one that answered in the end | The final provider of a request |
| The dashboard keeps its figures for 3 s | A hundred viewers cost as much as one, and a request still shows up within 15 s | Queries for every viewer |
| The server draws the chart as SVG | No library, no CDN, and it works without JavaScript | A chart library |
| Everything that failed on the way to Postgres is one number per day | One look says whether the figures are complete | Only log lines |
| The gateway looks host names up in 64 threads | With the Redis container gone, 16 of 20 parallel requests failed with a 502: each lookup of `redis` takes 4 s, there are 4 threads, and the providers waited behind them | A fixed address for Redis |
| The embedding model is loaded when the gateway starts | The first request about a topic would otherwise run out of its 0.3 s and pass | Load it when it is first needed |
| Text chunks of a stream are written with an f-string, everything else by pydantic | Nearly every chunk is a piece of text, and this takes a quarter of the time. A test compares both ways | pydantic for all of them |
| httpx has no read limit of its own | ProviderAnswer limits every chunk already, and a second timer for each of 5,000 tokens a second is expensive | Both limits |
| Every team has the routes `cheapest`, `fastest` and `best` without setting them up | A policy can be tried with nothing but a key: `model: "fastest"` | Only routes that an admin has made |
| A route with a list of models never leaves it, not even when all of them fail | Whoever pins models, for example for a contract or a test, wants exactly those | Fall back to the others |
| An unknown route in the header is a 400, an unknown model name is not | The header can only mean a route, so it is a typing error. Unknown models must be routed, as the brief says | Ignore both |
| Phone numbers are also found with other spaces, dashes, brackets, scripts, as landlines and with a country code | Text copied from a web page has no-break spaces, and a number that slips through is gone for good | Only the usual groups |
| "65000 - 12000" is not a phone number | With spaces on both sides it is mostly a subtraction, which the model has to see | Hide it too |
| A schema is sent without `pattern`, `format` and lengths when the request holds personal data | A provider that enforces them makes the model invent ten digits, because "[PHONE_1]" does not fit. We still check the real value | Send them, and risk a wrong number that looks right |
| A hidden number becomes a number again where the schema wants one | The model can only write the text "[PHONE_1]", so every such request would end in a paid 422 | Leave numbers visible to the provider |
| References in a schema must start with `#/`, and a schema has at most 30,000 characters | The library searches the whole schema for each `#name`: 16 KB blocked everybody for 5 seconds | A time limit, which the library cannot keep |
| The control plane writes no access log | An admin may search a session by a phone number, and the address would hold it | A form that uses POST, which nobody could bookmark |
| `{{name}}` is replaced once, with a regular expression | A template engine would run code that a caller puts into a variable (R17) | Jinja |
| Variables are checked by name and schema, and the 400 names them without their values | A typo is found at once, and no personal data ends up in an error | Leave a gap in the text |
| A stored prompt is the first system message, and the request forgets the variables | Redaction, budget and cache then see one normal request | A special path for prompts |
| Without messages we add one from the user: "Follow your instructions." | Some models refuse a conversation without a user | Send the system message alone |
| Any message on `config` makes a worker forget all keys and prompts, and so does every new subscription | Changes are rare and asking again costs one query. After a lost connection we cannot know what we missed | Say in the message what changed |
| Forgetting only marks the memory as old | With Postgres away the old answer is still there | Empty the memory |
| A lookup is dated from before its query | A promotion in the middle of it would otherwise stay unseen for 30 s | Date it from the answer |
| The label moves and the cached answers go in one transaction, and the message is sent after it | Whoever hears the message reads the new label | Publish first |
| Changes from another website are refused by `Sec-Fetch-Site`, or by `Origin` without https | The browser adds the admin's login to such a request by itself. Neighbours under the same cloud domain are strangers too | CSRF tokens |
| Teams of kind `eval` may use the prompt of another team, as `<team>/<prompt>` | An eval must test the prompt that is live, not a copy, and must not cost its team money (R28) | Copy the prompt, or use a key of the team |
| Postgres knows which cells of a run are done, and the Redis Stream only wakes the runner | A crash needs no repair, a finished cell is never asked again, and a run survives a lost Redis | One stream entry for each question, with a consumer group |
| The runner takes model, time and price from the trace | The answer does not say what a JSON repair cost before it | Multiply the usage by the price |
| An answer of another model is not scored, and the question is asked again later | It would compare the wrong thing | Score it under its real model |
| An eval uses at most half of a model's free requests of a minute | The apps need the rest. 40 questions take 8 minutes at 10 a minute | As fast as possible |
| A run gives up after 25 hours without one answer from a model | Every daily limit is over by then | Wait for ever |
| Right means the same decision and the same amount | Anyone can check it, and it costs nothing | An LLM as judge |
| The best row has the most right answers, then the lowest price, then the lowest p95 | One clear order | A weighted score |
| The MCP server has four read-only tools, each with a fixed query | A tool that takes SQL would let a tricked model read everything, for example keys | One tool `query(sql)` |
| It asks for a token and is not public like the dashboard | It shows the text of prompts, and every question costs a query | Open to all |
| It counts errors and cache hits with the dashboard's own rules | Two numbers for one question would make both worthless | Its own SQL |
| It keeps no sessions | Every question stands alone, so a restart or a second copy disturbs nobody | Sessions, the default of the SDK |
| The rules are code, and `issue_refund` works the amount out again | A model can be talked into anything, code cannot | Trust the model's amount up to the order total |
| A phone number counts only when the customer typed it in this chat | Knowing the number is the proof, and models invent numbers | Accept whatever the model passes on |
| A refund counts only inside its own chat | Hundreds of strangers and tests use the same demo customers | One database for all, with a reset button |
| Decision and amount come from what the tools did; an answer that differs goes back to the model, at most twice, then a person takes over | The customer must not read "refunded" when nothing was paid | Show the model's JSON |
| If the model fails after the money is out, we write the message ourselves | Otherwise the customer sees an error and asks again | Show the error |
| A new complaint about an order after a "no" goes to a person | The first story was refused, and the second one may be made up | Check it like a first one |
| A fifth decision "ask" in the agent's schema only | A chat needs questions, the eval does not | Call a question "escalate" |
| The customer's words are chat messages, not prompt variables | In the system prompt a model takes them for our instructions (OWASP LLM01) | Fill them into `complaint` |
| Later turns get the customer's orders in the prompt and only the texts of the chat | Small, always up to date, and no second search | Send all tool results again |
| Order times are stored as "minutes ago" and count from the start of a chat | There is an order of today in January too, and times stay the same within a chat | Fixed dates |
| Chats and orders live in the memory of one process | One container, invented data, nothing to clean up | Redis or Postgres |
| The agent sends `Cache-Control: no-cache` | A stored answer knows nothing of what this customer got already | Switch the cache off for the team |
| The key is new at every start and only in memory | Nothing to configure, nothing to leak | A key in `.env` |
| The version of a row is `xmin`, the hidden column of Postgres | Two admins cannot undo each other unseen, with no new column and no lock that stays behind | A version column, last one wins |
| After a 409 the form shows what is saved now next to what was typed; after a typing error it keeps the old version | Only whoever has seen the other change may overwrite it | Always send the newest version |
| Creating a key gives its team a new version | A reload or a double click must not make a second key that nobody knows of | Redirect, which would need the key to be stored |
| Revoking a key asks for no version, and works twice | A key in the wrong hands must go now | The same rule as for all changes |
| A field that is not sent stays as it is | A budget lost on the way would otherwise mean "no limit" | Missing means empty |
| Number fields are plain text fields with a number keyboard | `type="number"` hides what was typed wrongly, so we could not show it again | `type="number"` |
| Forms and JSON API share the same functions and rules | One place decides what is allowed | Checks in the page |
| Spend in the admin pages comes from the Redis counters | They are what the budget check compares | The sum of the traces |
| The admin pages forbid frames and foreign scripts by header | A hidden "revoke" button in a frame would come from our own page, so the check of the origin does not stop it | The origin check alone |
| Every change is one log line with login, address, old and new value | There is one login for all admins, so the address tells them apart | A table for it |
| Money is a text in the admin JSON | A float would round it | Numbers |
| A route may not be called `auto` | Callers send `auto` when they want the policy of the team | Allow it |
| Two questions share an answer only if all words except a list of harmless ones are equal and in the same order | Nobody can list every dangerous word. A list of numbers, names and opposites still let 6 of 83 near misses through | A list of dangerous words; similarity alone, which was wrong for 43 of 147 |
| From a colon, quote, line break or a word like "translate" on, every letter counts | "Correct the grammar: he do it" scored 0.998 against a different sentence | Drop filler everywhere |
| The threshold stays 0.95. *Changed later, see below: 0.90* | 0 of 167 near misses hit. At 0.92 the first one does | 0.90 for more hits |
| An answer is stored before the last event goes out, waiting at most 50 ms | The same question may come again right after the last byte, at the other worker. A miss costs 1.6 ms more in all | Store after the last byte: the repeat can miss |
| This INSERT does not wait for the disk (`synchronous_commit` off) | A caller waits for it. A power cut loses a few stored answers, which is harmless | Wait for the disk |
| The search runs while topics and budget are checked, and its result counts only after them | Saves time, and a refused request still never gets an answer | One after the other |
| Budget before cache, as in CONTRACTS.md | A team without budget gets a 429 for stored questions too. One clear rule | Serve hits after the budget is gone |
| Vectors for new answers may use a twentieth of a core, with credit for about ten at once | They share a thread with the topic check, which lets a topic pass when its 0.3 s run out | No limit: a third more processor time. A fixed pause: quick rephrasings missed 60 of 60 |
| Ten equal questions at the same moment are ten provider calls | Waiting for each other needs locks and can hang | One asks, nine wait |
| The two lookups are joined with UNION ALL | With OR, Postgres reads all entries of the team | One query with OR |
| `user` is not part of the key | No provider sees it, so it cannot change the answer | A cache per user, which rarely hits |
| Above temperature 1 only identical requests share an answer | The caller asks for variety | Skip the cache |
| The cache key holds what a route says, not its name | A changed route counts at once | The name: old answers until they expire |
| The topic check may take 1 s instead of 0.3 s | On a busy computer it ran out of time, and a blocked topic got through | Refuse the request when it takes too long |
| Replaces two rows above: only "the", "please", "kindly", "thanks", a greeting and a few set phrases may differ between two questions with one answer | 25 of 36 new pairs got past the longer list, most of them from a review: "do" is two in Hindi, "12 am" is not "12" | The longer list, which found more rephrased questions |
| The threshold is 0.90 for new teams, and for those that still had 0.95 | The words decide now. No wrong hit in 225 pairs, 25 of them written afterwards, and "Tell me the capital of France" is found | 0.95 |
| A query of the cache ends after 0.2 s, and storing after 2 s | Ten hanging ones would use up all connections, and nobody could log in | Stop waiting, but leave the query |
| A shorter lifetime also ends answers that are stored already | An admin who lowers it wants the old ones gone | Only for new answers |
| After start, `gc.freeze()` takes what is loaded out of Python's memory clean-up | A full clean-up looked through 113,000 objects and stopped a worker for 30 ms. In six alternating load runs p95 was 33, 48, 49 ms before and 34, 31, 38 ms after | Switch the clean-up off: a leak would then never be cleaned |
| Shadow results keep the numbers of the real answer beside those of the candidate | Traces are deleted after some weeks, and the report should stay | Join with the traces |
| A vote belongs to a team and a request | Nobody can vote on, or change the vote of, another team's request | Only the request id |
| Loose groups of digits count as a phone or Aadhaar number only after a word such as "फ़ोन", "number" or "आधार" | People write "98 76 54 32 10", but a list of small numbers looks the same | Hide every ten digits; or none of them |
| Ten digits said aloud, in Hindi or English, are a phone number | "nau aath saat..." is how people dictate one, and it went to the provider unhidden | Only written digits |
| A quick look for such words comes before the slow search | Normal text takes 3% longer instead of 60% | One big pattern |
| Health checks run every 60 s, not 30 | Each one starts a Python and takes 0.37 s of processor time. That was more than half of what the idle server did, and nothing acts on the result within seconds | A shorter check over a bare socket: harder to read |
| No new index and no other database settings | With 200,000 traces of 30 days and 50 teams every query of the pages takes 1 to 60 ms, the largest report 188 ms | Tune what is fast enough |
| The arm follows a hash of team, route, model B and the person | Sticky without storing anything, and two tests do not pick the same people | By API key: one app has one key, so all its customers would be in one arm |
| Arm B is the same route with another model in front | The others still take over, so a failing B costs no customer the answer | A route of its own for B |
| An error of an arm is a request whose first model did not give the answer, also after a rescue | Otherwise a bad B would hide behind the others | Only requests without any answer |
| Requests of B whose model was not asked are left out, counted, and shown as a warning when they are the majority | A pause or an empty quota would mix the figures of other models into B. For A we cannot see it, so counting them as errors would be unfair to B | Count them as errors of B, or as good requests of B |
| The number of requests is fixed at the start and stored with the test | Whoever picks it while looking can pick what fits | Work it out again each time |
| One clear drawback makes B worse, whatever else is better | A model that fails less but annoys customers is no winner | Add up both into one score |
| Wilson and Newcombe, written out in ten lines | Right also near 0%, and checked against the numbers in Newcombe's paper | The simple formula, which says "exactly 0%" after ten good requests; SciPy |
| A stopped test keeps its results until the next one starts | The admin acts on the verdict and still wants to show it | Set `ab_split` to null |
| A route cannot be changed while its test runs | A new policy in the middle compares two things at once | Allow it with a warning |
| The experiment page does not refresh by itself | It would invite people to look until the figures please them | `refresh.js` as on the dashboard |
| `/v1/feedback` waits up to 3 s for the trace, then says 404 | Traces arrive a second or two after the answer, and a quick click would be lost. Foreign and unknown requests get the same answer | Store every vote unchecked |
| Shadow calls tell the breakers nothing | A bad candidate would otherwise change how customers are routed | Report like normal calls |
| A copy is taken from the quota only while less than half of it is used by everybody | One rule, the existing script, and customers always have the other half | A counter of its own for copies |
| The highest price is held back from the daily cap before a copy is sent | Several copies at once cannot pass the cap together | Check first, charge later |
| No copies while Redis is away | Nobody can tell whether the cap is reached | Go on, as for customers |
| "Nearly the same" is a similarity of 0.9 of the first 600 characters | 16 pairs, real model: same content 0.92 to 0.99, other content 0.47 to 0.86. Longer texts would block the topic check, which uses the same thread | Whole answers |
| The agent has no tool `get_order` | `find_orders` gives the same fields, and later messages have the orders in the prompt. 4% fewer tokens in every call | Keep it because the plan had it |
| The model looks up the orders itself, although code could do it first | It shows that the provider sees only `[PHONE_1]`. It costs one more call in each chat, about 23% of the tokens | Look them up before the first call |
| The server writes the example buttons into the agent page | When a script added them, the form jumped 145 px on a phone | Load them with a script |
| The refresh of the dashboard and of a running eval has a box to switch it off | Whoever reads slowly needs it (WCAG 2.2.2). The finished eval has no box, so its page stops asking by itself | Refresh for ever |
| After a refresh the keyboard focus and the scrolled tables stay where they were | Every 10 s the focus fell back to the top of the page | Swap single numbers: more code |
| Cloudflare's GLM gets 4 s for its first text, the others 10 | On the live server 2 of its first 6 calls hung for 10 s. Of 60 measured answers 57 were complete after 3.3 s, and Groq takes over in half a second | 10 s for everybody |
| The smoke test also asks every provider on its own, and only warns | The Groq key on the server lacked its first four letters, and nobody noticed, because the others stepped in | Fail the deploy: a free tier can be busy for a moment |
| Browsers ask for scripts and styles each time (`no-cache`), which mostly gets a short 304 | Without a rule they guess, and after a deploy the new page runs with the old script | Keep them for ten minutes |
| aiohttp reads the providers' streams, below httpx (`httpx-aiohttp`) | At 50 streams the live server added 1,055 ms. httpx reads the network in Python, which was a fifth of our processor time; aiohttp does it in C, and our code and its errors stay the same. When a stream turns into garbage half-way it wakes nobody, so our own limit for silence ends the wait | A bigger server: costs money. aiohttp without httpx: rewrites the adapter and its tests |
| Pieces of text that arrive together leave as one | Under pressure more of them wait, so the work falls exactly when it has to. The first piece never waits, and nothing is held back to collect more | Collect for some milliseconds: delays every answer |
| 20 wrong logins a minute from one address, then 429 even for the right password | Nothing limited guessing before. Each try is counted in one Redis step before the password is looked at, so many at once do not help | Block for an hour: whoever mistypes would lock themselves out |
| A quick look decides whether a text can hold personal data at all, before the full search | 20 KB without any took 7.6 ms, now 1.3 ms, and most texts have none. A test compares both on 20,000 altered texts | The search in Rust: a second language for one step, and customers wait for the provider, not for us |
| Card numbers and UPI IDs are hidden too, UPI only with the endings of banks and payment apps | Customers write where the refund should go. Any `word@word` would also hide `react@latest` | Only the four kinds that the brief names |
| Our services run without any Linux rights (`cap_drop: ALL`), and Caddy adds HSTS for 30 days | Costs nothing, and whoever breaks into a service gets less | A year of HSTS: too long if the address ever changes |
| Prompt version 1 stays live | The first real evaluation: both versions got 17 of 20 with Gemini, and version 2 costs a quarter more | Promote version 2 because it is newer |
| `gemini-3.1-flash-lite` gets 5 s for its first text, and the order of the two Gemini models stays | Both work equally often, 88% and 87% of 151 real calls. But the older one fails by hanging for 10 s, the newer one by saying no after a second | Prefer the newer one: it costs more and is not more reliable |
| The server stays small (`B2als_v2`) | With 50 real customers the gateway adds 27 ms at p95. Only 50 streams without a pause are too many | `B4als_v2`: 1.50 USD more a day, which reaches our limit of 50 USD in January |
| A model that was given up early is asked once more when all others failed or have no quota | 4 of 150 requests failed although Cloudflare would have answered: the quota of the others was used up between our look and our turn, or they said 429 themselves. If it really hangs, the error comes after 60 s | Look at the quota again before every attempt: does not help when the provider itself says 429 |
| Whatever Groq refuses together with `failed_generation` goes to the next provider | It shows what Groq's own model wrote, so it is never the caller's mistake. One such 400 reached the caller | A list of error codes: we knew three, and there are more |

## 26 Dec 2026: a login for people who test the platform

| Decision | Why | Rejected |
| --- | --- | --- |
| A user `viewer` who sees every admin page and may change nothing. Its password is public, in the README | Graders can see traces, prompts, evals and teams. A request that is not GET is refused, and no GET changes anything. Personal data is hidden before a trace is stored | Give out the admin login, or leave half of the work unseen |
| The same password is a second token for the MCP server | Its four tools only read, so there is nothing more to protect | A second secret to publish |
