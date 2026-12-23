"""Personal data: hide it from providers, caches and logs, and give it back to the caller only.

"Call 98765 43210" becomes "Call [PHONE_1]". The real value stays in the memory of one request.
A harmless number that looks like a phone number is hidden too. That costs little, because the
caller gets it back, while a real one that slips through is gone for good.
"""

import json
import re
import unicodedata
from collections import Counter

KINDS = ("AADHAAR", "CARD", "EMAIL", "PAN", "PHONE", "UPI")


def plain(char: str) -> str | None:
    """The simple form of a digit, space, dash or @, or None when it has no other."""
    if char.isdecimal():
        return str(unicodedata.decimal(char))
    # Cf are characters that nobody sees, such as a zero-width space.
    kinds = {"Zs": " ", "Cf": " ", "Pd": "-"}
    return "@" if char == "\uff20" else kinds.get(unicodedata.category(char))


# Hindi has digits of its own, and text from a web page has spaces and dashes that only look like
# ours. One character stays one, so a position in the changed text is the same in the original.
PLAIN = {code: new for code in range(128, 0x10000) if (new := plain(chr(code)))}


# What may stand between two groups of digits. Not " - ", which is mostly a subtraction.
GAP = r"(?:[ .-]|[ ]{2,3}|\)[ -]{0,2})"


def groups(*ways: str) -> str:
    """The pattern for ways to group ten digits. "5 5" is five digits, a gap and five digits."""
    return "|".join(GAP.join(rf"\d{{{size}}}" for size in way.split()) for way in ways)


# Groups as people write them. Any other split would also hide a list of small numbers.
MOBILE = groups("10", "5 5", "4 6", "6 4", "3 3 4", "4 3 3", "2 4 4", "2 3 5", "5 3 2")
LANDLINE = groups("2 8", "3 7", "4 6", "2 4 4", "3 3 4", "4 3 3")

# For Python the vowel signs of Hindi are no letters, so \w alone ends in the middle of a name.
HINDI = "\u0900-\u0963\u0971-\u097f"

# The first lookbehind makes every search start at the beginning of a word, or 2 MB of "a" would
# take hours.
PERSONAL = re.compile(
    rf"""
      (?P<EMAIL> (?<![\w{HINDI}.+%-]) [\w{HINDI}.+%-]+ (?:@|%40)
        (?:[a-z0-9{HINDI}-]+\.)+ (?: [a-z]{{2,}} | [{HINDI}]{{2,}} ) )
    # Before the others, or the first digits of a card would count as an Aadhaar number.
    | (?P<CARD> (?<!\d) (?: [2-68]\d{{3}} (?: {GAP}? \d{{4}} ){{3}}
          | 3[47]\d{{2}} {GAP}? \d{{6}} {GAP}? \d{{5}} ) (?!\d) )
    | (?P<PHONE> (?<!\d) (?: \( (?=\d{{2,5}}\)) )?
        (?: (?:\+|00) 91 (?: [ .()-]{{0,3}} \d ){{10}}      # after +91 any split is a phone
          | \+ [1-9] (?= (?: [ .()-]{{0,3}} \d ){{7}} )     # another country
                \d{{0,2}} (?: [ .()-]{{0,3}} \d{{2,5}} ){{2,4}}
          | (?: 91 {GAP}? | 0 )? (?=[6-9]) (?:{MOBILE})
          | 0 (?=[1-9]) (?:{LANDLINE})
        ) (?!\d) )
    | (?P<AADHAAR> (?<!\d) [2-9]\d{{3}} {GAP}? \d{{4}} {GAP}? \d{{4}} (?!\d) )
    | (?P<PAN> (?<![a-z0-9]) (?: [a-z]{{5}} \d{{4}} [a-z]
          # With gaps only in capitals, or "about 2000 a month" would be one.
          | (?-i: [A-Z]{{5}} [ -]? \d{{4}} [ -]? [A-Z] ) ) (?![a-z0-9]) )
    """,
    re.VERBOSE | re.IGNORECASE,
)

# All that PERSONAL finds has an @ and a dot after it, eight digits close together, or four digits
# before a letter. To look for these first takes an eighth of the time, and most texts have none.
HOST = rf"[a-z0-9{HINDI}-]+\."
MAYBE = re.compile(
    rf"@{HOST}|%40{HOST}|\d(?:[ .()-]{{0,3}}\d){{7}}|\d{{4}}[ -]?[a-z]", re.IGNORECASE
)

