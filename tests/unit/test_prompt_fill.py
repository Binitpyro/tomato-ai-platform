"""A stored prompt on its way into a request, without Postgres and Redis."""

import json

import pytest
from test_gateway_chat import client_for
from test_gateway_fakes import AUTH, HELLO, KEY_ROW, WORKS, FakeAdapter, make_app, make_router

import gateway.main
import gateway.prompts
from common.errors import GatewayError
from common.schemas import PromptRef
from gateway.auth import Caller
from gateway.prompts import START, Prompt, PromptStore, fill

CALLER = Caller(**KEY_ROW)
PHONE = "98765 43210"


def prompt(template: str = "Help {{name}}.", variables: dict | None = None, **changes) -> Prompt:
    facts = {"prompt_id": 9, "name": "helper", "version": 3, "default_model": None}
    return Prompt(template=template, variables=variables or {}, **{**facts, **changes})


class PromptDb:
    """Answers every question with the same row, and counts the questions."""

    def __init__(self, found: Prompt | None) -> None:
        self.found = found
        self.questions: list[tuple] = []
        self.during_query = lambda: None

    async def fetchrow(self, _sql: str, *values):
        self.questions.append(values)
        found = self.found
        self.during_query()
        if isinstance(found, Exception):
            raise found
        return found and vars(found)


# ---------------------------------------------------------------- filling in


def refused(template: str, schema: dict, values: dict) -> str:
    with pytest.raises(GatewayError) as caught:
        fill(prompt(template, schema), values)
    assert caught.value.code == "invalid_request"
    return caught.value.message


def test_variables_are_filled_in():
    values = {"name": "Asha", "order": {"id": "TMT-1", "note": "₹5"}, "n": 2, "ok": True}
    text = fill(prompt("{{name}} {{ order }} {{n}} {{ok}} {{name}}"), values)
    assert text == 'Asha {"id": "TMT-1", "note": "₹5"} 2 true Asha'


@pytest.mark.parametrize(
    "value",
    [
        "{{other}}",
        "{{ value }}",
        "{{ 7 * 7 }}",
        "{% for x in y %}",
        "{{ x.__class__ }}",
        r"\1",
    ],
)
def test_a_value_with_template_code_stays_as_it_is(value):
    template = "Say {{value}} and {{other}}, {{ 7 * 7 }}, {% raw %}"
    filled = fill(prompt(template), {"value": value, "other": "secret"})
    assert filled == f"Say {value} and secret, {{{{ 7 * 7 }}}}, {{% raw %}}"


def test_variables_that_do_not_fit_are_named_but_not_quoted():
    schema = {
        "properties": {"age": {"type": "integer"}, "city": {"enum": ["Pune"]}, "extra": {}},
        "required": ["age", "city"],
        "additionalProperties": False,
    }
    values = {"age": "private-1", "city": "private-2", "typo": "private-3"}
    message = refused("{{name}} {{age}} {{city}}", schema, values)
    assert message == "prompt.variables: missing: name; unknown: typo; wrong: age, city"


def test_a_variable_that_only_the_schema_knows_is_optional():
    schema = {"properties": {"note": {"type": "string"}}}
    assert fill(prompt("Hi", schema), {}) == fill(prompt("Hi", schema), {"note": "x"}) == "Hi"
    assert "missing: note" in refused("Hi", schema | {"required": ["note"]}, {})


def test_a_rule_for_all_variables_together_counts_too():
    schema = {"properties": {"a": {}, "b": {}}, "anyOf": [{"required": ["a"]}, {"required": ["b"]}]}
    assert "wrong: the combination" in refused("Hi", schema, {})


def test_the_name_of_an_unknown_variable_may_be_personal():
    assert PHONE not in refused("Hi", {}, {PHONE: 1})


def test_a_slow_pattern_in_the_schema_cannot_stop_the_gateway():
    schema = {"properties": {"a": {"type": "string", "pattern": "^(a+)+$"}}}
    assert "wrong: a" in refused("{{a}}", schema, {"a": "a" * 40 + "!"})


# ---------------------------------------------------------------- the store


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(gateway.prompts.time, "monotonic", lambda: now[0])
    return now


