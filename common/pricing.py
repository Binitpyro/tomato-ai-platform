"""The model catalog and what a call costs in rupees."""

import tomllib
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import asyncpg

_MILLION = Decimal(1_000_000)
_SIX_PLACES = Decimal("0.000001")  # matches numeric(14,6) in Postgres, so both sides round alike


@dataclass(frozen=True)
class ModelInfo:
    id: str  # our name, such as "groq/some-model"
    provider: str
    provider_model: str  # the name the provider expects
    inr_per_1m_in: Decimal
    inr_per_1m_out: Decimal
    quality_score: float
    supports_tools: bool
    supports_json: bool
    context_tokens: int
    first_byte_timeout_s: float = 10.0
    rpm_limit: int | None = None  # what the provider allows us; None = no known limit
    rpd_limit: int | None = None
    last_resort: bool = False  # sorted after every other model, whatever the policy
    supports_images: bool = False


def cost_inr(model: ModelInfo, tokens_in: int, tokens_out: int) -> Decimal:
    """List price of a call. Free-tier calls are priced too, so budgets and reports mean something.

    Also gives the worst case for a budget reservation: pass the output limit as `tokens_out`.
    """
    cost = (tokens_in * model.inr_per_1m_in + tokens_out * model.inr_per_1m_out) / _MILLION
    return cost.quantize(_SIX_PLACES, rounding=ROUND_HALF_UP)


def read_catalog(path: Path, fx_inr_per_usd: float) -> list[ModelInfo]:
    """Read models.toml, turning its USD list prices into INR at the fixed rate."""
    fx = Decimal(str(fx_inr_per_usd))
    # parse_float=Decimal keeps prices exact: 0.59 stays 0.59.
    rows = tomllib.loads(path.read_text(encoding="utf-8"), parse_float=Decimal).get("models", [])
    return [
        ModelInfo(
            id=row["id"],
            provider=row["provider"],
            provider_model=row["provider_model"],
            inr_per_1m_in=Decimal(row["usd_per_1m_in"]) * fx,
            inr_per_1m_out=Decimal(row["usd_per_1m_out"]) * fx,
            quality_score=float(row["quality_score"]),
            supports_tools=row["supports_tools"],
            supports_json=row["supports_json"],
            context_tokens=row["context_tokens"],
            first_byte_timeout_s=float(row.get("first_byte_timeout_s", 10)),
            rpm_limit=row.get("rpm_limit"),
            rpd_limit=row.get("rpd_limit"),
            last_resort=row.get("last_resort", False),
            supports_images=row.get("supports_images", False),
        )
        for row in rows
    ]


async def sync_catalog(conn: asyncpg.Connection, models: list[ModelInfo]) -> None:
    """Copy the catalog file into the models table.

    An existing row keeps its quality_score and enabled flag, because those two are ours to change
    there: nothing does it by itself. A model that left the file is no longer `listed`, but not
    deleted, so old traces still resolve, and it is back as soon as the file has it again.
    """
    await conn.executemany(
        """
        INSERT INTO models (id, provider, provider_model, inr_per_1m_in, inr_per_1m_out,
                            quality_score, supports_tools, supports_json, context_tokens,
                            first_byte_timeout_s, rpm_limit, rpd_limit, last_resort,
                            supports_images)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14)
        ON CONFLICT (id) DO UPDATE SET
            provider = EXCLUDED.provider,
            provider_model = EXCLUDED.provider_model,
            inr_per_1m_in = EXCLUDED.inr_per_1m_in,
            inr_per_1m_out = EXCLUDED.inr_per_1m_out,
            supports_tools = EXCLUDED.supports_tools,
            supports_json = EXCLUDED.supports_json,
            context_tokens = EXCLUDED.context_tokens,
            first_byte_timeout_s = EXCLUDED.first_byte_timeout_s,
            rpm_limit = EXCLUDED.rpm_limit,
            rpd_limit = EXCLUDED.rpd_limit,
            last_resort = EXCLUDED.last_resort,
            supports_images = EXCLUDED.supports_images,
            listed = true
        """,
        [
            (
                m.id,
                m.provider,
                m.provider_model,
                m.inr_per_1m_in,
                m.inr_per_1m_out,
                m.quality_score,
                m.supports_tools,
                m.supports_json,
                m.context_tokens,
                m.first_byte_timeout_s,
                m.rpm_limit,
                m.rpd_limit,
                m.last_resort,
                m.supports_images,
            )
            for m in models
        ],
    )
    await conn.execute(
        "UPDATE models SET listed = false WHERE id <> ALL($1::text[])", [m.id for m in models]
    )


async def load_catalog(conn: asyncpg.Connection | asyncpg.Pool) -> dict[str, ModelInfo]:
    """The models in use, by id. The gateway keeps this in memory."""
    rows = await conn.fetch(
        """
        SELECT id, provider, provider_model, inr_per_1m_in, inr_per_1m_out, quality_score,
               supports_tools, supports_json, context_tokens, first_byte_timeout_s,
               rpm_limit, rpd_limit, last_resort, supports_images
        FROM models WHERE enabled AND listed ORDER BY id
        """
    )
    return {row["id"]: ModelInfo(**dict(row)) for row in rows}
