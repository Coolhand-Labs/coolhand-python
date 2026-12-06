"""Tests for ModelCatalog."""

from urllib.parse import urlparse

import pytest

from coolhand import Coolhand, CoolhandAPIError, ModelCatalog
from coolhand.model_catalog import INFERENCE_APIS_ENDPOINT

from .fake_transport import (
    BASE_URL,
    FakeOpener,
    FakeResponse,
    query_of,
)
from .fake_transport import build_service as fake_build_service
from .fake_transport import http_error as fake_http_error

ENTRY = {
    "slug": "anthropic-claude-haiku-5-5",
    "source_api": "anthropic",
    "provider": "anthropic",
    "model": "claude-haiku-5-5",
    "context_window": 200000,
    "per_input_cost_per_token": 1e-06,
    "per_output_cost_per_token": 5e-06,
}

DETAIL = {
    **ENTRY,
    "pricing_tiers": [{"min_input_tokens": 100000, "per_input_cost_per_token": 2e-06}],
    "edge_model": None,
    "downstep_model": None,
    "history": [],
}


def build_service(body=None, headers=None, error=None, **config):
    return fake_build_service(ModelCatalog, body, headers, error, **config)


def keyless_service(body=None, headers=None, error=None):
    return build_service(body, headers, error, api_key="")


def http_error(status, body, path=INFERENCE_APIS_ENDPOINT):
    return fake_http_error(f"{BASE_URL}{path}", status, body)


class TestSearchRequest:
    def test_a_plain_listing_sends_no_query(self):
        service = build_service([])

        service.search_models()

        request = service._opener.request
        parsed = urlparse(request.full_url)
        assert parsed.path == INFERENCE_APIS_ENDPOINT
        assert parsed.query == ""
        assert request.get_method() == "GET"

    def test_named_filters_use_their_ransack_keys(self):
        service = build_service([])

        service.search_models(
            source_api="anthropic",
            provider="anthropic",
            model="haiku",
            model_type="chat",
            sort="per_input_cost asc",
        )

        assert query_of(service._opener.request) == {
            "q[source_api_eq]": ["anthropic"],
            "q[provider_eq]": ["anthropic"],
            "q[model_cont]": ["haiku"],
            "q[model_type_eq]": ["chat"],
            "q[s]": ["per_input_cost asc"],
        }

    def test_the_brackets_are_percent_encoded(self):
        service = build_service([])

        service.search_models(provider="anthropic")

        assert urlparse(service._opener.request.full_url).query == (
            "q%5Bprovider_eq%5D=anthropic"
        )

    def test_predicates_are_sent_under_q(self):
        service = build_service([])

        service.search_models(
            predicates={"per_input_cost_lt": 0.000001, "context_window_gteq": 200000}
        )

        assert query_of(service._opener.request) == {
            "q[per_input_cost_lt]": ["1e-06"],
            "q[context_window_gteq]": ["200000"],
        }

    def test_a_list_of_capabilities_is_comma_joined(self):
        service = build_service([])

        service.search_models(
            capability=["vision", "tool_use"],
            input_modality=["text", "image"],
            output_modality="text",
        )

        assert query_of(service._opener.request) == {
            "capability": ["vision,tool_use"],
            "input_modality": ["text,image"],
            "output_modality": ["text"],
        }

    def test_a_single_capability_string_is_sent_as_is(self):
        service = build_service([])

        service.search_models(capability="vision")

        assert query_of(service._opener.request) == {"capability": ["vision"]}

    def test_an_empty_capability_list_is_omitted(self):
        service = build_service([])

        service.search_models(capability=[])

        assert urlparse(service._opener.request.full_url).query == ""

    @pytest.mark.parametrize(
        "argument", ["capability", "input_modality", "output_modality"]
    )
    @pytest.mark.parametrize("value", [5, [1, 2]])
    def test_a_non_string_capability_raises_before_any_request(self, argument, value):
        service = build_service([])

        with pytest.raises(ValueError, match=argument):
            service.search_models(**{argument: value})

        assert service._opener.request is None

    def test_blank_items_are_dropped_and_the_rest_stripped(self):
        service = build_service([])

        service.search_models(
            capability=[" vision ", "", "  "], input_modality=("image", "text")
        )

        assert query_of(service._opener.request) == {
            "capability": ["vision"],
            "input_modality": ["image,text"],
        }

    def test_a_list_of_only_blanks_is_omitted(self):
        service = build_service([])

        service.search_models(output_modality=["", " "])

        assert urlparse(service._opener.request.full_url).query == ""

    def test_booleans_are_sent_lowercase_and_false_is_preserved(self):
        service = build_service([])

        service.search_models(available_for_bakeoff=True, include_deprecated=False)

        assert query_of(service._opener.request) == {
            "available_for_bakeoff": ["true"],
            "include_deprecated": ["false"],
        }

    def test_unset_booleans_are_omitted(self):
        service = build_service([])

        service.search_models(provider="anthropic")

        query = query_of(service._opener.request)
        assert "include_deprecated" not in query
        assert "available_for_bakeoff" not in query

    def test_sends_no_pagination_params(self):
        service = build_service([])

        service.search_models(provider="anthropic")

        query = query_of(service._opener.request)
        assert "page" not in query
        assert "per_page" not in query


