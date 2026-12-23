"""Personal data is found in every spelling, and the caller gets exactly their own values back."""

import json
import random
import time

import pytest

from common.pii import MAYBE, PERSONAL, PLAIN, PrivateData, StreamRestorer, redact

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
    # What people copy from a web page or a document: other spaces and dashes, and brackets.
    "98765\u00a043210": "PHONE",
    "98765\u200b43210": "PHONE",
    "98765\u201343210": "PHONE",
    "98765  43210": "PHONE",
    "+91 (98765) 43210": "PHONE",
    "(98765) 43210": "PHONE",
    "(987) 654-3210": "PHONE",
    "98 765 43210": "PHONE",
    "98765 432 10": "PHONE",
    "+91 98 76 54 32 10": "PHONE",
    "080 2345 6789": "PHONE",
    "022-23456789": "PHONE",
    "(022) 2345 6789": "PHONE",
    "+1 415 555 0132": "PHONE",
    "+44 20 7946 0958": "PHONE",
    "৯৮৭৬৫৪৩২১০": "PHONE",
    "௯௮௭௬௫௪௩௨௧௦": "PHONE",
    "\uff19\uff18\uff17\uff16\uff15\uff14\uff13\uff12\uff11\uff10": "PHONE",
    "2345\u00a06789\u00a00123": "AADHAAR",
    "2345.6789.0123": "AADHAAR",
    "2345 67890123": "AADHAAR",
    "ABCDE 1234 F": "PAN",
    "ABCDE-1234-F": "PAN",
    "priya%40mail.com": "EMAIL",
    # Where a refund should go.
    "ravi@okhdfcbank": "UPI",
    "priya.sharma-1@paytm": "UPI",
    "4111 1111 1111 1111": "CARD",
    "4111111111111111": "CARD",
    "5555-5555-5555-4444": "CARD",
    "6521 1111 1111 1117": "CARD",
    "3782 822463 10005": "CARD",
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
        "npm install react@latest, actions/checkout@main, a@b, me@bankofindia-app",
        "phone_1 [PHONE_1] PHONE",
        "What is 65000 - 12000, or 65000 \u2212 12000?",
        "about 2000 a month, 650, 700, 8000 or 12.971598, 77.594562",
        "at 18:30+05:30 it is +12 degrees, 1+1 = 2",
        "\u0915\u094d\u200d\u0937 \u2013 5\u00a0kg",
    ],
)
def test_other_numbers_and_words_stay(text):
    private = PrivateData()
    assert private.hide(text) == text == private.restore(text)
    assert not private.found


def test_the_quick_check_never_overlooks_what_the_search_finds():
    chance = random.Random(1)
    characters = "0123456789" * 3 + "+() .-@%abcdeABCDEF\u096f\u00a0"
    finds = 0
    for _ in range(20_000):
        text = list(chance.choice(list(FOUND)))
        for _ in range(chance.randint(0, 3)):
            text.insert(chance.randint(0, len(text)), chance.choice(characters))
        folded = "".join(text).translate(PLAIN)
        if PERSONAL.search(folded):
            finds += 1
            assert MAYBE.search(folded), text
    assert finds > 5_000


def test_one_card_has_one_name_in_every_spelling():
    hidden = PrivateData().hide("4111 1111 1111 1111, 4111-1111-1111-1111 or 4111111111111111")
    assert hidden == "[CARD_1], [CARD_1] or [CARD_1]"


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


@pytest.mark.parametrize(
    "text", ['{"note": "\\ud83d"}', '{"x":1e999}', '{"x": NaN}', '{ "city":"दिल्ली" }', "[1.50]"]
)
def test_tool_arguments_without_personal_data_do_not_change(text):
    assert PrivateData().hide_json(text) == text


def test_tool_arguments_can_always_be_sent():
    """Half an emoji cannot be encoded, and 1e999 becomes a word that JSON does not have."""
    for rest in ('"\\ud83d"', "1e999"):
        hidden = PrivateData().hide_json(f'{{"to": "9876543210", "x": {rest}}}')
        assert hidden.encode() and rest in hidden and "[PHONE_1]" in hidden
    assert PrivateData().hide_json('["दिल्ली 9876543210"]') == '["दिल्ली [PHONE_1]"]'


def test_a_restored_value_is_hidden_wherever_it_stands():
    private = PrivateData()
    private.hide("9876543210, a@b.in")
    for text in ("1[PHONE_1]", "[PHONE_1][PHONE_1]", "x[EMAIL_1]x"):
        assert private.hide_again(private.restore(text)) == text


def test_a_hidden_number_can_become_a_number_again():
    private = PrivateData()
    private.hide("+91 98765-43210, ABCDE1234F, 7@b.in")
    assert private.as_number("+91 98765-43210") == 919876543210
    for other in ("ABCDE1234F", "7@b.in", "12", ""):
        assert private.as_number(other) == other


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
    "piece",
    [
        "a",
        "a.",
        "a@",
        "a@a.",
        "9",
        "9 ",
        "98765 ",
        "ABCDE1234",
        "[PHONE_",
        "@",
        "-",
        "%40a",
        "+91 (",
        "(98) ",
        "\u00a09",
    ],
)
def test_two_megabytes_never_take_long(piece):
    text = piece * (2_000_000 // len(piece))
    started = time.process_time()  # not the clock: other programs may be busy
    private = PrivateData()
    private.restore(private.hide(text))
    assert time.process_time() - started < 2


def test_redact_is_for_logs():
    assert redact("call 9876543210") == "call [PHONE_1]"
