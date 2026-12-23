"""Read-only access to the Coolhand model and pricing catalog.

Wraps `GET /api/v2/inference_apis` and `GET /api/v2/inference_apis/{slug}`: the models
Coolhand knows about, with their per-token pricing and capabilities. The endpoints are
public, so these reads need no API key, but anonymous callers are limited to 1 request
per minute per IP. The whole catalog comes back in one call, so cache the result.
"""

from collections.abc import Mapping
from typing import cast

from ._read_service import (
    QueryValue,
    ReadService,
    _encode_path_id,
    _with_query,
)
from .types import ModelCatalogEntry, ModelDetail

INFERENCE_APIS_ENDPOINT = "/api/v2/inference_apis"


def _comma_joined(value: str | list[str] | None, name: str) -> str | None:
    """Render a str-or-list filter as the comma-joined list the server expects."""
    if value is None:
        return None
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, (list, tuple)) or not all(
        isinstance(item, str) for item in items
    ):
        raise ValueError(f"search_models: {name} must be a string or a list of strings")
    joined = ",".join(item.strip() for item in items if item.strip())
    return joined or None


class ModelCatalog(ReadService):
    """Search the Coolhand model catalog, with or without an API key.

    Anonymous callers are limited to 1 request per minute per IP (`429` beyond that).
    Only a **private** API key lifts the limit; a public key does not. A key, from
    `api_key` or else `COOLHAND_API_KEY`, is sent as `X-API-Key`; with no key, no header
    is sent.

    Example:
        >>> from coolhand import ModelCatalog
        >>> catalog = ModelCatalog()
        >>> models = catalog.search_models(provider="anthropic", capability="vision")
        >>> detail = catalog.get_model(models[0]["slug"])
    """

    _resource_label = "Model catalog"
    _keyless = True

    def search_models(
        self,
        *,
        source_api: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        model_type: str | None = None,
        sort: str | None = None,
        capability: str | list[str] | None = None,
        input_modality: str | list[str] | None = None,
        output_modality: str | list[str] | None = None,
        available_for_bakeoff: bool | None = None,
        include_deprecated: bool | None = None,
        predicates: Mapping[str, QueryValue] | None = None,
    ) -> list[ModelCatalogEntry]:
        """List models, optionally filtered. The endpoint is not paginated.

        Args:
            source_api: Exact match on the serving API (`q[source_api_eq]`).
            provider: Exact match on the provider (`q[provider_eq]`).
            model: Substring match on the model name (`q[model_cont]`).
            model_type: Exact match on the model type (`q[model_type_eq]`).
            sort: Ransack sort, e.g. `"per_input_cost asc"` (`q[s]`).
            capability: One capability or a list; sent comma-joined.
            input_modality: One input modality or a list; sent comma-joined.
            output_modality: One output modality or a list; sent comma-joined.
            available_for_bakeoff: Restrict to (or exclude) bake-off models.
            include_deprecated: Left unset the server includes deprecated models;
                `False` hides them and is sent as given.
            predicates: Any other Ransack predicate, sent as `q[<key>]=<value>`, e.g.
                `{"per_input_cost_lt": 0.000001}`. Ransackable fields: `source_api`,
                `model`, `display_name`, `provider`, `deprecated_at`, `updated_at`,
                `per_input_cost`, `per_output_cost`, `per_input_cost_batch`,
                `per_output_cost_batch`, `per_cached_input_cost`,
                `per_reasoning_output_cost`, `slug`, `model_type`, `size_tier`,
                `context_window`, `max_output_tokens`, `weights_access`,
                `weights_license` and `knowledge_cutoff`.

        Raises:
            ValueError: If `capability` or a modality is not a string or a list of
                strings, before any request is made.
            CoolhandAPIError: On a non-2xx response, with `status` set (`400` for a bad
                filter, `429` once the anonymous limit of 1 request per minute is
                exceeded). Also raised, with `status` left `None`, on a transport
                failure or a body that is not the JSON array this endpoint returns.
        """
        filters: dict[str, QueryValue] = {
            "q[source_api_eq]": source_api,
            "q[provider_eq]": provider,
            "q[model_cont]": model,
            "q[model_type_eq]": model_type,
            "q[s]": sort,
        }
        for key, value in (predicates or {}).items():
            filters[f"q[{key}]"] = value
        filters.update(
            {
                "capability": _comma_joined(capability, "capability"),
                "input_modality": _comma_joined(input_modality, "input_modality"),
                "output_modality": _comma_joined(output_modality, "output_modality"),
                "available_for_bakeoff": available_for_bakeoff,
                "include_deprecated": include_deprecated,
            }
        )
        base = f"{self.config['base_url']}{INFERENCE_APIS_ENDPOINT}"
        url = _with_query(base, filters)

        body, _ = self._get_json_array(url, "Model catalog")

        models = cast(list[ModelCatalogEntry], body)
        self._log(f"Fetched {len(models)} model(s)")
        return models

    def get_model(self, slug: str) -> ModelDetail:
        """Fetch one model by slug: pricing, batch and reasoning costs, tiers, history.

        Args:
            slug: The model's `slug`, as returned by `search_models`.

        Raises:
            ValueError: If `slug` is blank, not a string, or a relative path segment,
                before any request is made.
            CoolhandAPIError: On a non-2xx response, with `status` set (`404` for an
                unknown slug, `429`).
        """
        encoded = _encode_path_id(slug, "slug", "get_model")
        url = f"{self.config['base_url']}{INFERENCE_APIS_ENDPOINT}/{encoded}"

        body, _ = self._get_json_object(url, "Model")
        return cast(ModelDetail, body)
