"""The admin login: HTTP basic with ADMIN_USER and ADMIN_PASSWORD. Caddy adds the encryption."""

from secrets import compare_digest
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from common.db import redis_or_none
from gateway.hooks import address_of

# Wrong logins per minute from one address. A typing error is no problem, and guessing is hopeless.
MAX_FAILED = 20
WAIT_S = 60

ask = HTTPBasic(auto_error=False)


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
    password = settings.admin_password.get_secret_value()
    given = given or HTTPBasicCredentials(username="", password="")
    # compare_digest takes the same time for every wrong guess, and both are always compared, so
    # the time of the answer says nothing about which one was wrong.
    right_user = compare_digest(given.username.encode(), settings.admin_user.encode())
    right_password = compare_digest(given.password.encode(), password.encode())
    # Without a password in the settings nobody gets in, not even with an empty one.
    if not (password and right_user and right_password):
        raise HTTPException(401, "Admins only.", {"WWW-Authenticate": 'Basic realm="Tomato AI"'})
    # Right, so take it back. With its time limit again, in case the count ran out meanwhile.
    await redis_or_none(redis.pipeline().decr(failed).expire(failed, WAIT_S, nx=True).execute())