# How people say a digit in Hindi, in Hindi with Latin letters, and in English.
SPOKEN = {
    word: str(digit)
    for digit, words in enumerate(
        (
            "शून्य ज़ीरो जीरो shunya zero",
            "एक वन ek one",
            "दो टू do two",
            "तीन थ्री teen three",
            "चार फोर chaar char four",
            "पाँच पांच फाइव paanch panch five",
            "छह छः छ सिक्स chhah chhe chah che six",
            "सात सेवन saat sat seven",
            "आठ एट aath ath eight",
            "नौ नाइन nau nine",
        )
    )
    for word in words.split()
}

# These are personal data only because of a word nearby, or because somebody says ten digits in a
# row. "8 10 12 14 16" alone is a list of numbers, and any 12 digits may be an order.
MORE = r"(?:[ .-]{0,3}\d)"
DIGIT = "|".join(SPOKEN)
FIRST = "".join({word[0] for word in SPOKEN})  # one look at a letter is faster than 40 words
START = rf"(?<![\w{HINDI}])"
END = rf"(?![\w{HINDI}])"
CUES = (
    "phone",
    "mobile",
    "number",
    "whatsapp",
    "फोन",
    "\u095eोन",
    "फ़ोन",
    "मोबाइल",
    "नंबर",
    "नम्बर",
    "व्हाट्सएप",
)
AADHAAR_CUES = ("aadhaar", "aadhar", "आधार")
AT = ("at the rate", "एट", "ऐट", "एट द रेट", "ऐट द रेट")


def pattern(text: str) -> re.Pattern[str]:
    return re.compile(text, re.VERBOSE | re.IGNORECASE)


# Each pattern with words of which a text must have one. To look for them first takes a tenth of
# the time, and nearly every text has none.
SAID = (
    # Where a refund should go, such as "ravi@okhdfcbank". Only the endings of banks and payment
    # apps, or "react@latest" would count too. A small bank that is missing here is not hidden.
    (
        ("@",),
        pattern(
            r"""(?<![\w.+%-]) (?P<UPI> [\w.-]++ @ (?:
                [a-z]* (?: axis | bank | hdfc | icici | kotak | pay | sbi | upi | yes )
                | airtel | apl | axl | fbl | freecharge | ibl | idfcfirst | paytm | yapl | ybl
            ) ) (?![\w.-]*\w)"""
        ),
    ),
    (CUES, pattern(rf"(?:{'|'.join(CUES)}) [^\d\n]{{0,15}} (?P<PHONE> [6-9] {MORE}{{9}} ) (?!\d)")),
    (
        AADHAAR_CUES,
        pattern(
            rf"(?:{'|'.join(AADHAAR_CUES)}) [^\d\n]{{0,20}} (?P<AADHAAR> \d {MORE}{{11}} ) (?!\d)"
        ),
    ),
    (
        [word for word, digit in SPOKEN.items() if digit in "6789"],
        pattern(
            rf"""{START} (?=[{FIRST}])
            (?P<SPOKEN> (?:(?:{DIGIT}) [ ,.-]{{1,3}}){{9,11}} (?:{DIGIT}) ) {END}"""
        ),
    ),
    (
        AT,
        pattern(
            rf"""(?<![\w{HINDI}.+-]) (?P<EMAIL> [\w{HINDI}.+-]+ [ ]
            (?:{"|".join(at.replace(" ", "[ ]") for at in AT)}) [ ]
            [\w{HINDI}-]+ (?: [ ](?:dot|डॉट)[ ] [\w{HINDI}]+ )+ )"""
        ),
    ),
)

# Models sometimes leave the brackets out. Capitals only: "phone_1" may be the name of a field.
PLACEHOLDER = re.compile(rf"\[((?:{'|'.join(KINDS)})_\d+)\]|\b((?:{'|'.join(KINDS)})_\d+)\b")

# The end of a text that may be the beginning of a placeholder: "[", "[PHO", "PHONE_1".
_beginnings = "|".join(kind[:length] for kind in KINDS for length in range(len(kind), 0, -1))
UNFINISHED = re.compile(rf"(?:\[|\b)(?:(?:{'|'.join(KINDS)})_\d{{0,4}}|{_beginnings})\Z|\[\Z")


def digits_of(text: str) -> str:
    """The digits of a number, written or said: "98-7" and "nine eight, seven" are both "987"."""
    words = re.split(r"[ ,.-]+", text.lower())
    return re.sub(r"\D", "", "".join(SPOKEN.get(word, word) for word in words))


