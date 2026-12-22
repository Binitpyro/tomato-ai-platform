"""The admin login: HTTP basic with ADMIN_USER and ADMIN_PASSWORD. Caddy adds the encryption."""

from secrets import compare_digest
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPBasic, HTTPBasicCredentials

ask = HTTPBasic(auto_error=False)


def admin_only(
    request: Request, given: Annotated[HTTPBasicCredentials | None, Depends(ask)]
) -> None:
    """Put this on a router: `APIRouter(dependencies=[Depends(admin_only)])`."""
    settings = request.app.state.settings
    password = settings.admin_password.get_secret_value()
    given = given or HTTPBasicCredentials(username="", password="")
    # compare_digest takes the same time for every wrong guess, and both are always compared, so
    # the time of the answer says nothing about which one was wrong.
    right_user = compare_digest(given.username.encode(), settings.admin_user.encode())
    right_password = compare_digest(given.password.encode(), password.encode())
    # Without a password in the settings nobody gets in, not even with an empty one.
    if not (password and right_user and right_password):
        raise HTTPException(401, "Admins only.", {"WWW-Authenticate": 'Basic realm="Tomato AI"'})
