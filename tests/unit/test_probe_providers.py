"""Tests for the provider probe. Every provider here is fake; nothing leaves this machine."""

import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest
import respx

from common.config import Settings
from scripts import probe_providers as probe

# Some tests check that a route was never called, which respx treats as a mistake by default.
pytestmark = pytest.mark.respx(assert_all_called=False)

KEY = "gsk_fake_key_0123456789"
BASE = "https://groq.test/openai/v1"
MODEL = "openai/gpt-oss-20b"
OWN_ID = "fc_" + "a1b2c3d4" * 3
USAGE = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}


def chunk(delta: dict | None = None, finish: str | None = None, **top: object) -> str:
    choice = {"index": 0, "delta": delta or {}, "finish_reason": finish}
    return json.dumps({"choices": [choice], **top})


def timed(*payloads: str) -> list[tuple[float, str]]:
    """Give the n-th payload a time of n/10 seconds."""
    return [(number / 10, payload) for number, payload in enumerate(payloads, start=1)]


def tool_delta(arguments: str, **fields: object) -> dict:
    return {"function": {"arguments": arguments}, **fields}


# --- Usage in streams ---


def test_usage_in_a_final_chunk_with_empty_choices():
    final = json.dumps({"choices": [], "usage": USAGE})
    result = probe.summarise_stream(
        timed(
            chunk({"role": "assistant", "content": ""}),
            chunk({"content": "1 2"}),
            chunk(finish="stop"),
            final,
            "[DONE]",
        )
    )
    assert result["usage"] == USAGE
    assert (result["usage_in_chunks"], result["chunks"]) == ([4], 4)
    assert result["usage_choices_empty"] is True
    assert result["usage_adds_up"] is True
    assert result["ends_with_done"] is True
    # The first chunk has only an empty string, so it is not the first content.
    assert result["first_content_s"] == 0.2
    assert (result["text"], result["finish_reason"], result["error"]) == ("1 2", "stop", None)


def test_usage_missing_and_no_done():
    result = probe.summarise_stream(timed(chunk({"content": "hi"}, "stop")))
    assert result["usage"] is None
    assert result["usage_in_chunks"] == []
    assert result["usage_choices_empty"] is None
    assert result["usage_adds_up"] is None
    assert result["ends_with_done"] is False


def test_usage_repeated_next_to_content_and_hiding_reasoning_tokens():
    last = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 40}
    result = probe.summarise_stream(
        timed(chunk({"content": "a"}, usage=USAGE), chunk({"content": "b"}, "stop", usage=last))
    )
    assert result["usage"] == last
    assert result["usage_in_chunks"] == [1, 2]
    assert result["usage_choices_empty"] is False
    assert result["usage_adds_up"] is False


def test_error_inside_a_stream_that_started_with_200():
    broken = chunk({"content": ""}, "error", error={"code": 429, "message": "slow down"})
    result = probe.summarise_stream(timed(chunk({"reasoning": "hm"}), broken))
    assert "slow down" in result["error"]
    assert result["extra_delta_fields"] == ["reasoning"]


# --- Tool-call deltas ---


def test_split_tool_arguments():
    result = probe.summarise_tool_calls(
        [
            {
                "index": 0,
                "id": OWN_ID,
                "type": "function",
                "function": {"name": "get_order_status", "arguments": ""},
            },
            tool_delta('{"order_id":', index=0),
            tool_delta(' "TMT-1"}', index=0),
        ]
    )
    assert result["arguments"] == "split"
    assert (result["with_index"], result["with_id"], result["with_type"]) == (3, 1, 1)
    assert result["id_formats"] == ["fc_ + 24 hex"]
    assert result["calls"] == [
        {
            "id": OWN_ID,
            "type": "function",
            "function": {"name": "get_order_status", "arguments": '{"order_id": "TMT-1"}'},
        }
    ]


def test_whole_tool_arguments_with_a_gemini_signature():
    signature = {"google": {"thought_signature": "c2lnbmF0dXJl"}}
    result = probe.summarise_tool_calls(
        [
            {
                "index": 0,
                "id": "x9",
                "type": "function",
                "function": {"name": "f", "arguments": "{}"},
                "extra_content": signature,
            }
        ]
    )
    assert result["arguments"] == "whole"
    assert result["extra_fields"] == ["extra_content.google.thought_signature"]
    # The value itself is kept, because the next turn has to send it back.
    assert result["calls"][0]["extra_content"] == signature


