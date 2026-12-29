# Experiments (A/B Tests)

Coolhand tracks A/B tests ("experiments"): ones it detects in your traffic, ones you register over
the API, and ones Squishling runs on live calls. Coolhand scores each one nightly against its
`primary_metric` and records a verdict. The SDK covers three parts:

- **Register, read and end** experiments with your **private** API key.
- **The experiment event service** (`Coolhand.experiments`): sends Squishling-style registrations,
  exposures and endings in batches with the ingest (public) key. `experiment_status`, which also
  works with the ingest key, checks whether an experiment should still run.
- **Experiment tags** on captured logs, so an arm can be scored on the calls you tag with it.

## Register, read and end (private API key)

```python
from datetime import datetime, timezone

from coolhand import Coolhand

ch = Coolhand(api_key="your-private-api-key")

experiment = ch.register_experiment(
    key="checkout-copy",
    name="Shorter checkout copy",
    hypothesis="Shorter copy gets better feedback",
    primary_metric="feedback",
    evaluate_at=datetime(2026, 12, 21, tzinfo=timezone.utc),
    arms=[
        {"key": "control", "role": "champion", "template_id": "tmpl_hashid"},
        {"key": "short", "role": "challenger"},  # scored on the logs you tag with it
    ],
)

result = ch.list_experiments(status="running", per=50)  # {"experiments", "pagination"}
by_key = ch.get_experiment_by_key("checkout-copy")
same = ch.get_experiment(experiment["id"])
ch.update_experiment(experiment["id"], status="concluded")
```

| Method | Endpoint | Notes |
|---|---|---|
| `list_experiments(*, status, origin, kind, workload_id, q, page, per)` | `GET /api/v2/experiments` | `q` is a case-insensitive substring of the key or name (blank is ignored). `per` is at most 100. Returns `{"experiments", "pagination"}`, pagination read from the `X-*` headers. |
| `get_experiment(experiment_id)` | `GET /api/v2/experiments/{id}` | Adds `result` (the last evaluation), `revisions` and each arm's `live` traffic. |
| `get_experiment_by_key(key)` | `GET /api/v2/experiments/by_key/{key}` | Each `/`-separated part of the key is URL-encoded on its own (`a#b/c` → `a%23b/c`). A key with an empty, `.` or `..` part (`a/`, `a//b`, `a/../b`) can't be put in that path, so it raises `ValueError` before sending. |
| `register_experiment(*, key, name, evaluate_at, arms, ...)` | `POST /api/v2/experiments` | 2-10 `arms`, exactly one `champion`. Only the fields given are sent; a `datetime` (naive means UTC) is sent as ISO-8601 UTC. |
| `update_experiment(experiment_id, *, ...)` | `PATCH /api/v2/experiments/{id}` | `name`, `hypothesis`, `primary_metric`, `evaluate_at`, or `status="concluded"`/`"cancelled"`. Only the fields given are sent; with none, it raises `ValueError` before sending. An ended test can't be reopened. |