async def test_a_prompt_is_remembered_for_30_seconds(clock):
    db = PromptDb(prompt())
    store = PromptStore(db)
    for later, asked in ((0, 1), (29, 1), (1, 2)):
        clock[0] += later
        assert (await store.get(CALLER, PromptRef(id="helper"))).version == 3
        assert len(db.questions) == asked


async def test_after_a_change_postgres_is_asked_again(clock):
    db = PromptDb(prompt())
    store = PromptStore(db)
    await store.get(CALLER, PromptRef(id="helper"))
    clock[0] += 1
    store.forget()
    clock[0] += 1
    db.found = prompt(version=4)
    assert (await store.get(CALLER, PromptRef(id="helper"))).version == 4


async def test_an_answer_that_a_change_has_overtaken_is_not_remembered(clock):
    """The query read the old label, and the message came before its answer."""
    db = PromptDb(prompt())
    store = PromptStore(db)

    def promoted() -> None:
        clock[0] += 0.1
        store.forget()
        clock[0] += 0.1  # and only now the answer arrives
        db.found, db.during_query = prompt(version=4), lambda: None

    db.during_query = promoted
    assert (await store.get(CALLER, PromptRef(id="helper"))).version == 3
    assert (await store.get(CALLER, PromptRef(id="helper"))).version == 4


async def test_a_known_prompt_works_on_while_postgres_is_away(clock):
    db = PromptDb(prompt())
    store = PromptStore(db)
    await store.get(CALLER, PromptRef(id="helper"))
    db.found = ConnectionRefusedError()
    clock[0] += 1
    store.forget()  # also when Redis comes back in the middle of it
    clock[0] += 1
    assert (await store.get(CALLER, PromptRef(id="helper"))).version == 3
    with pytest.raises(OSError):
        await store.get(CALLER, PromptRef(id="another"))


async def test_teams_versions_and_labels_do_not_mix():
    db = PromptDb(prompt())
    store = PromptStore(db)
    other_team = Caller(**KEY_ROW | {"team_id": 4})
    for caller, ref in (
        (CALLER, PromptRef(id="p")),
        (other_team, PromptRef(id="p")),
        (CALLER, PromptRef(id="p", version=1)),
        (CALLER, PromptRef(id="p", label="staging")),
    ):
        for _ in range(2):
            await store.get(caller, ref)
    assert [question[2:] for question in db.questions] == [
        ("p", None, "production"),
        ("p", None, "production"),
        ("p", "1", None),
        ("p", None, "staging"),
    ]


async def test_only_evals_may_name_a_prompt_of_another_team():
    db = PromptDb(prompt())
    evals = Caller(**KEY_ROW | {"kind": "eval"})
    await PromptStore(db).get(evals, PromptRef(id="shop/bot/helper"))
    await PromptStore(db).get(CALLER, PromptRef(id="shop/bot/helper"))
    assert [question[1:3] for question in db.questions] == [
        ("shop/bot", "helper"),
        (None, "shop/bot/helper"),
    ]


async def test_the_memory_does_not_grow_for_ever(monkeypatch):
    monkeypatch.setattr(gateway.prompts, "CACHE_MAX_PROMPTS", 3)
    store = PromptStore(PromptDb(prompt()))
    for number in range(1, 10):
        await store.get(CALLER, PromptRef(id="p", version=number))
    assert len(store._cache) <= 3


# ---------------------------------------------------------------- the whole request


async def ask(found, headers=None, **body):
    """One request to a gateway that knows this prompt. Returns the answer, what the provider got,
    and the trace."""
    traces: list = []
    adapter = FakeAdapter("groq", *WORKS)
    app = make_app(make_router(adapter, FakeAdapter("gemini", *WORKS)))
    app.state.prompts = PromptStore(PromptDb(found))
    emit, gateway.main.emit = gateway.main.emit, traces.append
    try:
        async with client_for(app) as client:
            response = await client.post(
                "/v1/chat/completions", content=json.dumps(body), headers=AUTH | (headers or {})
            )
    finally:
        gateway.main.emit = emit
    sent = [(m.role, m.text) for request in adapter.requests for m in request.messages]
    return response, sent, traces[0]


