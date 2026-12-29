# Feedback API

Collect user feedback on LLM responses to improve your AI outputs. The Feedback API lets you capture sentiment ratings, explanations, and human-corrected outputs.

> **Frontend widget:** For browser-based feedback collection, see [coolhand-js](https://github.com/Coolhand-Labs/coolhand-js) — a lightweight JavaScript widget that captures actionable user feedback on any AI output.

## Basic Usage

```python
from coolhand import Coolhand

ch = Coolhand(api_key='your-api-key')

# Positive feedback linked by log ID (most reliable)
ch.create_feedback({
    'llm_request_log_id': 'abc123def456',  # hashid from a prior response; a raw integer FK also still works
    'sentiment': 'like',
    'explanation': 'Clear and accurate answer.',
})

# Negative feedback with a human correction
ch.create_feedback({
    'original_output': 'The capital of France is London.',
    'sentiment': 'dislike',
    'revised_output': 'The capital of France is Paris.',
    'explanation': 'Factually wrong.',
})
```

Or via the global convenience function after `import coolhand`:

```python
import coolhand

coolhand.create_feedback({
    'sentiment': 'like',
    'explanation': 'Great response!',
})
```

The result is typed as `FeedbackResponse`, which declares an optional `reference_number` (a short reference to quote when following up on a report). The Coolhand API does not return it yet, so treat it as absent for now (`result.get('reference_number')`); the field name is a proposal and may change once the server settles on one.

## Async Usage

Inside an event loop (e.g. an async web handler), use `acreate_feedback` instead of `create_feedback` so the HTTP call doesn't block the loop:

```python
result = await ch.acreate_feedback({
    'llm_request_log_id': 'abc123def456',
    'sentiment': 'like',
})
```

It accepts the same fields and returns the same result as `create_feedback` — the only difference is that it `await`s instead of blocking. The global `coolhand.acreate_feedback(...)` convenience function is also available, mirroring `coolhand.create_feedback(...)`.

`acreate_feedback` offloads its blocking HTTP call via `asyncio.to_thread`, which runs on the event loop's shared default thread pool — the same pool Python uses for DNS resolution and any other `to_thread` calls your own code makes. Each call can block for up to 10 seconds against a slow or unreachable backend, so a burst of concurrent `acreate_feedback` calls under a persistent outage could temporarily starve that shared pool. This is unlikely to matter at typical feedback volumes; if you're submitting feedback at high concurrency, keep that shared-pool contention in mind.

---

## Field Reference

All fields are optional. Use at least one **Matching Field** to link feedback to its originating LLM request.

### Matching Fields

These fields identify which LLM request the feedback refers to. Use the most specific one available.

| Field | Match type | Description |
|---|---|---|
| `llm_request_log_id` | Exact | Hashid returned when the original request was logged (a raw integer FK is also still accepted for backward compatibility). Most reliable. |
| `llm_provider_unique_id` | Exact | The provider's own request ID (e.g. `x-request-id` from Anthropic or OpenAI). |
| `client_unique_id` | Exact | Your own internal identifier for the request (e.g. a database row ID). |
| `original_output` | Fuzzy | The raw text the LLM produced. Used for fuzzy matching when no ID is available — less reliable. |

### Quality Signals

| Field | Signal strength | Description |
|---|---|---|
| `revised_output` | ⭐ Best | The human-corrected version of the LLM output. Highest-value signal for quality improvement. |
| `explanation` | Medium | Free-text reason the response was good or bad. |
| `sentiment` | Low–Medium | `"like"`, `"dislike"`, or `"neutral"`. **Preferred** over the deprecated `like` boolean. |
| `like` | Low (deprecated) | Boolean: `true` = like, `false` = dislike. Auto-converted to `sentiment` before submission. Use `sentiment` instead. |

### Attribution Fields

| Field | Description |
|---|---|
| `creator_unique_id` | ID of the user providing feedback (for per-user quality tracking). |
| `creator_type` | Who submitted the feedback: `"human"`, `"agent"`, or `"unknown"`. |
| `workload_hashid` | Associate feedback with a specific workload in the Coolhand dashboard. |
| `collector` | Override the SDK-generated collector string (advanced — rarely needed). |

---

## Sentiment Values

| Value | Meaning |
|---|---|
| `"like"` | The response was helpful / correct |
| `"dislike"` | The response was unhelpful / wrong |
| `"neutral"` | Neither good nor bad (e.g. factual but irrelevant) |

The deprecated `like: bool` field is still accepted and automatically converted:

| `like` (bool) | Equivalent `sentiment` |
|---|---|
| `True` | `"like"` |
| `False` | `"dislike"` |

---

## Global Convenience Function

When Coolhand is initialized via environment variable (`COOLHAND_API_KEY`), the global `create_feedback` function is available without instantiating a client:

```python
import coolhand

coolhand.create_feedback({
    'sentiment': 'dislike',
    'original_output': 'The original LLM response.',
    'revised_output': 'The corrected version.',
    'explanation': 'Response was off-topic.',
    'creator_unique_id': 'user-42',
})
```