The request bodies use the wire's field names (`evaluate_at`, `template_id`). Every method raises
`CoolhandAPIError` with `.status` on a non-2xx response: `401` for a missing, invalid or public key,
`404` for an unknown id or key (or another client's), and `422` (`{"errors": {field: [messages]}}`)
for an invalid filter or body. They are also on `ExperimentService`, which takes the same config as
the other services.

An arm registered without a template is scored on tagged logs: send its `declared["experiment"]`
value (on the arm in the response) as the experiment tag on its calls; see below.

### Live traffic per arm

On the detail view (`get_experiment`, `get_experiment_by_key` with the private key, and what
`register_experiment` and `update_experiment` return) every arm has a `live` dict: its traffic so
far, counted from its logs the way the next score will count them. The list does not carry it.

```python
for arm in ch.get_experiment(experiment["id"])["arms"]:
    live = arm["live"]
    print(arm["key"], live["calls"], live["failures"],
          live["cost"]["mean"], live["latency_ms"]["mean"], live["latency_ms"]["coverage"])
```

`live` has `as_of` (when it was computed), `exposures` (what Squishling reported for the arm:
`None` unless the experiment comes from Squishling, `0` for registered but none received yet),
`first_exposure_at` and `latest_exposure_at` (both nullable), `calls`, `failures`, and `cost` and
`latency_ms`, each `{"n", "total", "mean", "coverage"}`. `n` counts successful calls with a price or
a latency; `total` and `mean` are `None` when there are none; `coverage` is the share (0 to 1) of
the arm's successful calls that carry the value, `None` when there are no successful calls. A low
`coverage` means the value is not being captured on every call. Fields the server adds later are
returned as they are. To list the logs behind an arm, pass its `declared["experiment"]` values to
`search_logs(experiment_key=..., experiment_arm=...)`.

### Reading an evaluation

`result` on the detail is `{}` until the first nightly evaluation has run. After that it has
the `window` of traffic it scored and, in `metrics`, every metric as a dict of arm key to that
arm's score:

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
`0.95`, `0.99` or `None`), `p_winner` (the probability the arm is best) and `note` (why a
difference wasn't tested: `needs_participants`, `needs_conversions` or `no_variance`). Rate
metrics (`correctness_pass_rate`, `feedback`, `failures`) add `conversions`; average metrics
(`correctness_score`, `cost`, `latency`) add `mean` and `stddev`. The types are
`ExperimentResult`, `ExperimentResultMetrics`, `ExperimentArmScore`, `ExperimentRateScore` and
`ExperimentAverageScore`.

The reads return the parsed response unchanged, so fields the server adds later, on the
experiment, in `result` or in a score, reach you without an SDK update. Enum-valued fields
(`ExperimentStatus`, `ExperimentKind`, `ExperimentVerdict` and the like) are typed with the
values the API documents today but are not checked at runtime: a new `kind`, metric or
`verdict` comes through as a plain string.

## The experiment event service (ingest key)

`ch.experiments`, the experiment event service (not `ExperimentService`, which holds the
private-key methods above), takes Squishling's experiment events and sends them to
`POST /api/v2/experiment_events` with the key the SDK is configured with. The ingest key is enough.

```python
ch.experiments.register({"type": "experiment.registered", "experiment_key": key, ...})
ch.experiments.expose({"type": "experiment.exposure", "experiment_key": key, ...})
ch.experiments.ended({"type": "experiment.ended", "experiment_key": key, ...})

ch.flush()  # hands pending events to the background worker; shutdown() waits for it
```

- Each method serializes the event and queues it on the caller's thread, then returns; **nothing
  ever raises**. The event's `type` must match the method, and the event must be JSON-serializable
  (`datetime` values are sent as ISO-8601 UTC), or it is dropped with a warning. A later change to
  your dict is not sent.
- An event over the server's 128KB (131,072-byte) per-event limit is dropped with a warning
  naming it, rather than uploaded only to be rejected; the rest are unaffected. Its size is never
  counted larger than the server counts it, so an event the server would accept is never dropped:
  control characters the server strips (all but tab, newline and carriage return), `null`s in
  lists and repeated keys are left out, and non-ASCII characters and floats are counted at their
  shortest. An event the server counts larger (it escapes `<`, `>` and `&`, for example) can still
  be sent and rejected, with the usual rejection warning.
- **What is redacted.** Free-form, caller-supplied content gets the same redaction as captured
  logs, on your thread before the event is queued: everything but the fields the server validates
  by shape, so `challenger` (including `settings`), `hypothesis`, `name`, `unit`, `facts` and any
  field the SDK doesn't know. In those, a value under a credential-named key (`api_key`,
  `client_secret`, `authorization`, `password`, `token`, ...) becomes `[REDACTED]`, as does the
  value of a credential-named header under `headers`; numbers, booleans and `null` are kept, so
  `max_tokens` and `temperature` read as sent. A key counts when a whole word of its name is a
  credential word (`api_key`, `apiKey`, `clientSecret`), not when it merely contains one
  (`top_keywords`, `tokenizer` are kept); a bare `key` or `primary_key` is masked, since it
  can't be told apart. Strings are scrubbed as prose: URLs lose query secrets (`?api_key=...`)
  and `user:pass@`, and `Bearer` tokens, `sk-` style keys and credential-named pairs
  (`api_key=...`, `api_key: ...`, `"token": "..."`, `password: ...`) are masked, while ordinary
  sentences ("Cost per token: lower", "a basic instructions prompt") are left as written. Keys, shapes and the structural fields (`type`,
  `experiment_key`, `fingerprint`, `call_id`, `arm`, timestamps, `traffic_percent`, ...) are never
  altered, and the 128KB limit below is measured on the redacted event. It is pattern-based, so
  it won't catch a secret with no credential name or recognizable shape (a bare token in a field
  called `note`); keep those out of events. If redaction fails (content nested deeper than 100
  levels, say), the event is dropped with a warning rather than sent unredacted. Redaction is
  bounded so it can't stall your thread: an event over 768KB serialized is dropped before any
  scrubbing; a string over 16KiB that could hold a secret (it has a `:`, an `=`, `k-`, or `bearer`
  in it) is replaced by `[REDACTED]` unscanned, and so is each string past the first 128KB of
  scanned characters in one event. Such masking never brings an event over the 128KB limit back
  under it; that event is dropped.
