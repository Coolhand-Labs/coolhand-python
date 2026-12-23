"""End-to-end proof of the model catalog reads against a REAL Coolhand server.

Nothing is mocked, and like the help center live module this one needs no API key: the
reads are open, so the service is deliberately built without one. Needs only
`COOLHAND_LIVE_BASE_URL`. Anonymous callers are limited to 1 request per minute per IP,
so this module needs a server that does not enforce that limit.
"""

import os

import pytest

from coolhand import CoolhandAPIError, ModelCatalog

LIVE_BASE_URL = os.environ.get("COOLHAND_LIVE_BASE_URL", "")
if not LIVE_BASE_URL:
    raise RuntimeError(
        "Live tests need COOLHAND_LIVE_BASE_URL in the environment. "
        "Set it and re-run `make test-live`."
    )
# Same ceiling as live_env.py, which cannot be imported here: it demands a key.
LIVE_TIMEOUT_SECONDS = 120


@pytest.fixture
def anonymous(monkeypatch) -> ModelCatalog:
    # The environment fallback would otherwise make a "no key" client send a key.
    monkeypatch.delenv("COOLHAND_API_KEY", raising=False)
    return ModelCatalog(
        base_url=LIVE_BASE_URL, silent=True, request_timeout=LIVE_TIMEOUT_SECONDS
    )


def assert_entry_shape(model: dict) -> None:
    assert isinstance(model["slug"], str)
    assert isinstance(model["source_api"], str)
    assert "provider" in model
    assert "per_input_cost_per_token" in model
    assert "per_output_cost_per_token" in model
    assert "context_window" in model


class TestModelCatalogLive:
    def test_lists_models_as_a_bare_array(self, anonymous):
        models = anonymous.search_models()

        assert isinstance(models, list)
        assert models
        for model in models[:20]:
            assert_entry_shape(model)
        assert all(isinstance(m.get("slug"), str) and m["slug"] for m in models)

    def test_filters_by_provider(self, anonymous):
        everything = anonymous.search_models()
        provider = next(m["provider"] for m in everything if m.get("provider"))

        filtered = anonymous.search_models(provider=provider)

        assert filtered
        assert {m["provider"] for m in filtered} == {provider}
        assert len(filtered) <= len(everything)

    def test_include_deprecated_false_is_accepted(self, anonymous):
        current = anonymous.search_models(include_deprecated=False)

        assert isinstance(current, list)

    def test_shows_one_model_with_its_full_record(self, anonymous):
        listed = anonymous.search_models()[0]

        # The slug on a list row is all it takes to fetch the full record.
        model = anonymous.get_model(listed["slug"])

        assert model["slug"] == listed["slug"]
        assert_entry_shape(model)

    def test_an_unknown_slug_is_a_404(self, anonymous):
        with pytest.raises(CoolhandAPIError) as caught:
            anonymous.get_model("definitely-not-a-real-model")

        assert caught.value.status == 404

    def test_a_bad_filter_is_a_400(self, anonymous):
        with pytest.raises(CoolhandAPIError) as caught:
            anonymous.search_models(predicates={"not_a_real_field_eq": "x"})

        assert caught.value.status == 400
