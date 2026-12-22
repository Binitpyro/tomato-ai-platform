"""The gateway's own SQL against the real tables. The unit tests use a fake database."""

from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from common.config import Settings
from common.db import create_pool
from common.errors import GatewayError
from gateway.auth import BUILT_IN_ROUTES, KeyStore, Route
from gateway.main import build_app

pytestmark = pytest.mark.integration


async def test_a_key_from_the_hook_opens_its_team_until_it_is_revoked(db, empty_db_settings, redis):
    app = build_app(Settings(tomato_eval_hooks=True))
    app.state.settings = empty_db_settings
    app.state.redis = redis
    app.state.router = SimpleNamespace(providers=list)
    async with await create_pool(empty_db_settings.database_url) as pool:
        app.state.db = pool
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            body = {"rpm": 7, "budget_inr": 10.5, "blocked_topics": ["politics"]}
            response = await client.post("/api/eval/team", json=body)
        authorization = f"Bearer {response.json()['api_key']}"

        caller = await KeyStore(pool).caller(authorization)
        assert (caller.kind, caller.rpm) == ("hook", 7)
        assert caller.budget_inr_month == Decimal("10.5")
        assert caller.blocked_topics == ["politics"]

        assert caller.routes == BUILT_IN_ROUTES
        await db.execute(
            "INSERT INTO routes (team_id, name, policy, candidate_models)"
            " VALUES ($1, 'refunds', 'best', $2), ($1, 'best', 'fastest', '{}')",
            caller.team_id,
            ["groq/a", "gemini/b"],
        )
        caller = await KeyStore(pool).caller(authorization)
        assert caller.routes == BUILT_IN_ROUTES | {
            "refunds": Route("best", ["groq/a", "gemini/b"]),
            "best": Route("fastest", []),
        }

        await db.execute("UPDATE api_keys SET revoked_at = now()")
        with pytest.raises(GatewayError) as caught:
            await KeyStore(pool).caller(authorization)
        assert caught.value.code == "invalid_api_key"