class PrivateData:
    """What one request holds. Use the same object for all its texts, and never store or log it."""

    def __init__(self) -> None:
        self._names: dict[tuple[str, str], str] = {}  # (kind, value in one spelling): placeholder
        self._values: dict[str, str] = {}  # placeholder without brackets: value as first written
        self._count: Counter[str] = Counter()

    @property
    def found(self) -> bool:
        return bool(self._values)

    def hide(self, text: str) -> str:
        if MAYBE.search(text if text.isascii() else text.translate(PLAIN)):
            text = self._hide(PERSONAL, text)
        lower = text.lower()
        for hints, said in SAID:
            if any(hint in lower for hint in hints):
                text = self._hide(said, text)
        return text

    def _hide(self, pattern: re.Pattern[str], text: str) -> str:
        folded = text if text.isascii() else text.translate(PLAIN)
        parts, end = [], 0
        for match in pattern.finditer(folded):
            kind = match.lastgroup
            start, stop = match.span(kind)
            if kind == "SPOKEN":
                digits = digits_of(folded[start:stop])
                kind = "AADHAAR" if len(digits) == 12 else "PHONE"
                if digits[-10] < "6" if kind == "PHONE" else digits[0] < "2":
                    continue  # somebody counts
            name = self._name(kind, folded[start:stop], text[start:stop])
            parts += [text[end:start], f"[{name}]"]
            end = stop
        return "".join([*parts, text[end:]]) if parts else text

    def hide_json(self, text: str) -> str:
        """For the arguments of a tool call, which must still be JSON afterwards."""
        try:
            data = json.loads(text)
            hidden = self.hide_data(data)
            # A text with escapes keeps them: half an emoji can only be written as one.
            changed = json.dumps(hidden, ensure_ascii="\\u" in text, allow_nan=False)
        except (ValueError, RecursionError):  # models write broken JSON too
            return self.hide(text)
        return text if hidden == data else changed

    def hide_again(self, text: str) -> str:
        """For a text in which values were restored. The known ones first, wherever they stand:
        next to another digit, hide() would not see a phone number."""
        for name, value in sorted(self._values.items(), key=lambda item: -len(item[1])):
            text = text.replace(value, f"[{name}]")
        return self.hide(text)

    def as_number(self, text: str) -> int | str:
        """A number for a text that is one of the hidden numbers, and any other text as it is."""
        if text not in self._values.values() or re.search(r"[^\W\d]|@", text):
            return text
        return int(re.sub(r"\D", "", text))

    def restore(self, text: str) -> str:
        """Safe inside JSON as well: no value can hold a quote or a backslash."""
        if not self._values:
            return text
        return PLACEHOLDER.sub(lambda m: self._values.get(m[1] or m[2], m[0]), text)

    def hide_data(self, data: object) -> object:
        """Hide in all texts, numbers and names inside JSON data."""
        if isinstance(data, dict):
            return {self.hide(key): self.hide_data(value) for key, value in data.items()}
        if isinstance(data, list):
            return [self.hide_data(value) for value in data]
        if isinstance(data, str):
            return self.hide(data)
        if isinstance(data, int | float) and not isinstance(data, bool):
            hidden = self.hide(str(data))
            return data if hidden == str(data) else hidden  # 9876543210 becomes "[PHONE_1]"
        return data

    def _name(self, kind: str, folded: str, value: str) -> str:
        """The same value has one name in every spelling, so a model can compare two of them."""
        if kind in ("PHONE", "AADHAAR", "CARD"):
            digits = digits_of(folded)
            key = kind, digits[-10:] if kind == "PHONE" else digits
        else:
            key = kind, folded.lower()
            if kind == "PAN":
                key = kind, re.sub("[ -]", "", key[1])
        if key not in self._names:
            self._count[kind] += 1
            self._names[key] = f"{kind}_{self._count[kind]}"
            self._values[self._names[key]] = value
        return self._names[key]


class StreamRestorer:
    """Restores a text that arrives in pieces, where "[PHO" and "NE_1]" can be two of them.

    Use one for the text of each choice and one for the arguments of each tool call.
    """

    def __init__(self, private: PrivateData) -> None:
        self._private = private
        self._held = ""

    def feed(self, piece: str) -> str:
        """What can be sent on now. The rest is held back until the next call."""
        text = self._held + piece
        unfinished = UNFINISHED.search(text) if self._private.found else None
        end = unfinished.start() if unfinished else len(text)
        self._held = text[end:]
        return self._private.restore(text[:end])

    def flush(self) -> str:
        """The rest, at the end of the text."""
        text, self._held = self._held, ""
        return self._private.restore(text)


def redact(text: str) -> str:
    """For logs and traces, where nobody gets anything back."""
    return PrivateData().hide(text)
