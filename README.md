# Coolhand Python

[![PyPI version](https://badge.fury.io/py/coolhand.svg)](https://badge.fury.io/py/coolhand)

Monitor and log LLM API calls from OpenAI, Anthropic, Google Gemini, GitHub Copilot, Vertex AI, OpenRouter, OpenCode, Cloudflare AI Gateway, ElevenLabs, DeepSeek, Mistral, Perplexity, xAI, Cohere, Amazon Bedrock, Ollama, and more — including pydantic-ai and Dramatiq — to the Coolhand analytics platform.

> **Python 3.8 and 3.9 support deprecated**: As of v0.4.0, coolhand requires Python 3.10 or later. Python 3.8 reached end-of-life in October 2024 and 3.9 in October 2025. If you are on an older Python version, pin to `coolhand<0.4.0`.

## Installation

```bash
pip install coolhand
```

## Getting Started

1. **Get API Key**: Visit [coolhandlabs.com](https://coolhandlabs.com/) to create a free account
2. **Install**: `pip install coolhand`
3. **Configure**: Set `COOLHAND_API_KEY` and `import coolhand` in your app
4. **Deploy**: Your AI calls are now automatically monitored!

## Quick Start

### Automatic Global Monitoring

**Set it and forget it! Monitor ALL AI API calls across your entire application with minimal configuration.**

```python
import coolhand  # Auto-initializes and starts monitoring

# That's it! ALL AI API calls are now automatically monitored:
# ✅ OpenAI SDK calls
# ✅ Anthropic API calls
# ✅ Google Gemini API calls
# ✅ GitHub Copilot SDK calls
# ✅ ANY library making AI API calls via httpx or httpx2

# Your existing code works unchanged:
from openai import OpenAI
client = OpenAI()
response = client.chat.completions.create(
    model="gpt-4",
    messages=[{"role": "user", "content": "Hello!"}]
)
# The request and response have been automatically logged to Coolhand!
```

**Why Automatic Monitoring:**
- **Zero refactoring** - No code changes to existing services
- **Complete coverage** - Monitors all AI libraries using httpx or httpx2 automatically
- **Security built-in** - Automatic credential sanitization
- **Performance optimized** - Negligible overhead via async logging
- **Future-proof** - Automatically captures new AI calls added by your team

## Configuration

### Environment Variables

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `COOLHAND_API_KEY` | Yes | - | Your Coolhand API key for authentication |
| `COOLHAND_BASE_URL` | No | `https://coolhandlabs.com` | Override the API host (self-hosted deployments) |
| `COOLHAND_SILENT` | No | `true` | Set to `false` for verbose logging output |

### Manual Configuration

```python
from coolhand import Coolhand

coolhand_client = Coolhand(
    api_key='your-api-key',
    silent=False,  # Enable verbose logging
)
```

For excluding noisy endpoints (health checks, batch jobs), pointing the SDK at a self-hosted backend, or raising the Coolhand API request timeout (`request_timeout`, default 30 seconds), see [Advanced Configuration](./docs/configuration.md).

## Usage Examples

### With OpenAI

```python
import coolhand
from openai import OpenAI

client = OpenAI()
response = client.chat.completions.create(
    model="gpt-4",
    messages=[{"role": "user", "content": "Hello!"}]
)
print(response.choices[0].message.content)
# Request automatically logged to Coolhand!
```

### With Anthropic

```python
import coolhand
from anthropic import Anthropic

client = Anthropic()
response = client.messages.create(
    model="claude-3-opus-20240229",
    max_tokens=1024,
    messages=[{"role": "user", "content": "Hello!"}]
)
print(response.content[0].text)
# Request automatically logged to Coolhand!
```

### With Google Gemini

```python
import coolhand
import google.generativeai as genai

genai.configure(api_key="your-gemini-api-key")
model = genai.GenerativeModel("gemini-pro")
response = model.generate_content("Hello!")
print(response.text)
# Request automatically logged to Coolhand!
```

### With GitHub Copilot SDK

```python
import coolhand
# GitHub Copilot SDK calls are automatically intercepted
# via JsonRpcClient patching — no additional setup needed.
```

### With Streaming

```python
import coolhand
from openai import OpenAI

client = OpenAI()
stream = client.chat.completions.create(
    model="gpt-4",
    messages=[{"role": "user", "content": "Tell me a story"}],
    stream=True
)

for chunk in stream:
    if chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="")
# Streamed response automatically logged to Coolhand! See docs/supported-libraries.md for how abandoned streams (including OpenAI SDK streams) are marked.
```

## What Gets Logged

The monitor captures:

- **Request Data**: Method, URL, headers, request body
- **Response Data**: Status code, headers, response body
- **Timing**: Request timestamp, response timestamp, and `duration_ms` (elapsed time, to the end of a stream or to the failure of a call that got no response)
- **LLM-Specific**: Model used, token counts, streaming status

Headers containing API keys, sensitive URL query parameters, and credentials embedded in request and response bodies (such as MCP server tokens and Azure OpenAI On Your Data) are automatically redacted. See [Supported Libraries](./docs/supported-libraries.md) for the exact scope.

## Supported Libraries

Coolhand works with any library that uses httpx, httpx2, requests, or the GitHub Copilot SDK:

- OpenAI Python SDK
- Anthropic Python SDK
- Google Gemini (`google-generativeai` / `google-genai`)
- Azure OpenAI (including Azure Government and Azure China endpoints)
- Azure AI Foundry / Azure AI Inference (`azure-ai-inference`)
- Azure Machine Learning managed online endpoints
- GitHub Models
- GitHub Copilot SDK
- Vertex AI
- Cloudflare AI Gateway
- OpenRouter
- OpenCode
- ElevenLabs
- DeepSeek
- Mistral
- Perplexity
- xAI
- Cohere (v2 chat, v1/v2 embed)
- Amazon Bedrock
- TypeSafe Jev (System One)
- Ollama (non-localhost hosts on the default port, e.g. `http://ollama:11434`)
- pydantic-ai
- Any other library using httpx, httpx2 or requests

See [Supported Libraries](./docs/supported-libraries.md) for the full interception mechanism breakdown and streaming details.

## How It Works

Importing `coolhand` patches `httpx`, `httpx2`, `requests`, and the GitHub Copilot `JsonRpcClient` at the class level. Requests to LLM APIs are intercepted, credentials are redacted, and data is submitted to Coolhand. Non-LLM requests pass through unchanged.

## Integrations

| Integration | Status | Guide |
|---|---|---|
| Dramatiq + pydantic-ai | ✅ Supported | [docs/dramatiq.md](./docs/dramatiq.md) |
| Celery | 🔜 Coming soon | — |

## Feedback Service

Collect user feedback on LLM responses to improve your AI outputs.

> **Frontend Feedback Widget**: For browser-based feedback collection, see [coolhand-js](https://github.com/Coolhand-Labs/coolhand-js).

```python
from coolhand import Coolhand

ch = Coolhand(api_key='your-api-key')

# Submit positive feedback
ch.create_feedback({
    'llm_request_log_id': 'abc123def456',  # hashid from a prior response; a raw integer FK also still works
    'sentiment': 'like',
    'explanation': 'Very helpful response!'
})

# Submit negative feedback with a correction
ch.create_feedback({
    'original_output': 'The capital of France is London.',
    'sentiment': 'dislike',
    'revised_output': 'The capital of France is Paris.'
})
```

Running inside an event loop (e.g. an async web handler)? Use `await ch.acreate_feedback(...)` instead — same fields, same result, non-blocking.

For the full field reference, matching strategies, sentiment values, and async usage, see [Feedback API](./docs/feedback.md).

## Reading Templates

`search_templates` and `get_template` read back the LLM request templates your logs are matched against. Unlike the monitoring and feedback calls, these require your **private** API key (the public key is write-only and 401s):

```python
from coolhand import Coolhand

ch = Coolhand(api_key='your-private-api-key')

result = ch.search_templates(search='summar', status='published')

template = ch.get_template(result['templates'][0]['id'])
```

Search is a parameter on the list endpoint, not a route of its own. The `Unmatched` / `Ignored API Calls` system buckets are hidden unless you pass `include_system=True`, and prompt patterns come from `get_template` only.

These are read methods, so they **raise** `CoolhandAPIError` (carrying the HTTP status on `.status`) rather than returning `None` the way `create_feedback` does — a caller needs to tell a `404` from a retryable `504`.

For the full filter reference, pagination, and error handling, see [Reading Templates](./docs/templates.md).

## Reading Step Templates

`list_step_templates` and `get_step_template` read the skills and other recurring steps Coolhand detects in your captured agent sessions. They need your **private** API key; `include_metrics` adds run, turn, tool and efficiency figures:

```python
result = ch.list_step_templates(step_type='prompt_step', include_metrics=True)

step_template = ch.get_step_template(result['step_templates'][0]['id'])
step_template['metrics']['notes']
```

`get_log(..., include_turn_metrics=True)` adds the per-turn breakdown of a captured agent session as `turn_metrics`. Errors raise `CoolhandAPIError` with the HTTP status on `.status`. See [Reading Step Templates](./docs/step-templates.md) for the parameters, `metrics` fields and errors.

## Reading Optimizations

`list_optimizations` and `get_optimization` read Coolhand's recommendations for cheaper, faster or better prompts and workflows, including how each one ended (`completion_source`, `completed_at`, `dismissed_at`). They are read-only and need your **private** API key:

```python
result = ch.list_optimizations(status='completed')
result['optimizations'][0]['completion_source']  # 'detected' | 'fixed_by_client' | 'merged_change_suggestion' | 'manual'

optimization = ch.get_optimization(result['optimizations'][0]['id'])
```

Fields that do not apply to an optimization are absent, not `None`. Errors raise `CoolhandAPIError` with the HTTP status on `.status`. See [Reading Optimizations](./docs/optimizations.md) for the parameters, fields and errors.

## Declaring Workloads and Templates

If you already know which workload and template an LLM call belongs to, declare it with `with_context` and the server skips template matching for those calls:

```python
from coolhand import with_context

with with_context(workload={"key": "Parser#call"}, template={"key": "Parser#call/squish:L2"}):
    client.chat.completions.create(...)
```

`with_context` never raises for a bad `workload`, `template` or `experiment`, so a declaration built from user input can't stop your LLM call: the invalid declaration is dropped, one warning is logged per process, and the call runs undeclared (a valid sibling declaration is still sent). `WorkloadService.upsert` and `TemplateService.upsert` create or rename workloads and templates explicitly (private API key). See [Declared Workloads and Templates](./docs/declared-workloads.md).

## Reading Workloads and Cost Metrics

`search_workloads` lists your workloads (each with a name-derived `slug` and a dashboard `url`), `get_workload` fetches one by hashid or slug, and `include_metrics` adds the dashboard's cost and performance numbers to workloads and templates, over a rolling `days_back` window or an explicit `since`/`until` one. `search_logs` returns a per-log `cost` and can filter and sort on it, and `failure_summary` rolls failed requests up by error pattern. All need your **private** API key:

```python
from datetime import datetime, timezone

workloads = ch.search_workloads(include_metrics=True, days_back=30)['workloads']
workloads[0]['metrics']['total_cost']
workloads[0]['url']  # dashboard link, e.g. https://coolhandlabs.com/c/<client>/workloads/Super-Agent

workload = ch.get_workload('Super-Agent')  # by hashid or slug

workload = ch.get_workload(workloads[0]['id'])

logs = ch.search_logs(
    since=datetime(2026, 9, 1, tzinfo=timezone.utc),
    min_cost=0.5,
    order='cost_desc',
)['logs']

summary = ch.failure_summary(days_back=30)
if summary['error_breakdown']:
    pattern = summary['error_breakdown'][0]['error_pattern']
    failed = ch.search_logs(error_contains=pattern, days_back=30)['logs']
```

See [Reading Workloads](./docs/workloads.md) for the workload reference, [Reading Templates](./docs/templates.md#metrics) for the `metrics` fields and window rules, and [Reading Logs](./docs/logs.md) for log search, `get_log` and `failure_summary`.

## Reading Realized Savings

`get_realized_savings` returns what switching templates or models has saved you, in total and per workload (the dashboard's figure). It needs your **private** API key and takes no parameters:

```python
savings = ch.get_realized_savings()
savings['total'], savings['percent'], savings['workloads']
```

The comparison window is fixed server-side and is not windowed by `days_back`, unlike workload `metrics`; join the two on workload `id`. A `503` raises `CoolhandAPIError` and means it could not be computed, not zero savings. See [Reading Realized Savings](./docs/savings.md).

## Comparing a Squishling Apprentice

`get_apprentice_comparison` compares a Squishling apprentice (an LLM shadowing a Ruby implementation) with that implementation, judged by what people did with its answers. It needs your **private** API key:

```python
result = ch.get_apprentice_comparison(workload_id='xwjm0lgsdmy4')
result['summary']['comparison']['verdict'], result['examples'], result['pagination']
```

`summary` covers the whole window; `examples` and `pagination` are one page, sized by `per`. A `504` raises `CoolhandAPIError`: shorten the window or pass `workload_id`. See [Comparing a Squishling Apprentice](./docs/apprentice-comparison.md).

## Reading the Help Center

`HelpCenterDocs` reads the Coolhand help center (the same pages as coolhandlabs.com/help and /updates). It needs **no API key**, so it works without a `Coolhand` instance:

```python
from coolhand import HelpCenterDocs

help_center = HelpCenterDocs()

result = help_center.search_help_articles(query='match rate', per_page=5)
article = help_center.get_help_article(result['articles'][0]['slug'])  # full markdown `body`
categories = help_center.list_help_categories()
```

Anonymous callers are limited to 30 requests per minute per IP. If `api_key` is passed (or `COOLHAND_API_KEY` is set) it is sent and lifts the limit; a key the server rejects is a `401`. A `Coolhand` instance exposes the same three methods and sends its own key. See [Reading the Help Center](./docs/help-center.md) for parameters, the category filter and errors.

## Experiments (A/B Tests)

Register, read and end A/B tests with your **private** API key, report Squishling's experiment events with the ingest key, and ask whether an experiment should still run:

```python
from datetime import datetime, timezone

ch.register_experiment(
    key='checkout-copy',
    name='Shorter copy',
    evaluate_at=datetime(2026, 12, 21, tzinfo=timezone.utc),
    arms=[{'key': 'control', 'role': 'champion'}, {'key': 'short', 'role': 'challenger'}],
)
running = ch.list_experiments(status='running')['experiments']

# exposure_event: a Squishling experiment.exposure event dict
ch.experiments.expose(exposure_event)              # queued and batched, never raises
status = ch.experiment_status('checkout-copy')     # None on any error
```

`get_experiment(...)['result']` is the last nightly evaluation: each arm's score on each metric, with its z, confidence and probability of being best (`{}` until the first evaluation has run). Fields the server adds later are returned unchanged.

The reads and writes raise `CoolhandAPIError`; the experiment event service (`ch.experiments`) and `experiment_status` never raise. Tag captured calls with an arm via `with_context(experiment={"key": ..., "arm": ...})`. See [Experiments](./docs/experiments.md).

## Searching the Model Catalog

`ModelCatalog` searches Coolhand's public model and pricing catalog (per-token input and output prices, context windows, capabilities, deprecation). It needs **no API key**, so it works without a `Coolhand` instance:

```python
from coolhand import ModelCatalog

catalog = ModelCatalog()

models = catalog.search_models(provider='anthropic', capability='vision', sort='per_input_cost asc')
model = catalog.get_model(models[0]['slug'])  # full record: batch/reasoning costs, pricing tiers, history
```

The listing is not paginated, so cache the result rather than calling it repeatedly. Anonymous callers are limited to 1 request per minute per IP (`429` beyond that). Only a **private** `api_key` (or `COOLHAND_API_KEY`) lifts the limit; a public key does not. A key the server rejects is a `401`. A `Coolhand` instance exposes `search_models` and `get_model` and sends its own key. See [Searching the Model Catalog](./docs/model-catalog.md) for the filters and errors.

## Linking Feedback to an Optimization

`link_feedback`, `bulk_link_feedback` (batches of 100) and `unlink_feedback` attach feedback to an optimization as evidence. Private API key required; errors raise `CoolhandAPIError`. See [Linking Feedback](./docs/feedback-links.md).

## Troubleshooting

### Enable Debug Output

```python
from coolhand import Coolhand

Coolhand(
    api_key='your-api-key',
    silent=False  # Enable verbose logging
)
```

Or via environment variable:

```bash
export COOLHAND_SILENT=false
```

### Verify Interception in Your Tests

A client that captured a reference to `httpx.Client.send`, `httpx2.Client.send` or `requests.Session.send` before `import coolhand` is silently not monitored. Catch it in your own tests:

```python
from coolhand.testing import assert_interception_occurred, capture_interception_snapshot

before = capture_interception_snapshot()
client.chat.completions.create(...)
assert_interception_occurred(before, "openai client bypassed Coolhand")
```

See [Verifying Interception in Your Tests](./docs/testing.md) for what it catches and its limits.

## API Key

**Sign up for free** at [coolhandlabs.com](https://coolhandlabs.com/) to get your API key and start monitoring your LLM usage.

**What you get:**
- Complete LLM request and response logging
- Usage analytics and insights
- No credit card required to start

## Security

- API keys in request headers are automatically redacted
- Sensitive URL query parameters (`key`, `api_key`, `token`, etc.) are automatically redacted
- Datastore credentials embedded in request bodies (e.g. Azure OpenAI On Your Data) are automatically redacted
- Well-known credential fields in request and response bodies (such as MCP server tokens and `client_secret`) are automatically redacted; see [Supported Libraries](./docs/supported-libraries.md#credentials-in-request-and-response-bodies)
- No sensitive data is exposed in logs
- All data is sent via HTTPS to Coolhand servers

## Documentation

- [Advanced Configuration](./docs/configuration.md) — exclude patterns, self-hosted deployments, custom intercept addresses
- [Feedback API](./docs/feedback.md) — full field reference, matching strategies, sentiment values, async usage
- [Supported Libraries](./docs/supported-libraries.md) — interception mechanisms, streaming, thread/process safety, delivery model
- [Verifying Interception in Your Tests](./docs/testing.md) — assert in your own tests/CI that a request was actually intercepted
- [Dramatiq + pydantic-ai](./docs/dramatiq.md) — task queue integration guide, known gaps, workarounds
- [Linking Feedback to an Optimization](./docs/feedback-links.md) — link one or many feedbacks to an optimization as evidence, using the private API key
- [Reading Templates](./docs/templates.md) — search LLM request templates and fetch a single one, prompt patterns included, using the private API key
- [Reading Step Templates](./docs/step-templates.md) — list the skills and recurring steps detected in captured agent sessions, with run and efficiency metrics, using the private API key
- [Experiments (A/B Tests)](./docs/experiments.md) — register, read and end A/B tests, report Squishling's experiment events in batches, check whether an experiment should still run, and tag captured calls with an arm
- [Reading Optimizations](./docs/optimizations.md) — list and fetch Coolhand's optimization recommendations, including how each was completed or dismissed, using the private API key
- [Declared Workloads and Templates](./docs/declared-workloads.md) — declare the workload/template of captured calls with `with_context`, and create or rename them with `upsert` (private API key)
- [Examples and live smoke tests](./examples/README.md) — runnable examples, plus `make live-examples` to validate OpenAI and Anthropic calls against real keys
- [Reading Workloads](./docs/workloads.md) — list or fetch workloads (by hashid or slug) with cost and performance metrics over a rolling or explicit window
- [Comparing a Squishling Apprentice](./docs/apprentice-comparison.md) — compare an LLM apprentice with the Ruby implementation it shadows, judged by what people did with its answers, using the private API key
- [Reading Realized Savings](./docs/savings.md) — get what switching templates or models has saved you, in total and per workload, using the private API key
- [Reading Logs](./docs/logs.md) — search logs by cost, time window and more, and fetch one log's content and cost breakdown, summarize failures by error pattern
- [Reading the Help Center](./docs/help-center.md) — search and read Coolhand's help center articles with `HelpCenterDocs`, no API key required
- [Searching the Model Catalog](./docs/model-catalog.md) — search model pricing and capabilities and fetch one model's full record with `ModelCatalog`, no API key required

## Related Packages

- **Frontend (Feedback Collection Widget)**: [coolhand-js](https://github.com/Coolhand-Labs/coolhand-js) - Frontend feedback widget for collecting user feedback on AI outputs
- **Ruby**: [coolhand gem](https://github.com/Coolhand-Labs/coolhand-ruby) - Coolhand monitoring for Ruby applications
- **Node.js**: [coolhand-node package](https://github.com/Coolhand-Labs/coolhand-node) - Coolhand monitoring for Node.js applications

## Community

- **Questions?** [Create an issue](https://github.com/Coolhand-Labs/coolhand-python/issues)
- **Contribute?** [Submit a pull request](https://github.com/Coolhand-Labs/coolhand-python/pulls)
- **Support?** Visit [coolhandlabs.com](https://coolhandlabs.com)

## About Coolhand Labs

[Coolhand Labs](https://coolhandlabs.com) builds observability and feedback tooling for AI-powered applications. Our platform helps teams monitor LLM usage, collect structured human feedback, and improve output quality over time — across every provider and framework.

## License

Apache-2.0
