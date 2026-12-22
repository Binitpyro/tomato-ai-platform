"""Personal data: hide it from providers, caches and logs, and give it back to the caller only.

"Call 98765 43210" becomes "Call [PHONE_1]". The real value stays in the memory of one request.
A harmless number that looks like a phone number is hidden too. That costs little, because the
caller gets it back, while a real one that slips through is gone for good.
"""

import json
import re
from collections import Counter

KINDS = ("AADHAAR", "EMAIL", "PAN", "PHONE")

# Hindi text can write numbers in digits of its own. One character stays one character, so a
# position in the changed text is the same position in the original.
ASCII_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")

# Groups as people write them. Any other split would also hide a list of small numbers. The first
# lookbehind makes every search start at the beginning of a word, or 2 MB of "a" would take hours.
PERSONAL = re.compile(
    r"""
      (?P<EMAIL> (?<![\w.+%-]) [\w.+%-]+ @ (?:[a-z0-9-]+\.)+ [a-z]{2,} )
    | (?P<PHONE> (?<!\d) (?: (?:\+|00)? 91 [ .-]? | 0 )?
        [6-9] (?: \d{9} | \d{4}[ .-]\d{5} | \d{3}[ .-]\d{6}
                | \d{2}[ .-]\d{3}[ .-]\d{4} | \d{3}[ .-]\d{3}[ .-]\d{3} ) (?!\d) )
    | (?P<AADHAAR> (?<!\d) [2-9]\d{3} (?P<gap>[ -]?) \d{4} (?P=gap) \d{4} (?!\d) )
    | (?P<PAN> (?<![a-z0-9]) [a-z]{5} \d{4} [a-z] (?![a-z0-9]) )
    """,
    re.VERBOSE | re.IGNORECASE,
)

# Models sometimes leave the brackets out. Capitals only: "phone_1" may be the name of a field.
PLACEHOLDER = re.compile(rf"\[((?:{'|'.join(KINDS)})_\d+)\]|\b((?:{'|'.join(KINDS)})_\d+)\b")

# The end of a text that may be the beginning of a placeholder: "[", "[PHO", "PHONE_1".
_beginnings = "|".join(kind[:length] for kind in KINDS for length in range(len(kind), 0, -1))
UNFINISHED = re.compile(rf"(?:\[|\b)(?:(?:{'|'.join(KINDS)})_\d{{0,4}}|{_beginnings})\Z|\[\Z")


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
        folded = text if text.isascii() else text.translate(ASCII_DIGITS)
        parts, end = [], 0
        for match in PERSONAL.finditer(folded):
            value = text[match.start() : match.end()]
            parts += [text[end : match.start()], f"[{self._name(match, value)}]"]
            end = match.end()
        return "".join([*parts, text[end:]]) if parts else text

    def hide_json(self, text: str) -> str:
        """For the arguments of a tool call, which must still be JSON afterwards."""
        try:
            return json.dumps(self._hide_in(json.loads(text)), ensure_ascii=False)
        except (ValueError, RecursionError):  # models write broken JSON too
            return self.hide(text)

    def restore(self, text: str) -> str:
        """Safe inside JSON as well: no value can hold a quote or a backslash."""
        if not self._values:
            return text
        return PLACEHOLDER.sub(lambda m: self._values.get(m[1] or m[2], m[0]), text)

    def _hide_in(self, data: object) -> object:
        if isinstance(data, dict):
            return {self.hide(key): self._hide_in(value) for key, value in data.items()}
        if isinstance(data, list):
            return [self._hide_in(value) for value in data]
        if isinstance(data, str):
            return self.hide(data)
        if isinstance(data, int | float) and not isinstance(data, bool):
            hidden = self.hide(str(data))
            return data if hidden == str(data) else hidden  # 9876543210 becomes "[PHONE_1]"
        return data

    def _name(self, match: re.Match[str], value: str) -> str:
        """The same value has one name in every spelling, so a model can compare two of them."""
        kind = match.lastgroup
        if kind in ("PHONE", "AADHAAR"):
            digits = re.sub(r"\D", "", match[0])
            key = kind, digits[-10:] if kind == "PHONE" else digits
        else:
            key = kind, match[0].lower()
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
