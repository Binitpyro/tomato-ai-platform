"""Three example teams with a few real questions each, so the pages of a new site are not empty.

    docker compose exec control .venv/bin/python -m scripts.demo_teams

It creates only what is missing, so running it again is harmless. A key that it needs for the
questions is never shown, and is revoked at the end: make one for yourself on the page of the team.
"""

import asyncio
from types import SimpleNamespace

import httpx

from control.main import app
from control.teams import NewRoute, NewTeam, create_route, create_team, details_of, revoke_key

GATEWAY = "http://gateway:8000/v1/chat/completions"

TEAMS = [
    (
        NewTeam(name="support-bot", budget_inr_month=500, blocked_topics=["medical advice"]),
        NewRoute(name="chat", policy="cheapest"),
        [
            "My biryani came 50 minutes late. What can I ask for?",
            "My biryani came 50 minutes late. What can I ask for?",  # from the cache
            "Call me at 98765 43210 about my cold dosa, please.",  # no provider sees the number
            "I have a fever. Which medicine should I take?",  # blocked
        ],
    ),
    (
        NewTeam(name="menu-search", budget_inr_month=200, routing_policy="fastest"),
        NewRoute(name="quick", policy="fastest"),
        [
            "Name three vegetarian starters.",
            "Which South Indian dishes are not spicy?",
            "What goes well with paneer tikka?",
        ],
    ),
    (
        NewTeam(name="marketing", budget_inr_month=1000, routing_policy="best"),
        NewRoute(name="copy", policy="best"),
        [
            "Write one sentence that sells a mango lassi in summer.",
            "Suggest a name for a weekend offer on thalis.",
        ],
    ),
]


async def main() -> None:
    # The functions behind the admin pages, so every rule of those pages holds here as well.
    admin = SimpleNamespace(app=app, headers={}, client=SimpleNamespace(host="demo_teams.py"))
    async with app.router.lifespan_context(app), httpx.AsyncClient(timeout=70) as http:
        for team, route, questions in TEAMS:
            if await app.state.db.fetchval("SELECT 1 FROM teams WHERE name = $1", team.name):
                print(f"{team.name}: is there already")
                continue
            made = await create_team(admin, team)
            await create_route(admin, made["id"], route)
            headers = {"Authorization": f"Bearer {made['api_key']}"}
            try:
                for question in questions:
                    body = {
                        "model": route.name,
                        "max_tokens": 500,
                    }  # the cache keeps no cut-off answer
                    body["messages"] = [{"role": "user", "content": question}]
                    answer = await http.post(GATEWAY, headers=headers, json=body)
                    cache = answer.headers.get("x-tomato-cache", "-")
                    print(f"{team.name}: {answer.status_code}, cache {cache}: {question}")
            except httpx.HTTPError as exc:
                print(f"{team.name}: no more questions, {type(exc).__name__}")
            finally:  # nobody knows this key, so it must not stay valid
                for key in (await details_of(admin, made["id"]))["keys"]:
                    await revoke_key(admin, made["id"], key["id"])


if __name__ == "__main__":
    asyncio.run(main())
