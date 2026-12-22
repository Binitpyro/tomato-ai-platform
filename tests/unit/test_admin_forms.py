"""Reading a form, the rules for its values, and the headers of every admin page."""

import logging
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from fastapi import Request
from pydantic import ValidationError

from common.errors import GatewayError
from common.pricing import ModelInfo
from control.forms import log_change, problems_in, read_form
from control.main import app
from control.teams import NewRoute, NewTeam, TeamChange, as_settings, as_typed, warning_of


def request_with(body: bytes) -> Request:
    async def receive() -> dict:
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({"type": "http", "method": "POST", "headers": []}, receive)


async def test_a_form_is_read_as_the_browser_sent_it():
    body = b"name=a%26b+%3Cb%3E&empty=&models=x&models=y&text=one%0D%0Atwo&bad=%FF&%00=%00"
    form = await read_form(request_with(body))
    assert form == {
        "name": ["a&b <b>"],
        "empty": [""],
        "models": ["x", "y"],
        "text": ["one\ntwo"],
        "bad": ["\ufffd"],
        "\0": ["\0"],
    }
    assert await read_form(request_with(b'{"name": 1}')) == {'{"name": 1}': [""]}
    assert await read_form(request_with(b"")) == {}


async def test_a_form_with_thousands_of_fields_is_refused():
    with pytest.raises(GatewayError, match="too many"):
        await read_form(request_with(b"a=1&" * 5000))


@pytest.mark.parametrize(
    ("field", "value", "words"),
    [
        ("budget_inr_month", "-1", "0 or more"),
        ("budget_inr_month", "1e999999999", "99999999.999999 or less"),
        ("budget_inr_month", "0.1234567", "6 digits"),
        ("budget_inr_month", "NaN", "normal number"),
        ("budget_inr_month", "Infinity", "normal number"),
        ("budget_inr_month", "1,000", "a number, such as"),
        ("budget_inr_month", True, "Decimal"),
        ("budget_tokens_month", "9" * 5000, "too large"),
        ("budget_tokens_month", 10**15 + 1, "or less"),
        ("budget_tokens_month", "1.5", "whole number"),
        ("cache_threshold", "nan", "normal number"),
        ("cache_threshold", "1.01", "1.0 or less"),
        ("cache_ttl_s", "-1", "0 or more"),
        ("cache_ttl_s", 30 * 24 * 3600 + 1, "2592000 or less"),
        ("cache_enabled", None, "boolean"),
        ("routing_policy", "dearest", "cheapest"),
        ("blocked_topics", [str(n) for n in range(101)], "At most 100"),
        ("blocked_topics", ["x" * 201], "200 characters"),
        ("name", " \0\n ", "1 to 100"),
        ("name", "x" * 101, "1 to 100"),
        ("rpm", "-1", "0 or more"),
        ("rpm", 2**31, "2147483647 or less"),
        ("rpm", "", "whole number"),
        ("budget", 5, "not permitted"),  # a typing error must not look like a change
    ],
)
def test_a_wrong_value_is_named_in_words(field, value, words):
    with pytest.raises(ValidationError) as caught:
        NewTeam.model_validate({"name": "shop", field: value})
    problems = problems_in(caught.value)
    assert list(problems) == [field]
    assert words in problems[field]


def test_a_message_with_brackets_is_shown_as_it_is():
    """str.format() would look for a field with this name."""

    class Error:
        def errors(self):
            return [{"loc": (), "type": "value_error", "msg": "Value error, no {name}"}]

    assert problems_in(Error()) == {"": "no {name}"}


def test_values_are_cleaned():
    new = NewTeam(
        name=" a\n b\0 \ud800",
        budget_inr_month=0.1,
        cache_threshold="0.951234",
        blocked_topics=["politics", " politics ", "", "two\nlines", "\0"],
    )
    assert (new.name, new.budget_inr_month, new.cache_threshold) == ("a b", Decimal("0.1"), 0.9512)
    assert new.blocked_topics == ["politics", "two lines"]


@pytest.mark.parametrize("name", ["", "auto", "a b", "-a", "a/b", "é", "a\n", "x" * 101])
def test_a_route_needs_a_name_that_fits_into_a_header(name):
    with pytest.raises(ValidationError):
        NewRoute(name=name)


def test_an_empty_budget_means_no_limit_and_a_missing_one_means_no_change():
    form = {"budget_inr_month": [" "], "blocked_topics": ["a\n\nb"], "version": ["1"], "x": ["y"]}
    sent = as_settings(form)
    assert sent == {"budget_inr_month": None, "blocked_topics": ["a", "", "b"]}
    new = TeamChange.model_validate(sent | {"version": "1"})
    assert new.model_dump(exclude_unset=True, exclude={"version"}) == {
        "budget_inr_month": None,
        "blocked_topics": ["a", "b"],
    }


def test_a_form_that_is_sent_back_unchanged_changes_nothing():
    settings = NewTeam(
        name="x",
        budget_inr_month=Decimal("1200.500000"),
        budget_tokens_month=0,
        blocked_topics=["a", "b"],
        cache_enabled=False,
    ).model_dump()
    typed = as_typed(settings)
    assert typed["budget_inr_month"] == "1200.5"
    assert as_typed(settings | {"budget_inr_month": Decimal("1000.000000")})[
        "budget_inr_month"
    ] == ("1000")
    again = TeamChange(version="1", **as_settings({name: [text] for name, text in typed.items()}))
    assert again.model_dump(exclude={"version"}) == {name: settings[name] for name in typed}


def test_a_route_that_nobody_can_rescue_gets_a_warning():
    def model(provider: str) -> ModelInfo:
        return ModelInfo("", provider, "", Decimal(1), Decimal(1), 1, True, True, 1)

    catalog = {"g/1": model("groq"), "g/2": model("groq"), "n/1": model("nvidia")}
    assert warning_of([], catalog) is None
    assert warning_of(["g/1", "n/1"], catalog) is None
    assert "Only groq" in warning_of(["g/1", "g/2"], catalog)
    assert "Only groq" in warning_of(["g/1", "gone/1"], catalog)
    assert "every request fails" in warning_of(["gone/1"], catalog)


def test_the_log_says_who_and_what(caplog):
    request = SimpleNamespace(
        headers={},
        client=SimpleNamespace(host="10.0.0.9"),
        app=SimpleNamespace(state=SimpleNamespace(settings=SimpleNamespace(admin_user="asha"))),
    )
    with caplog.at_level(logging.INFO, "control.forms"):
        log_change(request, "team 'shop': rpm 1 -> 2")
    assert caplog.messages == ["asha from 10.0.0.9: team 'shop': rpm 1 -> 2"]


async def test_no_other_website_can_frame_a_page_and_only_static_files_are_kept():
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        missing = await client.get("/no-such-page")
        style = await client.get("/static/style.css")
    for answer in (missing, style):
        assert "frame-ancestors 'none'" in answer.headers["content-security-policy"]
        assert answer.headers["x-content-type-options"] == "nosniff"
    assert missing.headers["cache-control"] == "no-store"
    assert "cache-control" not in style.headers