class TestSearchResponse:
    def test_returns_the_bare_array(self):
        service = build_service([ENTRY])

        models = service.search_models()

        assert models == [ENTRY]
        assert models[0]["per_input_cost_per_token"] == 1e-06

    def test_an_empty_array_is_an_empty_list(self):
        assert build_service([]).search_models() == []

    def test_a_non_array_body_raises(self):
        service = build_service({"error": "x"})

        with pytest.raises(CoolhandAPIError, match="not a JSON array") as caught:
            service.search_models()

        assert caught.value.status is None


class TestGetModel:
    def test_fetches_by_slug_and_returns_the_record(self):
        service = build_service(DETAIL)

        model = service.get_model("anthropic-claude-haiku-5-5")

        path = urlparse(service._opener.request.full_url).path
        assert path == f"{INFERENCE_APIS_ENDPOINT}/anthropic-claude-haiku-5-5"
        assert model["pricing_tiers"][0]["min_input_tokens"] == 100000
        assert model["history"] == []

    def test_a_listed_row_slug_round_trips_into_get_model(self):
        service = build_service([ENTRY, {**ENTRY, "slug": "openai-gpt-5"}])

        rows = service.search_models()
        service._opener = FakeOpener(response=FakeResponse(DETAIL))
        detail = service.get_model(rows[0]["slug"])

        path = urlparse(service._opener.request.full_url).path
        assert path == f"{INFERENCE_APIS_ENDPOINT}/{ENTRY['slug']}"
        assert detail["slug"] == rows[0]["slug"]

    def test_the_slug_is_percent_encoded_as_one_path_segment(self):
        service = build_service(DETAIL)

        service.get_model("a/b c")

        path = urlparse(service._opener.request.full_url).path
        assert path == f"{INFERENCE_APIS_ENDPOINT}/a%2Fb%20c"

    @pytest.mark.parametrize("slug", ["", "   ", ".", ".."])
    def test_rejects_a_bad_slug_before_any_request(self, slug):
        service = build_service(DETAIL)

        with pytest.raises(ValueError, match="get_model: slug"):
            service.get_model(slug)

        assert service._opener.request is None

    def test_a_non_string_slug_raises_before_any_request(self):
        service = build_service(DETAIL)

        with pytest.raises(ValueError, match="get_model: slug"):
            service.get_model(None)

        assert service._opener.request is None

    def test_a_non_object_body_raises(self):
        service = build_service([])

        with pytest.raises(CoolhandAPIError, match="not a JSON object"):
            service.get_model("x")