def test_missing_index_starts_a_new_call_at_each_new_id():
    result = probe.summarise_tool_calls(
        [
            {"id": "a", "function": {"name": "one", "arguments": "{"}},
            tool_delta("}"),
            {"id": "b", "function": {"name": "two", "arguments": "{}"}},
        ]
    )
    assert result["with_index"] == 0
    assert [(c["id"], c["function"]["arguments"]) for c in result["calls"]] == [
        ("a", "{}"),
        ("b", "{}"),
    ]


def test_missing_index_and_id_starts_a_new_call_at_each_name():
    whole = [{"id": "", "function": {"name": name, "arguments": "{}"}} for name in ("one", "two")]
    result = probe.summarise_tool_calls(whole)
    assert [call["function"]["name"] for call in result["calls"]] == ["one", "two"]
    assert result["id_formats"] == ["no id"]


@pytest.mark.parametrize(
    ("call_id", "shape"),
    [
        ("call_" + "0f" * 12, "call_ + 24 hex"),
        ("chatcmpl-tool-" + "0f" * 16, "chatcmpl-tool- + 32 hex"),
        ("yW3kZ9qLm", "9 alnum"),
        ("functions.get_order_status:0", "28 mixed"),
        (None, "no id"),
    ],
)
def test_id_format(call_id, shape):
    assert probe.id_format(call_id) == shape


def test_foreign_id_replaces_the_id_and_nothing_else():
    own = {"id": OWN_ID, "type": "function", "function": {"name": "f"}, "extra_content": {"a": 1}}
    _, assistant, tool = probe.foreign_id_messages(own, "call_new")
    assert assistant["tool_calls"] == [{**own, "id": "call_new"}]
    assert tool["tool_call_id"] == "call_new"


# --- Small helpers ---


@pytest.mark.parametrize(
    ("headers", "body", "seconds"),
    [
        ({"retry-after": "7"}, "", 7),
        ({"retry-after": "Tue, 22 Dec 2026 10:00:30 GMT"}, "", 30),
        ({}, '{"error": {"details": [{"retryDelay": "34.5s"}]}}', 34.5),
        ({}, "no hint", probe.DEFAULT_RETRY_WAIT_S),
    ],
)
def test_retry_wait(headers, body, seconds):
    now = datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)
    assert probe.retry_wait(headers, body, now) == seconds


def test_sse_data_ignores_comments_and_accepts_a_missing_space():
    lines = (": OPENROUTER PROCESSING", "", "event: x", "data: {}", "data:[DONE]")
    assert [probe.sse_data(line) for line in lines] == [None, None, None, "{}", "[DONE]"]


def test_schema_problem():
    assert probe.schema_problem('{"order_id": "TMT-1", "shipped": true}') is None
    assert "not JSON" in probe.schema_problem("Your order has shipped.")
    assert "shipped" in probe.schema_problem('{"order_id": "TMT-1"}')


def test_redact_removes_keys_and_bearer_tokens_and_keeps_json_valid():
    text = json.dumps({"error": f'bad key {KEY}, header "Bearer other-token"\n'})
    cleaned = probe.redact(text, [KEY, ""])
    assert KEY not in cleaned
    assert "other-token" not in cleaned
    message = json.loads(cleaned)["error"]
    assert message == 'bad key [redacted], header "Bearer [redacted]"\n'


# --- Against a fake provider ---


def sse(*payloads: str) -> httpx.Response:
    text = ": keep-alive\n\n" + "".join(f"data: {payload}\n\n" for payload in payloads)
    return httpx.Response(200, text=text, headers={"x-ratelimit-limit-requests": "100"})


def answer(content: str) -> httpx.Response:
    message = {"role": "assistant", "content": content}
    choice = {"index": 0, "message": message, "finish_reason": "stop"}
    return httpx.Response(200, json={"choices": [choice], "usage": USAGE})


