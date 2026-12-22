"""Personal data as people write and say it in Hindi, in both scripts."""

import time

import pytest

from common.pii import PrivateData

FOUND = {
    "मेरा नंबर <९८ ७६ ५४ ३२ १०> है": "PHONE",
    "फोन <9 8 7 6 5 4 3 2 1 0>": "PHONE",
    "फ़ोन नंबर: <98 765 432 10>": "PHONE",
    "मेरा नंबर <नौ आठ सात छह पाँच चार तीन दो एक शून्य> है": "PHONE",
    "mera number <nau aath saat chhe paanch chaar teen do ek zero> hai": "PHONE",
    "\u095eोन <98 765 432 10>": "PHONE",
    "<zero nine eight seven six five four three two one zero>": "PHONE",
    "<nine eight seven six, five four three two one zero>": "PHONE",
    "मेरा आधार <१२३४ ५६७८ ९०१२> है": "AADHAAR",
    "आधार नंबर <1234-5678-9012>": "AADHAAR",
    "aadhaar <do teen chaar paanch chhe saat aath nau zero ek do teen>": "AADHAAR",
    "पैन <ABCDE१२३४F> है": "PAN",
    "ईमेल <आशा.शर्मा@example.com> पर भेजें": "EMAIL",
    "ईमेल <आशा@उदाहरण.भारत>": "EMAIL",
    "मेरा ईमेल <asha एट example डॉट com> है": "EMAIL",
    "mail <asha at the rate example dot co dot in>": "EMAIL",
}


@pytest.mark.parametrize(("text", "kind"), FOUND.items())
def test_it_is_hidden_and_comes_back(text, kind):
    before, _, rest = text.partition("<")
    value, _, after = rest.partition(">")
    private = PrivateData()
    hidden = private.hide(before + value + after)
    assert hidden == f"{before}[{kind}_1]{after}"
    assert private.restore(hidden) == before + value + after


@pytest.mark.parametrize(
    "text",
    [
        "मेरे पास दो पिज़्ज़ा और तीन कोक",
        "ऑर्डर ९८७६५ दो पिज़्ज़ा, कुल ₹१,२३४ हुए",
        "दिनांक १२/०५/२०२६ को ऑर्डर १०४२३३",
        "एक दो तीन चार पाँच छह सात आठ नौ शून्य",  # counting: no phone number starts with 1
        "नौ आठ सात छह पाँच चार तीन दो एक",  # only nine
        "Mujhe do pizza chahiye, teen coke aur ek naan",
        "phone 2 days late, number 4",
        "The number of orders: 10 20 30 40 50",
        "Look at example dot com",
        "8 10 12 14 16 18",
        "do teen chaar paanch chhe saat aath nau zero ek",  # ten digits, but no phone number
    ],
)
def test_other_hindi_stays(text):
    assert PrivateData().hide(text) == text


def test_a_spoken_number_has_the_name_of_the_written_one():
    private = PrivateData()
    text = "9876543210, नौ आठ सात छह पाँच चार तीन दो एक शून्य, फोन ९८ ७६ ५४ ३२ १०"
    assert private.hide(text) == "[PHONE_1], [PHONE_1], फोन [PHONE_1]"


@pytest.mark.parametrize(
    "piece",
    ["नौ ", "phone ", "nau aath ", "आधार 1", "आशा.", "asha एट ", "at the rate ", "फोन 9 8 "],
)
def test_two_megabytes_never_take_long(piece):
    text = piece * (2_000_000 // len(piece.encode()))
    started = time.process_time()  # not the clock: other programs may be busy
    PrivateData().hide(text)
    assert time.process_time() - started < 4  # the worst texts we know; a usual one takes under 1 s
