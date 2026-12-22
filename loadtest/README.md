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
question is new, so the cache searches and stores each time and never helps. No errors in 2,927 answers through the
gateway:

| Milliseconds | p50 | p95 | p99 |
| --- | ---: | ---: | ---: |
| First token, added | 17 | 32 | 47 |
| Whole answer, added | 19 | 36 | 57 |
| Measured inside the gateway (`overhead_ms` in the traces) | 14 | 27 | 39 |

With the cache switched off, right after it and for one minute, the whole answer took 21 ms more at p95. So a miss costs
about 15 ms here, most of it for the vectors of new answers. They may use a twentieth of a core (`VECTOR_SHARE`).

Before the cache, the same code gave 71 ms until two savings: no second timer for every token, and a shorter way to write a
piece of text. They cut the processor time from 394 to about 340 microseconds a token. Both workers had been close to
their limit, where every hiccup makes requests wait. That probably explains a single run with 494 ms as well.

Expect about 15 ms of difference between two runs of the same code, and keep the computer idle.

The gateway uses about 1.5 processor cores for this. The live server has only two, and slower ones, so expect
more there. Later features also run on every request: repeat the test after each of them.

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
