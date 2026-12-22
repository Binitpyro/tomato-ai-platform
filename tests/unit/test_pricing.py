from dataclasses import replace
from decimal import Decimal

from common.config import Settings, get_settings
from common.pricing import cost_inr, read_catalog

ROW = """
[[models]]
id = "groq/fast"
provider = "groq"
provider_model = "fast-v1"
usd_per_1m_in = 0.59
usd_per_1m_out = 0.79
quality_score = 0.5
supports_tools = true
supports_json = false
context_tokens = 8192
"""


def catalog(tmp_path, text=ROW, fx=90.0):
    path = tmp_path / "models.toml"
    path.write_text(text, encoding="utf-8")
    return read_catalog(path, fx)


def test_prices_are_exact_rupees(tmp_path):
    (model,) = catalog(tmp_path)
    assert (model.inr_per_1m_in, model.inr_per_1m_out) == (Decimal("53.1"), Decimal("71.1"))
    assert model.first_byte_timeout_s == 10


def test_cost_formula(tmp_path):
    (model,) = catalog(tmp_path)
    assert cost_inr(model, 1_000_000, 0) == Decimal("53.1")
    assert cost_inr(model, 1000, 500) == Decimal("0.088650")
    assert cost_inr(model, 0, 0) == 0


def test_cost_rounds_half_up_at_six_places(tmp_path):
    (model,) = catalog(tmp_path)
    assert cost_inr(replace(model, inr_per_1m_in=Decimal("0.5")), 1, 0) == Decimal("0.000001")


def test_the_committed_catalog_is_usable():
    settings = get_settings()
    models = read_catalog(settings.model_catalog_path, settings.fx_inr_per_usd)
    assert len({m.id for m in models}) == len(models) > 0
    for model in models:
        # The gateway finds a provider's key and address by name, so both settings must exist.
        assert {
            f"{model.provider}_api_key",
            f"{model.provider}_base_url",
        } <= Settings.model_fields.keys()
        # A model without a price would win every "cheapest" request, unless it is a last resort.
        assert model.inr_per_1m_out > 0 or model.last_resort
