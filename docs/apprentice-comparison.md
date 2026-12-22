# Comparing a Squishling Apprentice With Its Ruby Implementation

`get_apprentice_comparison` compares a Squishling method run in apprentice mode (an LLM
shadowing the Ruby implementation, the champion, which still answers every call) with the
champion, using what people did with the champion's answers. It is read-only, via
`GET /api/v2/apprentice_comparisons`.

It requires your **private** API key. The public key is refused with a `401`.

## Basic Usage

```python
from coolhand import ApprenticeComparisonService

service = ApprenticeComparisonService(api_key="your-private-api-key")

result = service.get_apprentice_comparison(
    workload_id="xwjm0lgsdmy4",
    category="unresolved_disagreement",
    per=50,
)
result["summary"]["comparison"]["verdict"]  # "insufficient_data" | "no_difference" | ...
```

The same method hangs off the main client:

```python
from coolhand import Coolhand

ch = Coolhand(api_key="your-private-api-key")
result = ch.get_apprentice_comparison()
```

| Option | Type | Notes |
|---|---|---|
| `workload_id` | `str` | Workload hashid. An unknown workload is a `422`. |
| `since` | `datetime \| str` | Start of the window. Default: 30 days before `until`. |
| `until` | `datetime \| str` | End of the window. Default: now. `since` must be before `until`, at most 180 days apart. |
| `category` | `ApprenticeComparisonCategory` | Filters `examples` only; `summary` is unaffected. An unknown value is a `422`. |
| `answer_key` | `str` | The answer field compared. Default: the first field ending in `_id`. |
| `page` | `int` | Page of `examples`. |
| `per` | `int` | Examples per page (default 25, max 100). Sent as `per`, not `per_page`. |

A `datetime` is sent as ISO8601 UTC (naive means UTC); a string is passed through for the
server to validate. Only the options you set are sent.

### Return value

An `ApprenticeComparisonResponse` dict:

- `summary`: `answer_key`, `window` (`from`, `to`), `calls`, `calls_without_answer_key`,
  `agreement_rate`, `disagreements`, `label_coverage`, `truncated` (the server's call cap
  was hit, so `summary` covers only the newest calls), `counts` (calls per category),
  `comparison` (the server's paired exact sign test: `apprentice_right`, `champion_right`,
  `legacy_apprentice_right`, `decisive`, `min_decisive`, `p_value`, `verdict`), and the
  open-ended `by_champion_answer` and `by_apprentice_confidence` breakdowns. The verdict is
  computed by the server, never by the SDK.
- `examples`: one page of calls (`log_id`, `call_id`, `created_at`, `category`, `agree`,
  `apprentice_answer`, `champion_answer`, `apprentice_confidence`, `human_answer`,
  `evidence`, `human_feedback_id`).
- `pagination`: read from the `X-Page` / `X-Per-Page` / `X-Total-Count` / `X-Total-Pages`
  headers, which count `examples`, not `summary`.

A window with no apprentice calls is a normal result with `summary["calls"] == 0` and no
examples.

## Errors

Raises `CoolhandAPIError` on any non-2xx response, with the HTTP status on `.status` and
the server's body in the message:

| Status | When |
|---|---|
| `401` | No API key, an invalid key, or the public key |
| `422` | Unknown `category` or `workload_id`, or a bad window. Body: `{"errors": {field: [messages]}}` |
| `504` | The comparison timed out. Shorten the window or pass `workload_id` |

`.status` is `None` on a transport failure or a body that is not a JSON object.
`ValueError` is raised before any request if `since` or `until` is neither a `datetime`
nor a string.
