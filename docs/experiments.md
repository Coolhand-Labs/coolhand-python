# Reading Experiments (A/B Tests)

Coolhand tracks A/B tests ("experiments"): ones it detects in your traffic, bakeoffs, ones
registered over the API or by an admin, and ones Squishling runs on live calls. It scores
each one nightly against its `primary_metric` and records a verdict. `list_experiments`
and `get_experiment` read them back, via `GET /api/v2/experiments` and
`GET /api/v2/experiments/{id}`. They are read-only.

Both require your **private** API key; the public key is rejected with a `401`. The
client is derived from the key, so there is no `client_id` argument.

## Basic Usage

```python
from coolhand import ExperimentService

service = ExperimentService(api_key="your-private-api-key")

result = service.list_experiments(status="running", per=50)
for experiment in result["experiments"]:
    print(experiment["name"], experiment["verdict"])

print(result["pagination"]["total_count"])

experiment = service.get_experiment(result["experiments"][0]["id"])
```

The same two methods hang off the main client:

```python
from coolhand import Coolhand

ch = Coolhand(api_key="your-private-api-key")
result = ch.list_experiments(origin="squishling")
```

## `list_experiments(...)`

All arguments are keyword-only and optional.

| Argument | Type | Notes |
|---|---|---|
| `status` | `"running"` / `"concluded"` / `"cancelled"` | Anything else is a `422` |
| `origin` | `"detected"` / `"bakeoff"` / `"api"` / `"admin"` / `"squishling"` | Anything else is a `422` |
| `kind` | `"model"` / `"temperature"` / `"provider"` / `"mixed"` / `"prompt"` / `"bakeoff"` / `"custom"` | Anything else is a `422` |
| `workload_id` | `str` | Workload hashid, e.g. an `id` from `search_workloads`. One that isn't yours is a `422` |
| `page` | `int` | 1-based |
| `per` | `int` | Page size, default 25, max 100 (both enforced server-side) |

Returns a dict with `experiments` (newest first, by `started_at`) and `pagination`. The
endpoint renders a bare array; `pagination` is read from the `X-Page`, `X-Per-Page`,
`X-Total-Count` and `X-Total-Pages` response headers, in the same shape
`search_templates` returns. The list has no `result`; per-metric scores are only on
`get_experiment`.

Each experiment has `id` (hashid), `key`, `name`, `hypothesis`, `kind`, `origin`,
`status`, `primary_metric`, `workload_id`, `started_at`, `evaluate_at`, `ended_at`,
`evaluated_at`, `verdict` (`"winner"`, `"equivalent"`, `"inconclusive"` or `None`),
`recommended_arm_key` and `arms`. Each arm has `key`, `name`, `role` (`"champion"` or
`"challenger"`), `arm_type`, `template_id` and `declared` (for an arm scored on tagged
logs, the value sent as `declared` on each of its logs to `POST /api/v2/llm_request_logs`;
this SDK cannot declare an experiment arm yet).

## `get_experiment(experiment_id)`

```python
experiment = ch.get_experiment("yepkmpms9kgv")
```

`experiment_id` is the hashid `id` from the list. The response is the list fields plus
`result` (the last evaluation) and `revisions` (a Squishling experiment's challengers,
one per fingerprint, oldest first; empty for other experiments). It raises `ValueError`
before any request if the id is not a non-empty string, or is `.` or `..`.

### Reading an evaluation

`result` is `{}` until the first nightly evaluation has run. After that it has the
`window` of traffic it scored and, in `metrics`, every metric as a dict of arm key to
that arm's score:

```python
from typing import cast

from coolhand import ExperimentArmScore

result = ch.get_experiment(experiment_id)["result"]
metrics = cast(dict[str, dict[str, ExperimentArmScore]], result.get("metrics", {}))
for metric, arms in metrics.items():
    for arm, score in arms.items():
        print(metric, arm, score["value"], score["delta"], score["confidence"],
              score["p_winner"], score["note"])
```

Every score has `n`, `value`, `delta` (against the champion), `z`, `confidence` (`0.9`,
`0.95`, `0.99` or `None`), `p_winner` (the probability the arm is best) and `note` (why
a difference wasn't tested: `needs_participants`, `needs_conversions` or `no_variance`).
Rate metrics (`correctness_pass_rate`, `feedback`, `failures`) add `conversions`;
average metrics (`correctness_score`, `cost`, `latency`) add `mean` and `stddev`.

Both methods return the parsed response unchanged, so fields the server adds later, on
the experiment, in `result` or in a score, reach you without an SDK update. Enum-valued
fields are typed with the values the API documents today, but are not checked at
runtime: a new `kind`, metric or `verdict` comes through as a plain string.

## Errors

Both methods raise `CoolhandAPIError` on any non-2xx response, with the HTTP status on
`.status` and the server's body in the message:

| Status | When |
|---|---|
| `401` | No API key, an invalid key, or the public key |
| `404` | `get_experiment` only: an unknown id, or another client's experiment |
| `422` | `list_experiments` only: a `status`, `origin` or `kind` outside its values, or a `workload_id` that isn't yours |

`.status` is `None` on a transport failure or a body that is not the JSON array/object
the endpoint returns.
