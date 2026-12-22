"""Personal data is found in every spelling, and the caller gets exactly their own values back."""

import json
import time

import pytest

from common.pii import PrivateData, StreamRestorer, redact

FOUND = {
    "9876543210": "PHONE",
    "+91 98765 43210": "PHONE",
    "+919876543210": "PHONE",
    "919876543210": "PHONE",
    "0091-98765-43210": "PHONE",
    "09876543210": "PHONE",
    "98765-43210": "PHONE",
    "987 654 3210": "PHONE",
    "9876.543.210": "PHONE",
    "९८७६५४३२१०": "PHONE",
    "priya.sharma+food@mail.example.co.in": "EMAIL",
    "234567890123": "AADHAAR",
    "2345 6789 0123": "AADHAAR",
    "2345-6789-0123": "AADHAAR",
    "२३४५ ६७८९ ०१२३": "AADHAAR",
    "ABCDE1234F": "PAN",
    "abcde1234f": "PAN",
}


@pytest.mark.parametrize(("value", "kind"), FOUND.items())
def test_every_spelling_is_hidden_and_comes_back(value, kind):
    for text in (value, f"It is {value}, ok?", f"मेरा नंबर {value} है", f'{{"x":"{value}"}}'):
        private = PrivateData()
        hidden = private.hide(text)
        assert hidden == text.replace(value, f"[{kind}_1]")
        assert private.found and private.restore(hidden) == text


@pytest.mark.parametrize(
    "text",
    [
        "Order TMT-104233 for ₹482.50 at 19:45 on 22-12-2026",
        "Add 6 7 8 9 1 2 3 4 5 6 for me",
        "1766400000 seconds, 1766400000123 ms, 12345678901234567890",
        "user@localhost, @priya, SELECT * FROM a",
        "phone_1 [PHONE_1] PHONE",
    ],
)
def test_other_numbers_and_words_stay(text):
    private = PrivateData()
    assert private.hide(text) == text == private.restore(text)
    assert not private.found


def test_one_value_has_one_name_across_all_texts_and_spellings():
    private = PrivateData()
    assert private.hide("+91 98765 43210 or 9123456780") == "[PHONE_1] or [PHONE_2]"
    assert private.hide("98765-43210, A@b.in, a@B.in") == "[PHONE_1], [EMAIL_1], [EMAIL_1]"
    assert private.restore("[PHONE_1] [EMAIL_1]") == "+91 98765 43210 A@b.in"


def test_a_model_may_leave_the_brackets_out():
    private = PrivateData()
    private.hide("9876543210")
    assert private.restore("PHONE_1, [PHONE_1](tel:PHONE_1)") == (
        "9876543210, 9876543210(tel:9876543210)"
    )
    # A name we never gave, and the name of a field.
    assert (
        private.restore('[PHONE_2] {"phone_1": 1} PHONE_12') == '[PHONE_2] {"phone_1": 1} PHONE_12'
    )


def test_tool_arguments_stay_json():
    private = PrivateData()
    text = '{"phone": 9876543210, "ids": [5, true, null], "note": "PAN \\"ABCDE1234F\\""}'
    hidden = private.hide_json(text)
    assert json.loads(hidden) == {
        "phone": "[PHONE_1]",
        "ids": [5, True, None],
        "note": 'PAN "[PAN_1]"',
    }
    assert json.loads(private.restore(hidden))["phone"] == "9876543210"
    assert private.hide_json('{"phone": "9876543210') == '{"phone": "[PHONE_1]'


def test_a_stream_can_be_cut_anywhere():
    private = PrivateData()
    private.hide("9876543210 a@b.in")
    answer = "Hi [Priya]: [PHONE_1], EMAIL_1 or A[0] PAN. [EMAIL_1]"
    expected = "Hi [Priya]: 9876543210, a@b.in or A[0] PAN. a@b.in"
    for size in range(1, len(answer) + 1):
        restorer = StreamRestorer(private)
        pieces = [answer[i : i + size] for i in range(0, len(answer), size)]
        received = [restorer.feed(piece) for piece in pieces]
        assert "".join([*received, restorer.flush()]) == expected, size
        assert not any("PHONE" in piece or "EMAIL" in piece for piece in received)


def test_a_stream_holds_back_only_what_may_be_a_placeholder():
    private = PrivateData()
    private.hide("9876543210")
    restorer = StreamRestorer(private)
    assert restorer.feed("Your number is ") == "Your number is "
    assert restorer.feed("[PHO") == ""
    assert restorer.feed("TO]") == "[PHOTO]"
    assert StreamRestorer(PrivateData()).feed("[PHO") == "[PHO"  # nothing was hidden


@pytest.mark.parametrize(
    "piece", ["a", "a.", "a@", "a@a.", "9", "9 ", "98765 ", "ABCDE1234", "[PHONE_", "@", "-"]
)
def test_two_megabytes_never_take_long(piece):
    text = piece * (2_000_000 // len(piece))
    started = time.perf_counter()
    private = PrivateData()
    private.restore(private.hide(text))
    assert time.perf_counter() - started < 2


def test_redact_is_for_logs():
    assert redact("call 9876543210") == "call [PHONE_1]"