class FakeProvider:
    """Answers all five tests well. A test queues other replies to change one behaviour."""

    def __init__(self, router: respx.Router, base: str, models: list[str]) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.queued: dict[str, list[httpx.Response]] = {}
        listing = {"data": [{"id": model} for model in models]}
        self.models = router.get(f"{base}/models").respond(json=listing)
        self.chat = router.post(f"{base}/chat/completions").mock(side_effect=self.reply)

    @property
    def tests_seen(self) -> list[str]:
        return [test for test, _ in self.calls]

    def reply(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if "response_format" in body:
            test = "schema"
        elif body["messages"][-1]["role"] == "tool":
            test = "foreign_id"
        elif "tools" in body:
            test = "tools"
        else:
            test = "stream" if body.get("stream") else "plain"
        self.calls.append((test, body))
        if self.queued.get(test):
            return self.queued[test].pop(0)
        return self.good_reply(test)

    def good_reply(self, test: str) -> httpx.Response:
        usage = json.dumps({"choices": [], "usage": USAGE})
        if test == "stream":
            return sse(chunk({"content": "1 2 3"}), chunk(finish="stop"), usage, "[DONE]")
        if test == "tools":
            function = {"name": "get_order_status", "arguments": '{"order_id": "TMT-104233"}'}
            call = {"index": 0, "id": OWN_ID, "type": "function", "function": function}
            return sse(chunk({"tool_calls": [call]}), chunk(finish="tool_calls"), usage, "[DONE]")
        return answer('{"order_id": "TMT-104233", "shipped": true}' if test == "schema" else "ok")


def too_many(**headers: str) -> httpx.Response:
    return httpx.Response(429, json={"error": {"message": "slow down"}}, headers=headers)


@pytest.fixture
def settings():
    """Only Groq has a key."""
    return Settings(groq_api_key=KEY, groq_base_url=BASE)


@pytest.fixture
def groq(respx_mock):
    return FakeProvider(respx_mock, BASE, [MODEL])


@pytest.fixture
def slept(monkeypatch):
    """Replace the wait after a 429 with a list of the seconds it would have waited."""
    seconds: list[float] = []

    async def fake_sleep(delay: float) -> None:
        seconds.append(delay)

    monkeypatch.setattr(probe.asyncio, "sleep", fake_sleep)
    return seconds


async def probe_groq(settings: Settings, wanted: list[str] | None = None) -> dict:
    return await probe.probe_provider(settings, "groq", wanted or [MODEL], list_only=False)


async def test_a_healthy_model_takes_five_calls(settings, groq):
    result = await probe_groq(settings)
    model = result["models"][0]
    assert groq.tests_seen == ["plain", "stream", "tools", "foreign_id", "schema"]
    assert model["chat_calls"] == 5
    assert all(test["error"] is None for test in model["tests"].values())
    assert model["tests"]["schema"]["schema_problem"] is None
    assert model["tests"]["stream"]["limits"] == {"x-ratelimit-limit-requests": "100"}
    # The candidate's own body fields are sent with every call.
    assert all(body["reasoning_effort"] == "low" for _, body in groq.calls)
    row = probe.table_row("groq", model)
    assert row[2:6] == ["ok", "3 of 3", "yes", "yes"]
    assert row[7:] == [
        "yes",
        "1/1/1 of 1",
        "whole",
        "fc_ + 24 hex",
        "tool_calls",
        "accepted",
        "valid",
    ]


async def test_a_rejected_foreign_id_keeps_the_error_text(settings, groq):
    groq.queued["foreign_id"] = [httpx.Response(400, json={"error": "unknown tool_call_id"})]
    model = (await probe_groq(settings))["models"][0]
    _, body = groq.calls[3]
    sent_id = body["messages"][1]["tool_calls"][0]["id"]
    assert probe.id_format(sent_id) == "call_ + 24 hex"
    assert body["messages"][2]["tool_call_id"] == sent_id
    assert "unknown tool_call_id" in model["tests"]["foreign_id"]["error"]
    assert "REJECTED" in probe.table_row("groq", model)
    # The rejection does not stop the last test.
    assert model["tests"]["schema"]["error"] is None


async def test_a_model_that_ignores_the_tool_and_the_schema(settings, groq):
    groq.queued["tools"] = [sse(chunk({"content": "No idea."}, "stop"), "[DONE]")]
    groq.queued["schema"] = [answer("It has shipped.")]
    model = (await probe_groq(settings))["models"][0]
    row = probe.table_row("groq", model)
    assert "NO CALL" in row
    assert "INVALID" in row
    assert any("handmade" in note for note in probe.model_notes(model))


async def test_429_waits_for_retry_after_and_retries_once(settings, groq, slept):
    groq.queued["stream"] = [too_many(**{"Retry-After": "3"})]
    model = (await probe_groq(settings))["models"][0]
    assert slept == [3]
    assert model["chat_calls"] == 6
    assert model["tests"]["stream"]["error"] is None
    hit = model["rate_limited"][0]
    assert (hit["test"], hit["wait_s"], hit["retried"]) == ("stream", 3, True)
    assert hit["headers"] == {"retry-after": "3"}
    assert "slow down" in hit["body"]


async def test_a_second_429_ends_the_model(settings, groq, slept):
    groq.queued["plain"] = [too_many(**{"Retry-After": "1"})]
    groq.queued["tools"] = [too_many(**{"Retry-After": "1"})]
    model = (await probe_groq(settings))["models"][0]
    assert slept == [1]
    assert groq.tests_seen == ["plain", "plain", "stream", "tools"]
    assert [hit["retried"] for hit in model["rate_limited"]] == [True, False]
    # "tools" shows the 429; the two tests after it were never sent.
    row = probe.table_row("groq", model)
    assert row[8] == "429"
    assert row[-2:] == ["-", "-"]


async def test_a_long_retry_after_is_not_waited_for(settings, groq, slept):
    groq.queued["plain"] = [too_many(**{"Retry-After": "3600"})]
    model = (await probe_groq(settings))["models"][0]
    assert slept == []
    assert model["chat_calls"] == 1


async def test_a_hanging_model_is_cut_off(settings, groq, monkeypatch):
    async def hang(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return answer("too late")

    monkeypatch.setattr(probe, "CALL_TIMEOUT_S", 0.05)
    groq.chat.mock(side_effect=hang)
    model = (await probe_groq(settings))["models"][0]
    assert model["tests"]["plain"]["error"] == "no complete reply within 0.05s"
    assert model["chat_calls"] == 1


async def test_no_key_means_no_calls(respx_mock):
    fake = FakeProvider(respx_mock, BASE, [MODEL])
    result = await probe_groq(Settings(groq_base_url=BASE))
    assert result["error"] == "no key"
    assert not fake.models.called
    assert not fake.chat.called


async def test_one_failing_provider_and_model_do_not_stop_the_others(respx_mock):
    settings = Settings(
        groq_api_key=KEY,
        groq_base_url=BASE,
        gemini_api_key="gemini-fake-key",
        gemini_base_url="https://gemini.test/v1beta/openai",
    )
    groq = FakeProvider(respx_mock, BASE, ["broken", MODEL])
    groq.queued["plain"] = [httpx.Response(200, json={"choices": ["not an object"]})]
    respx_mock.get("https://gemini.test/v1beta/openai/models").mock(
        side_effect=httpx.ConnectError("no route")
    )
    results = await probe.probe_all(settings, ["groq", "gemini"], ["broken", MODEL], False)
    assert "ConnectError" in results["gemini"]["error"]
    broken, healthy = results["groq"]["models"]
    assert "AttributeError" in broken["error"]
    assert healthy["error"] is None
    assert len(healthy["tests"]) == 5


# --- The whole command ---


@pytest.fixture
def run_main(monkeypatch, tmp_path, capsys, settings):
    """Run the command with fake settings; return the printed text and the saved files."""
    monkeypatch.setattr(probe, "get_settings", lambda: settings)
    monkeypatch.setattr(probe, "OUT_DIR", tmp_path / "probe")

    def run(*args: str) -> tuple[str, list[str]]:
        probe.main(list(args))
        output = capsys.readouterr()
        saved = [path.read_text("utf-8") for path in (tmp_path / "probe").glob("*.json")]
        return output.out + output.err, saved

    return run


def test_main_prints_the_table_and_saves_the_detail(run_main, groq):
    text, [saved] = run_main()
    assert "FOREIGN ID" in text
    assert "3 of 3" in text
    assert "gemini: no key" in text
    # The fake lists only one of Groq's default candidates.
    assert "skipped qwen/qwen3.8-27b, because /models does not list it" in text
    detail = json.loads(saved)["providers"]["groq"]["models"][0]
    assert detail["model"] == MODEL
    assert detail["tests"]["stream"]["raw"][-1] == "[DONE]"


def test_list_makes_no_chat_calls_and_saves_nothing(run_main, groq):
    text, saved = run_main("--list", "--provider", "groq")
    assert text == f"groq: 1 models\n  {MODEL}\n"
    assert saved == []
    assert not groq.chat.called


@pytest.mark.parametrize("failing", ["models", "plain", "foreign_id"])
def test_an_echoed_key_is_never_printed_or_saved(run_main, groq, failing):
    # The terminal text is cut at 300 characters. These lengths put that cut inside the key, for
    # the /models error (218) and for the chat errors (241), where a late redaction would miss it.
    for padding in (0, 218, 241):
        message = f"{'x' * padding} invalid key {KEY}; Authorization: Bearer {KEY}"
        echo = {"error": {"message": message}}
        reply = httpx.Response(401, json=echo, headers={"x-ratelimit-key": KEY})
        if failing == "models":
            groq.models.mock(return_value=reply)
        else:
            groq.queued[failing] = [reply]
        text, saved = run_main("--provider", "groq", "--model", MODEL)
        everything = text + "".join(saved)
        assert "401" in text
        assert "[redacted]" in everything
        assert KEY[:12] not in everything
