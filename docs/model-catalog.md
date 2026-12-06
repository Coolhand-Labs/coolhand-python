# Searching the Model Catalog

`ModelCatalog` reads Coolhand's public model and pricing catalog: the models Coolhand
knows about, with per-token pricing, context windows and capabilities. On the wire the
resource is `inference_apis` (`GET /api/v2/inference_apis` and `/{slug}`). It is
read-only.

**Auth:** none required, but anonymous callers are limited to **1 request per minute per
IP**. Like the help center, this service can be constructed with no key, and without a
`Coolhand` instance:

```python
from coolhand import ModelCatalog

catalog = ModelCatalog()                  # anonymous
keyed = ModelCatalog(api_key="your-private-key")   # lifts the rate limit
```

- No key is configured: no `X-API-Key` header is sent, and the calls work, limited to 1
  request per minute per IP. Beyond that the server answers `429` ("Rate limit exceeded.
  Maximum 1 request per minute.").
- Only your **private** API key lifts the limit. A public API key does not: it is meant to
  be published, so it cannot prove identity, and the call is still limited.
- A key is sent as `X-API-Key` when `api_key` is passed, else when `COOLHAND_API_KEY` is
  set. A key the server does not recognise is a `401`, raised and not retried anonymously.
- The whole catalog comes back in one call, so cache the result instead of calling
  repeatedly.

A `Coolhand` instance exposes the same methods (`ch.search_models(...)`,
`ch.get_model(...)`) and sends its own key, which lifts the limit only if it is the
private key.

## `search_models(...)`

```python
models = catalog.search_models(
    provider="anthropic",
    capability=["vision", "tool_use"],
    include_deprecated=False,
    sort="per_input_cost asc",
)
```

All arguments are keyword-only and optional. The endpoint is **not paginated**: it
returns the whole matching list, so there is no `page`/`per_page` and no pagination.

| Argument | Type | Sent as |
|---|---|---|
| `source_api` | `str` | `q[source_api_eq]` |
| `provider` | `str` | `q[provider_eq]` |
| `model` | `str` | `q[model_cont]` (substring match) |
| `model_type` | `str` | `q[model_type_eq]` |
| `sort` | `str` | `q[s]`, e.g. `"per_input_cost asc"` |
| `capability` | `str` or `list[str]` | `capability`, comma-joined |
| `input_modality` | `str` or `list[str]` | `input_modality`, comma-joined |
| `output_modality` | `str` or `list[str]` | `output_modality`, comma-joined |
| `available_for_bakeoff` | `bool` | `available_for_bakeoff=true\|false` |
| `include_deprecated` | `bool` | `include_deprecated=true\|false` (the server includes deprecated models by default; `False` hides them) |
| `predicates` | `dict` | each `key: value` as `q[<key>]=<value>` |

`None` omits an argument; `False` is sent as `false`. `predicates` is the escape hatch
for any other [Ransack](https://github.com/activerecord-hackery/ransack) predicate:

```python
catalog.search_models(predicates={"per_input_cost_lt": 0.000001, "context_window_gteq": 200000})
```

The fields the server lets you filter and sort on are `source_api`, `model`,
`display_name`, `provider`, `deprecated_at`, `updated_at`, `per_input_cost`,
`per_output_cost`, `per_input_cost_batch`, `per_output_cost_batch`,
`per_cached_input_cost`, `per_reasoning_output_cost`, `slug`, `model_type`, `size_tier`,
`context_window`, `max_output_tokens`, `weights_access`, `weights_license` and
`knowledge_cutoff`. Anything else is a `400`.

### Return value

A `list[ModelCatalogEntry]`. A `ModelCatalogEntry` is a `TypedDict` with `total=False`:
the fields below are the ones the SDK knows about, and the server may send more. Every
row carries its `slug`, so a search result goes straight into `get_model`:

```python
models = catalog.search_models(provider="anthropic")
detail = catalog.get_model(models[0]["slug"])
```

```python
{
    "slug": "anthropic-claude-haiku-5-5",
    "source_api": "anthropic",
    "provider": "anthropic",
    "context_window": 200000,
    "per_input_cost_per_token": 1e-06,     # USD
    "per_output_cost_per_token": 5e-06,    # USD
    ...
}
```

## `get_model(slug)`

```python
model = catalog.get_model("anthropic-claude-haiku-5-5")
model["per_input_cost_per_token"]
model["pricing_tiers"]
```

Returns a `ModelDetail`: the listing fields plus the full record, including batch and
reasoning costs, `pricing_tiers`, `edge_model`, `downstep_model` and `history`. Raises
`ValueError` before any request if `slug` is blank or a bare `.`/`..`. An unknown slug
raises `CoolhandAPIError` with `status == 404`.

## Errors

Both methods raise `CoolhandAPIError` on any failure, with the HTTP status on `.status`:

| Status | When |
|---|---|
| `400` | A filter the server rejects (an unknown ransack field or predicate) |
| `401` | A key the server does not recognise |
| `404` | An unknown slug (`get_model`) |
| `429` | The anonymous rate limit (1 request per minute per IP) was exceeded; wait a minute, or send your private key |

`.status` is `None` on a transport failure or a body that is not the expected JSON.

## Verifying against a live server

`tests/live/test_model_catalog_live.py` runs against a real server with no key:

```bash
COOLHAND_LIVE_BASE_URL=http://127.0.0.1:3111 uv run --all-extras pytest tests/live/test_model_catalog_live.py
```

It makes a handful of anonymous requests, so against a server that enforces the 1-per-minute anonymous limit it will hit a `429`.