async def test_the_prompt_comes_before_the_messages():
    ref = {"id": "helper", "variables": {"name": "Asha"}}
    messages = [{"role": "system", "content": "Be brief."}, *HELLO]
    response, sent, trace = await ask(prompt(), prompt=ref, messages=messages, model="groq/one")
    assert response.status_code == 200
    assert sent == [("system", "Help Asha."), ("system", "Be brief."), ("user", "hi")]
    assert trace.prompt_version == "helper@3"


@pytest.mark.parametrize("body", [{}, {"messages": []}, {"messages": None}])
async def test_without_messages_the_model_is_told_to_start(body):
    ref = {"id": "helper", "variables": {"name": "Asha"}}
    _, sent, _ = await ask(prompt(), prompt=ref, model="groq/one", **body)
    assert sent == [("system", "Help Asha."), ("user", START)]


async def test_the_header_names_a_prompt():
    header = {"X-Tomato-Prompt": " helper "}
    response, sent, _ = await ask(prompt("Be kind."), header, model="groq/one", messages=HELLO)
    assert response.status_code == 200
    assert sent == [("system", "Be kind."), ("user", "hi")]
    response, sent, _ = await ask(prompt("Be kind."), header, model="groq/one")
    assert sent == [("system", "Be kind."), ("user", START)]
    # The body can say more, so it wins.
    ref = {"id": "helper", "variables": {"name": "Asha"}}
    _, sent, _ = await ask(prompt(), {"X-Tomato-Prompt": "other"}, prompt=ref, model="groq/one")
    assert sent[0] == ("system", "Help Asha.")


async def test_a_broken_body_is_a_400_with_the_header_too():
    app = make_app(make_router(FakeAdapter("groq")))
    headers = AUTH | {"X-Tomato-Prompt": "helper"}
    async with client_for(app) as client:
        for content in ("{broken", "[]", '{"messages": [{"role": "robot"}]}', "[" * 5000):
            url = "/v1/chat/completions"
            response = await client.post(url, content=content, headers=headers)
            assert response.status_code == 400, content[:20]


async def test_personal_data_in_a_variable_never_leaves_us():
    found = prompt("Call {{who}}.")
    ref = {"id": "helper", "variables": {"who": {"name": "Asha", "phone": PHONE}}}
    _, sent, trace = await ask(found, prompt=ref, model="groq/one")
    assert sent[0] == ("system", 'Call {"name": "Asha", "phone": "[PHONE_1]"}.')
    assert PHONE not in trace.to_json()


async def test_nothing_after_this_step_can_read_the_variables():
    from starlette.datastructures import Headers

    from common.schemas import ChatRequest
    from common.trace import new_trace
    from gateway.router import Call

    req = ChatRequest(prompt=PromptRef(id="helper", variables={"name": PHONE}))
    call = Call(req, CALLER, Headers(), new_trace())
    await gateway.prompts.use_prompt(PromptStore(PromptDb(prompt())), call)
    assert call.req.prompt is None
    assert call.prompt_id == 9


@pytest.mark.parametrize(
    ("asked", "answered"),
    [
        ({}, "gemini/one"),
        ({"model": "auto"}, "gemini/one"),
        ({"model": "AUTO"}, "gemini/one"),
        ({"model": "groq/one"}, "groq/one"),
    ],
)
async def test_the_default_model_counts_when_the_caller_names_none(asked, answered):
    found = prompt("Hi", default_model="gemini/one")
    response, _, trace = await ask(found, prompt={"id": "helper"}, messages=HELLO, **asked)
    assert response.json()["model"] == answered
    assert trace.requested_model == asked.get("model", "auto")


async def test_what_is_wrong_with_a_prompt_is_said_in_openai_shape():
    response, sent, trace = await ask(None, prompt={"id": "nobody", "variables": {"a": PHONE}})
    assert (response.status_code, response.json()["error"]["code"]) == (404, "not_found")
    assert (sent, trace.status, trace.http_status) == ([], "error", 404)

    response, _, trace = await ask(prompt(), prompt={"id": "helper", "variables": {"x": PHONE}})
    assert response.status_code == 400
    message = "prompt.variables: missing: name; unknown: x"
    assert response.json()["error"]["message"] == message
    assert trace.prompt_version == "helper@3"

    both = {"id": "helper", "version": 1, "label": "staging"}
    response, _, _ = await ask(prompt(), prompt=both)
    assert response.status_code == 400