class TestApiKey:
    def test_sends_x_api_key_when_one_is_configured(self):
        service = build_service([], api_key="any-key")

        service.search_models()

        assert service._opener.request.get_header("X-api-key") == "any-key"

    def test_sends_no_header_at_all_without_a_key(self):
        service = keyless_service([])

        service.search_models()

        request = service._opener.request
        assert not request.has_header("X-api-key")
        assert "X-api-key" not in dict(request.header_items())

    def test_get_model_sends_no_header_without_a_key(self):
        service = keyless_service(DETAIL)

        service.get_model("x")

        assert not service._opener.request.has_header("X-api-key")

    def test_works_with_no_arguments_and_no_environment_key(self, monkeypatch):
        monkeypatch.delenv("COOLHAND_API_KEY", raising=False)
        service = ModelCatalog()
        service._opener = FakeOpener(response=FakeResponse([ENTRY]))

        assert service.search_models() == [ENTRY]
        assert not service._opener.request.has_header("X-api-key")

    def test_falls_back_to_the_environment_key(self, monkeypatch):
        monkeypatch.setenv("COOLHAND_API_KEY", "env-key")
        service = ModelCatalog()
        service._opener = FakeOpener(response=FakeResponse([ENTRY]))

        service.search_models()

        assert service._opener.request.get_header("X-api-key") == "env-key"

    @pytest.mark.parametrize("blank", ["", "  ", "\n"])
    def test_a_blank_key_sends_no_header(self, blank, monkeypatch):
        monkeypatch.delenv("COOLHAND_API_KEY", raising=False)
        service = ModelCatalog(api_key=blank)
        service._opener = FakeOpener(response=FakeResponse([ENTRY]))

        service.search_models()

        assert not service._opener.request.has_header("X-api-key")


class TestErrors:
    @pytest.mark.parametrize(
        ("status", "body"),
        [
            (400, '{"error":"Invalid filter"}'),
            (401, '{"error":"Invalid API key."}'),
            (429, "Retry later"),
        ],
    )
    def test_a_non_2xx_on_search_raises_with_the_status_and_body(self, status, body):
        service = build_service(error=http_error(status, body))

        with pytest.raises(CoolhandAPIError) as caught:
            service.search_models()

        assert caught.value.status == status
        assert body in str(caught.value)

    def test_an_unknown_slug_is_a_404(self):
        path = f"{INFERENCE_APIS_ENDPOINT}/nope"
        service = build_service(error=http_error(404, '{"error":"Not found"}', path))

        with pytest.raises(CoolhandAPIError) as caught:
            service.get_model("nope")

        assert caught.value.status == 404
        assert "Model catalog request failed (404)" in str(caught.value)

    def test_a_rate_limited_show_is_a_429(self):
        path = f"{INFERENCE_APIS_ENDPOINT}/some-model"
        service = build_service(error=http_error(429, "Retry later", path))

        with pytest.raises(CoolhandAPIError) as caught:
            service.get_model("some-model")

        assert caught.value.status == 429

    def test_a_non_json_body_raises_without_a_status(self):
        service = build_service("<html>")

        with pytest.raises(CoolhandAPIError, match="not valid JSON") as caught:
            service.search_models()

        assert caught.value.status is None


class TestCoolhandDelegation:
    def test_exposes_the_model_catalog(self, mock_config, reset_global_instance):
        instance = Coolhand(config=mock_config)

        assert isinstance(instance.model_catalog, ModelCatalog)

    def test_the_two_methods_delegate_and_send_the_instance_key(
        self, mock_config, reset_global_instance
    ):
        instance = Coolhand(config=mock_config)
        service = instance.model_catalog

        service._opener = FakeOpener(response=FakeResponse([ENTRY]))
        result = instance.search_models(
            source_api="anthropic-api",
            provider="anthropic",
            model="haiku",
            model_type="chat",
            sort="per_input_cost asc",
            capability=["vision"],
            input_modality="image",
            output_modality=["text"],
            available_for_bakeoff=True,
            include_deprecated=False,
            predicates={"context_window_gteq": 1000},
        )
        assert query_of(service._opener.request) == {
            "q[source_api_eq]": ["anthropic-api"],
            "q[provider_eq]": ["anthropic"],
            "q[model_cont]": ["haiku"],
            "q[model_type_eq]": ["chat"],
            "q[s]": ["per_input_cost asc"],
            "q[context_window_gteq]": ["1000"],
            "capability": ["vision"],
            "input_modality": ["image"],
            "output_modality": ["text"],
            "available_for_bakeoff": ["true"],
            "include_deprecated": ["false"],
        }
        assert result == [ENTRY]
        assert service._opener.request.get_header("X-api-key") == mock_config["api_key"]

        service._opener = FakeOpener(response=FakeResponse(DETAIL))
        assert instance.get_model("a")["slug"] == ENTRY["slug"]
