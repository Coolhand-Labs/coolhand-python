# Reading Optimizations (List + Get)

An optimization is one of Coolhand's recommendations for cheaper, faster or better prompts and
workflows. `list_optimizations` and `get_optimization` read them back, via
`GET /api/v2/optimizations` and `GET /api/v2/optimizations/{id}`. They are read-only; linking
feedback to an optimization is separate, see [feedback-links.md](./feedback-links.md).

Both require your **private** API key; the public key is rejected with a `401`. The client is
derived from the key, so there is no `client_id` argument.

## Basic Usage

```python
from coolhand import OptimizationService

service = OptimizationService(api_key="your-private-api-key")

result = service.list_optimizations(status="proposed", sort_by="impact_desc")
for optimization in result["optimizations"]:
    print(optimization["title"], optimization["impact"])

print(result["pagination"]["total_count"])

detail = service.get_optimization(result["optimizations"][0]["id"])
print(detail.get("agent_instructions"))
```

The same two methods hang off the main client:

```python
from coolhand import Coolhand

ch = Coolhand(api_key="your-private-api-key")
result = ch.list_optimizations(status="completed")
```

## `list_optimizations(...)`

All arguments are keyword-only and optional; unset ones are not sent.

| Argument | Type | Notes |
|---|---|---|
| `status` | `"draft"` / `"proposed"` / `"dismissed"` / `"completed"` / `"queued"` | Only optimizations in this status |
| `optimization_type` | `"improvement"` / `"suggestion"` / `"setup"` / `"error_fix"` / `"operational"` / `"wildcard_report"` | Only this type |
| `category` | `"cost_reduction"` / `"quality_improvement"` / `"maintenance"` / `"feature_suggestion"` / `"best_practices"` / `"model_deprecation"` / `"system_one_migration"` / `"task_decomposition"` / `"runtime_tool_install"` | Only this category |
| `template_id` | `str` | Only optimizations on this template (hashid) |
| `workload_id` | `str` | Only optimizations on templates in this workload (hashid) |
| `optimization_id` | `str` | Only this optimization (hashid) |
| `search` | `str` | Case-insensitive substring match against title, analysis or plan |
| `days_back` | `int` | Created (or reopened) within this many days |
| `sort_by` | `"impact_desc"` / `"complexity_asc"` / `"created_at_desc"` | Sort order; default `impact_desc`, highest impact first |
| `page` | `int` | 1-based |
| `per` | `int` | Page size, default 25, max 100 (both enforced server-side) |

Returns a dict with `optimizations` and `pagination`. The endpoint renders a bare array;
`pagination` is read from the `X-Page`, `X-Per-Page`, `X-Total-Count` and `X-Total-Pages`
response headers, in the same shape `search_templates` returns.

## `get_optimization(optimization_id)`

```python
optimization = ch.get_optimization("a1b2c3")
if optimization["status"] == "proposed":
    print(optimization["agent_instructions"])
```

`optimization_id` is the hashid from the list. The response has the list shape plus
`agent_instructions`, a markdown brief, only while `status` is `"proposed"`. It raises
`ValueError` before any request if the id is blank or a bare `.` / `..`, and percent-encodes
the id as a single path segment.

## Fields

Always present: `id`, `title`, `status`, `optimization_type`, `created_at` (ISO 8601 UTC), and
the nullable `category`, `complexity` (`low_complexity`, `medium_complexity` or
`high_complexity`), `impact` (`low_impact`, `medium_impact` or `high_impact`), `client_name`,
`template_id`, `template_name` and `workload_name` (`None` when unknown).

The rest are **omitted, never `None`**, when they do not apply, so read them with `.get(...)`
or test for the key:

| Field | Present when |
|---|---|
| `optimization_thesis` | the optimization has one |
| `dismissal_explanation`, `reason_code`, `dismissed_by` | it was dismissed with an explanation, a reason code (`not_relevant`, `already_done`, `wrong_analysis`, `insufficient_context`, `too_risky`, `not_now` or `other`), or by a known person |
| `dismissed_at` | `status` is `"dismissed"` (ISO 8601 UTC) |
| `reopen_explanation`, `reopened_at` | it was reopened once |
| `warnings` | something needs a reviewer's attention, e.g. feedback linked from another workload. Each has `kind`, `message` and `created_at`; the rest depends on `kind` (`cross_workload_link` adds `reason`, `feedback_ids` and `feedback_workload_ids`, `pr_closed_unmerged` adds `pr_url`), and new kinds can appear |
| `pr_number`, `pr_url` | a pull or merge request is linked |
| `assignment` | a proposed optimization someone says they are working on: `{assigned_to, assigned_at, days_ago, stale, work_item_url?}`. It is only a hint; when `stale` is `True` it has gone unresolved for 7 days or more, so check before relying on it |
| `completion_note`, `completed_by` | a completion note exists, or a known person completed it |
| `work_item_url` | `status` is `"completed"` and one was recorded |
| `completion_source` | `status` is `"completed"`: `detected` (seen in LLM traffic), `fixed_by_client` (an agent or person reported it, or the fix was found already merged in your repository), `merged_change_suggestion` (a Coolhand change suggestion was merged) or `manual` |
| `completed_at` | `status` is `"completed"` (ISO 8601 UTC) |

`dismissed_by`, `completed_by` and `assignment["assigned_to"]` are `{name, type}` where `type`
is `"user"` or `"coolhand"`.

## Errors

Both methods raise `CoolhandAPIError` on any non-2xx response, with the HTTP status on
`.status`:

| Status | When |
|---|---|
| `401` | No API key, an invalid key, or the public key |
| `404` | `get_optimization`: unknown id or another client's. `list_optimizations`: an `optimization_id`, `template_id` or `workload_id` that is not yours (looks the same as not existing) |
| `422` | `list_optimizations` only: an invalid `sort_by`, `status`, `optimization_type`, `category` or `days_back` |
| `504` | A query exceeded the server's statement timeout. Retryable: narrow the filters |

`.status` is `None` on a transport failure or a body of the wrong JSON type.