- Events go out on the same background worker as captured logs, one batch at a time and taking
  turns with the logs waiting, so a slow experiment endpoint can't hold captured logs back. Events
  queued while a batch is in flight go out together: up to 500 per request, at most 50 of them
  registrations and endings (the rest wait for the next request), and under the 10MB body limit.
- A network error, `429` or `5xx` is retried once after a second. The server dedupes exposures and
  endings and upserts registrations, so a resent batch is safe. Any other failure drops the batch
  and is logged as an error.
- The server answers with one result per event; each `rejected` one is logged as a warning, named
  by its `type`, `experiment_key` and `call_id` (exposures) or `fingerprint`. The rest of the batch
  is unaffected.
- At most 10,000 events are held, within the `max_queued_bytes` budget shared with captured logs;
  past either, new events are dropped with one warning until the queue drains.
- With `auto_submit` (the default) events are handed to the worker as they are queued; otherwise
  on `flush()`. `shutdown()`, which also runs at process exit, waits up to 5 seconds for them. While
  Coolhand is unreachable each batch can take two `request_timeout`s before it is dropped.
- Without an API key, events are discarded.

The event fields are in the API reference (`Report Experiment Events`) and in the
`ExperimentRegisteredEvent`, `ExperimentExposureEvent` and `ExperimentEndedEvent` types.

### Should it still run?

```python
status = ch.experiment_status("TicketTriage#call/haiku_is_enough")
if status is None or status["status"] != "running":
    ...  # use the champion
```

`experiment_status(key)` reads `GET /api/v2/experiments/by_key/{key}` and returns `{key, status,
started_at, evaluate_at, ended_at, revisions}`, where each revision (one per fingerprint) has its
own `status`. It works with either key; with the ingest key the server answers only for experiments
Squishling reported. It returns `None` for an unknown key, any error or a timeout, and never raises.
The whole call has a total deadline of 5 seconds (or `request_timeout`, if lower), covering DNS,
connecting and reading, so a server that answers a byte at a time cannot hold the caller longer.
The request runs on a daemon thread; at the deadline the caller gets `None` and one warning is
logged, and the thread ends itself at the same deadline (it reads the body in small chunks against
it), so a server that drips a byte at a time cannot keep threads alive. Two things can still hold a
thread past the deadline: a DNS lookup that hangs (Python cannot interrupt one) and a server that
drips the response headers. Until it ends, a request is not repeated for that key, and at most 16
run at once in the whole process, so a hung API cannot pile up threads.
Each answer is cached per key for 60 seconds (the server's `Cache-Control: max-age`); a 404,
timeout or other failure for 5 seconds. Concurrent calls for one key, from any thread, share a
request. `aexperiment_status` runs it on a worker thread for `asyncio` callers.

The example above treats `None` as "use the champion", the cautious choice, since `None` can't
tell an unknown key from a failure. Squishling instead keeps running on a 404. To do the same, so
an experiment you have just reported keeps running before the server knows it, stop only when
`status is not None and status["status"] != "running"`; that also keeps it running through a
timeout or error.

## Experiment tags on captured logs

Declare the arm a call ran under with `with_context`; every log captured inside is sent with
`declared.experiment = {key, arm, fingerprint}`, even with no workload or template declared.

```python
from coolhand import with_context

with with_context(
    experiment={
        "key": "TicketTriage#call/haiku_is_enough",
        "arm": "challenger",
        "fingerprint": "3f9a1c2b4d5e",
    }
):
    anthropic_client.messages.create(...)
```

See [Declared Workloads and Templates](./declared-workloads.md#experiment-tags) for the rules.
