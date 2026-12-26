"""The logins of the admin pages, with HTTP basic. Caddy adds the encryption.

ADMIN_USER with ADMIN_PASSWORD may do everything. "viewer" with VIEWER_PASSWORD may only look,
so its password can be given to anybody.
"""

from secrets import compare_digest
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import SecretStr

from common.db import redis_or_none
from gateway.hooks import address_of

# Wrong logins per minute from one address. A typing error is no problem, and guessing is hopeless.
MAX_FAILED = 20
WAIT_S = 60
VIEWER = "viewer"
LOOKING = {"GET", "HEAD"}  # no page changes anything with these

ask = HTTPBasic(auto_error=False)


def matches(given: HTTPBasicCredentials, user: str, secret: SecretStr) -> bool:
    password = secret.get_secret_value()
    # compare_digest takes the same time for every wrong guess, and both are always compared, so
    # the time of the answer says nothing about which one was wrong.
    right_user = compare_digest(given.username.encode(), user.encode())
    right_password = compare_digest(given.password.encode(), password.encode())
    # Without a password in the settings nobody gets in, not even with an empty one.
    return bool(password) and right_user and right_password


async def admin_only(
    request: Request, given: Annotated[HTTPBasicCredentials | None, Depends(ask)]
) -> None:
    """Put this on a router: `APIRouter(dependencies=[Depends(admin_only)])`."""
    settings, redis = request.app.state.settings, request.app.state.redis
    failed = f"login:failed:{address_of(request)}"
    # A browser asks once without a login before it shows the dialog. That is no guess.
    guess = given is not None
    if guess:
        # Every login counts as wrong until we know better. Counting only after the comparison would
        # let a thousand guesses in at the same moment.
        count = redis.pipeline().incr(failed).expire(failed, WAIT_S, nx=True)
        counted = await redis_or_none(count.execute())  # None without Redis, and then no limit
        if counted and counted[0] > MAX_FAILED:
            problem = "Too many wrong logins. Try again in a minute."
            raise HTTPException(429, problem, {"Retry-After": str(WAIT_S)})
    given = given or HTTPBasicCredentials(username="", password="")
    admin = matches(given, settings.admin_user, settings.admin_password)
    viewer = matches(given, VIEWER, settings.viewer_password)
    if not (admin or viewer):
        raise HTTPException(401, "Admins only.", {"WWW-Authenticate": 'Basic realm="Tomato AI"'})
    # Right, so take it back. With its time limit again, in case the count ran out meanwhile.
    await redis_or_none(redis.pipeline().decr(failed).expire(failed, WAIT_S, nx=True).execute())
    if not admin and request.method not in LOOKING:
        raise HTTPException(403, "This login can only look. Changes need the admin.")
