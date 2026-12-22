"""What all forms of the admin pages share: read one, name its mistakes, log a change."""

import logging
from urllib.parse import parse_qs

from fastapi import Request
from pydantic import ValidationError

from common.errors import GatewayError

log = logging.getLogger(__name__)

MAX_FIELDS = 1000

# What pydantic calls a mistake, in the words of a form. Everything else keeps pydantic's own words.
WORDS = {
    "int_parsing": "This must be a whole number.",
    "int_from_float": "This must be a whole number.",
    "int_parsing_size": "This number is too large.",
    "decimal_parsing": "This must be a number, such as 250 or 99.50.",
    "float_parsing": "This must be a number, such as 0.95.",
    "finite_number": "This must be a normal number.",
    "greater_than_equal": "This must be {ge} or more.",
    "less_than_equal": "This must be {le} or less.",
    "decimal_max_places": "At most {decimal_places} digits after the point.",
    "string_too_short": "This must not be empty.",
    "string_too_long": "At most {max_length} characters.",
    "string_pattern_mismatch": "Only letters without accents, digits, dots, dashes and underscores,"
    " and a letter or digit first.",
    "too_short": "Choose at least one.",
}

# Every field that was sent, with all its values: a list of boxes sends one for each ticked box.
Form = dict[str, list[str]]


async def read_form(request: Request) -> Form:
    """The body of a plain HTML form. An empty field is there too, as [""]."""
    try:
        form = parse_qs(
            (await request.body()).decode(errors="replace"),
            keep_blank_values=True,
            max_num_fields=MAX_FIELDS,
        )
    except ValueError:
        raise GatewayError("invalid_request", "The form has too many fields.") from None
    # Browsers send a line break as two characters. A prompt must not change because of that.
    return {name: [v.replace("\r\n", "\n") for v in values] for name, values in form.items()}


def problems_in(exc: ValidationError) -> dict[str, str]:
    """The first mistake in each field, in words for the person who filled in the form."""
    problems: dict[str, str] = {}
    for error in exc.errors():
        field = str(error["loc"][0]) if error["loc"] else ""
        if error["type"] in WORDS:
            message = WORDS[error["type"]].format(**error.get("ctx", {}))
        else:  # a ValueError of our own arrives with these words in front
            message = error["msg"].removeprefix("Value error, ")
        problems.setdefault(field, message)
    return problems


def log_change(request: Request, what: str) -> None:
    """Who changed what. The log adds the time. Never put a key or the text of a prompt in here."""
    # There is one login for all admins, so the address helps to tell them apart.
    address = request.client.host if request.client else "unknown"
    log.info("%s from %s: %s", request.app.state.settings.admin_user, address, what)
