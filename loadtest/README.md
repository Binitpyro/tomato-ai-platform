# Load test: how much time does the gateway add?

50 streams run at the same time for 2 minutes, twice: straight against the mock provider, then through
the gateway. The mock answers both with the same 200 tokens over 2 seconds, so the difference is the
gateway's own work. The target is under 50 ms at p95.

## Run it

From the repository root, on any computer with Docker. No keys are needed. It takes about 4.5 minutes.

```powershell
docker compose -f docker-compose.yml -f docker-compose.mock.yml -f loadtest/compose.yml run --rm --build k6
```

The short mode, for a quick check in about half a minute. It has only 200 answers per run, so trust its
p50 and take p95 and p99 as a hint:

```powershell
docker compose -f docker-compose.yml -f docker-compose.mock.yml -f loadtest/compose.yml run --rm --build -e LOAD_SECONDS=10 k6
```

Both commands first build and start the gateway, the mock, Postgres and Redis as a separate project called
`tomato-load`, so a platform that already runs on this computer is not touched. The very first run also
downloads k6's event-stream module, which can take a few minutes, and keeps it for the next time.

Afterwards, this removes the containers and the test database:

```powershell
docker compose -p tomato-load down --volumes
```

## Read the result

- **First token, added** is what a user notices: how much later the answer starts.
- **Whole answer, added** also counts everything the gateway does until the stream closes.
- The verdict takes the larger of the two at p95, and any error makes it NOT MET.
- "Added" is the p95 of one run minus the p95 of the other. No single request can be measured both
  with and without the gateway, so this is not the p95 of the differences.

## Latest result

23 December 2026, full mode, with everything a request passes, two gateway workers, on the development PC. Every
question is new, so the cache searches and stores each time and never helps. No errors in 2,935 answers through the
gateway:

| Milliseconds | p50 | p95 | p99 |
| --- | ---: | ---: | ---: |
| First token, added | 10 | 17 | 23 |
| Whole answer, added | 11 | 20 | 38 |

**On the live server** the target is missed. It is an Azure `B2als_v2` with two threads of one core, which it shares
with k6, the mock and the live site. One minute each, before and after the second saving below, no errors:

| Milliseconds added | p50 | p95 | p99 |
| --- | ---: | ---: | ---: |
| First token, before | 343 | 934 | 1,644 |
| First token, now | 126 | 356 | 839 |
| Whole answer, before | 506 | 1,055 | 1,971 |
| Whole answer, now | 136 | 361 | 692 |

The processor was completely busy: a sample showed the gateway at 107% of a thread, and k6 and the mock together at 65%.
So requests wait for their turn, and the numbers say how full this server is more than how much work a request is. In real
use the providers run elsewhere, which leaves the gateway more, but 50 full-speed streams are more than this size is for.

What made it cheaper, in processor time for each token:

| Saving | Before | After |
| --- | ---: | ---: |
| No second timer for every token, and a shorter way to write a piece of text | 394 µs | 340 µs |
| aiohttp reads the network with C code, and pieces that arrive together leave together | 402 µs | 324 µs |

The second pair was compared in turns on the same afternoon, old and new. With only one core for the gateway, p95 fell from
about 590 ms to between 72 and 91 ms, because under pressure more pieces arrive together and the work gets less.

A cache miss costs about 15 ms at p95 here, most of it for the vectors of new answers. They may use a twentieth of a core
(`VECTOR_SHARE`).

Expect about 15 ms of difference between two runs of the same code, and keep the computer idle.

The gateway uses about 1.5 processor cores for this. The live server has only two, and slower ones, so expect
more there. Later features also run on every request: repeat the test after each of them.

## With real customers and real models

`customers.js` is the other half of the picture: 50 customers on your computer talk to a deployed site over the internet.
All ask in the first second, read the answer, think for 3 to 8 seconds and ask again, three questions each. It needs
`TOMATO_EVAL_HOOKS=1` there and uses about 150 real answers of the free quotas, so do not run it often.

```powershell
docker run --rm -v "${PWD}/loadtest:/loadtest:ro" -v tomato-load_k6_home:/home/k6 -e SITE=https://YOUR-SITE grafana/k6:2.3.0 run --quiet /loadtest/customers.js
```

A real provider is never equally fast twice, so nobody can subtract a run without the gateway. What the gateway added is
`overhead_ms` in the traces: the total time minus the time in which a provider was working.

23 December 2026, live server, 150 questions, the first of two runs, version `6cbf388`:

| Milliseconds | p50 | p95 | longest |
| --- | ---: | ---: | ---: |
| **Added by the gateway** (138 answers of a model) | 6 | 27 | 54 |
| Added in the first five seconds, 50 requests at once | 12 | 35 | |
| First words, seen by the customer | 503 | 4,665 | 10,494 |
| Whole answer, seen by the customer | 2,315 | 5,479 | 12,883 |

The slow ones waited for a provider: Cloudflare did not start within 4 s in 9 of 89 calls. 12 answers came from the cache.

6 requests failed. Gemini broke off 2 answers itself ("high demand"), which nobody can repair once the customer has read the
beginning. The other 4 were our mistake: Cloudflare got only 4 s because others seemed to be left, but their free quota for
the minute was gone by then.

The second run, version `7bea29e`, asked it once more in that case, which saved 4 requests. 3 others still failed, because
Groq itself said 429 to the last model on the list. Since then the slow model is asked again whatever stopped the others.
The gateway added 22 ms at p95 in this run. Cloudflare was slower: one answer took 58 s, nearly all of it Cloudflare's.

## What makes it honest

| Trap | What the test does |
| --- | --- |
| k6 normally measures up to the first header, which can arrive long before the first token | Reads the stream event by event and stops the clock at the first piece of text |
| A cached answer looks like a very fast gateway | Every question is ten random words, and an answer marked as cached counts as an error |
| The free-tier limits in the catalog would stop the test after a few seconds | The mock stack sets `FREE_TIER_LIMITS=0` |
| Two providers could answer at a different pace | Both runs use the same model of the same mock provider |
| 50 requests in the same instant, again and again, is not how people behave | Spreads the first requests over 2 seconds, in both runs |
| The first request of each stream opens connections, which happens only once after a restart | Sends it but does not time it, in both runs |
| k6 and the gateway share the processor | Run it on a computer with free cores, and write down which one it was |

## Is the test itself right?

Checked on 22 December 2026 with a stand-in for the gateway that only copies bytes and waits a set time:

| Built-in delay | Mode | First token, added: p50, p95 | Whole answer, added: p50, p95 |
| --- | --- | --- | --- |
| none | short | 3, 0 | 2, -1 |
| 30 ms | short | 32, 27 | 32, 22 |
| 30 ms | full | 33, 40 | 33, 40 |

So it finds the 30 ms, and at p95 it is exact to about 10 ms. Broken and cached answers were counted as
errors, and then k6 ends with exit code 99.
