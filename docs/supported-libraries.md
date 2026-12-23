# Supported Libraries

Coolhand intercepts LLM API calls through three mechanisms. Together they cover virtually any Python library that communicates with an LLM provider.

## Interception Mechanisms

### httpx and httpx2 patching

Patches `httpx.Client.send` and `httpx.AsyncClient.send` at the class level, and the same two methods on `httpx2` when it is installed. `httpx2` is a separate package (not the same module as `httpx`): recent releases of the OpenAI, Anthropic and pydantic-ai SDKs are built on it, and a client from one package never goes through the other's `send`, so both must be patched. Both are covered with the same capture, redaction and allow/deny-list logic. Covers any library that uses httpx or httpx2 internally — which includes the official SDKs for all major providers:

- **OpenAI Python SDK** (`openai`)
- **Anthropic Python SDK** (`anthropic`)
- **Google Gemini** (`google-generativeai` / `google-genai`)
- **GitHub Models** via `models.github.ai` or the legacy `models.inference.ai.azure.com` (GitHub retired the hosted service on 2026-07-30; the addresses remain intercepted)
- **Vertex AI** inference endpoints (`aiplatform.googleapis.com`)
- **Cloudflare AI Gateway** (`gateway.ai.cloudflare.com`)
- **OpenRouter** (`openrouter.ai`)
- **OpenCode** (`opencode.ai`)
- **ElevenLabs** (`api.elevenlabs.io`)
- **pydantic-ai** (via its underlying provider SDK)
- Any other library that makes HTTP requests using httpx or httpx2

### requests patching

Patches `requests.Session.send`. Only applied if the `requests` package is installed — skipped silently if not. Covers libraries that use `requests` rather than httpx:

- **Azure AI Inference** (`azure-ai-inference`) — Azure AI Foundry Models on `services.ai.azure.com/models` and serverless deployments
- **Azure OpenAI** via `azure-core` — both the `/openai/deployments/...` and the newer `/openai/v1/...` API paths, on `openai.azure.com` and on Foundry/AI Services resources
- **Azure Machine Learning** managed online endpoints (`inference.ml.azure.com` / `.us`)
- Any other library using the `requests` library

> **Sync transport only.** `azure-core`'s *async* pipeline defaults to `AioHttpTransport`, and Coolhand does not patch aiohttp, so calls made through `azure.ai.inference.aio` (or any other async `azure-core` pipeline) are not captured. The `openai` SDK's own `AzureOpenAI` / `AsyncAzureOpenAI` clients are httpx-based and are captured on both the sync and async paths. To check that a given client is actually intercepted, see [Verifying Interception in Your Tests](./testing.md).

### JSON-RPC patching

Directly patches `JsonRpcClient.request` in the GitHub Copilot SDK. Used because GitHub Copilot communicates over JSON-RPC rather than plain HTTP, so httpx patching alone doesn't capture it.

- **GitHub Copilot SDK** (`github-copilot-sdk`)

Each `session.send` is captured with the `session.create` parameters of its session merged into the body (credentials redacted). A session's `systemMessage.content` is also surfaced as a top-level `system` string, matching the shape of Anthropic's `body.system`; `systemMessage` itself is left unchanged. Cloud/remote sessions (`CopilotClient(enable_remote_sessions=True)`) are supported: their `sessionId` is assigned by the server, so the parameters are held until the `session.create` response supplies it. Session context is kept for 300 seconds, so a `session.send` made after that no longer carries the system prompt. In an MCP server's stdio `args`, the value after a credential-named flag (`--token VALUE`), the value of `--api-key=VALUE`, an `Authorization: ...` style header argument, and the userinfo or secret query parameters of a URL argument are redacted; a `serverUrl` / `server_url` is scrubbed like `url`.

`send_and_wait` (which sends `session.sendAndWait`) is captured too. Because that call stays open for the whole agent turn, every `assistant.message` the model emits during it (each step of a tool loop, including the final one that writes the answer) is logged as its own record, with the same request body and each timed from the previous message. A plain `session.send` still logs only the first `assistant.message` after it, since coolhand can't tell when that turn ends. Each response body also carries the Copilot message id as `id` (alongside `messageId`), so you can pass it as `llm_provider_unique_id` to `create_feedback`.

---

## How It Works

1. Importing `coolhand` patches `httpx.Client.send`, `httpx.AsyncClient.send`, the same methods on `httpx2` (if installed), `requests.Session.send` (if installed), and the GitHub Copilot `JsonRpcClient` — all at the class level, so every instance created after the patch is automatically covered.
2. Each patched method checks the request URL against the intercept allow-list and the exclude deny-list. Non-LLM requests pass through with zero overhead.
3. For matching requests, the request and response data are captured (with credentials redacted from headers and URL parameters) and queued for submission.
4. With `auto_submit=True` (the default), each interaction is handed off after capture to a bounded background dispatch queue, drained by a single worker thread that performs the actual `urllib` POST — never on your thread. See [Delivery is asynchronous and best-effort](#delivery-is-asynchronous-and-best-effort) below.
5. Your application continues uninterrupted — errors during capture or submission are swallowed silently unless `silent=False`.

---

## URL Matching

The intercept allow-list is a list of host, host/path and `/path` entries matched against the parsed request URL (see [entry syntax](./configuration.md#entry-syntax)). A request is captured if the URL matches any entry in the list, is not to a loopback host, **and** does not match any entry in the exclude deny-list.

**Default allow-list** (domains and path fragments). The list in the source is authoritative — print it rather than relying on a copy:

```python
from coolhand import DEFAULT_INTERCEPT_ADDRESSES
print("\n".join(DEFAULT_INTERCEPT_ADDRESSES))
```

It covers:

- **OpenAI** — `api.openai.com`
- **Anthropic** — `api.anthropic.com`
- **Google Gemini** — `generativelanguage.googleapis.com`, plus the `:generateContent` / `:streamGenerateContent` methods on any `googleapis.com` host
- **Vertex AI** — `aiplatform.googleapis.com` and its regional `<region>-aiplatform.googleapis.com` hosts, dedicated endpoints on `prediction.vertexai.goog`, plus the `:predict` / `:streamRawPredict` methods on any `googleapis.com` host. Vertex AI behind your own proxy or custom domain needs its address added via `intercept_addresses`
- **Azure** — Azure OpenAI (`openai.azure.com` / `.us` / `.cn`), Azure AI Foundry and AI Services (`services.ai.azure.com` / `.us`, `cognitiveservices.azure.com` / `.us` / `.cn`), serverless deployments (`inference.ai.azure.com`, `models.ai.azure.com`) and Azure Machine Learning managed online endpoints (`inference.ml.azure.com` / `.us`)
- **GitHub Models** — `models.github.ai` and the legacy `models.inference.ai.azure.com` (the hosted service was retired on 2026-07-30; these addresses remain intercepted)
- **Cloudflare AI Gateway** — `gateway.ai.cloudflare.com`
- **OpenRouter** — `openrouter.ai`
- **OpenCode** — `opencode.ai`, `api.opencode.ai`
- **ElevenLabs** — `api.elevenlabs.io`
- **DeepSeek, Mistral, Perplexity, xAI** — `api.deepseek.com`, `api.mistral.ai`, `api.perplexity.ai`, `api.x.ai`
- **Cohere** — `/v2/chat`, `/v1/embed` and `/v2/embed` on `api.cohere.com` and `api.cohere.ai`. Path-anchored, not host-wide: other Cohere endpoints (v1 chat, rerank, tokenize, classify) are not supported, and `/v1/embed-jobs` is in the default deny-list.
- **TypeSafe Jev (System One)** — `api.typesafe.ai/v1/systemone`
- **Amazon Bedrock** — `bedrock-runtime.<region>.amazonaws.com` (also `.amazonaws.com.cn` and `.api.aws`) and the `bedrock-runtime-fips.<region>` variants on `amazonaws.com` and `api.aws`, any region, reached through httpx or requests-based clients (for example the Anthropic Bedrock SDK or LiteLLM). Plain boto3 uses urllib3 and is not captured, and VPC interface endpoint hosts (`vpce-….bedrock-runtime.…`) need adding via `intercept_addresses`. Streaming responses use AWS binary event-stream framing and are recorded with a `[binary]` body (and `is_streaming` false) rather than parsed.
- **Ollama** — `:11434/api/chat`, `:11434/api/generate`, `:11434/api/embed`, `:11434/api/embeddings`. Ollama has no fixed host, so these are anchored to its default port; a bare `/api/chat` would capture unrelated apps. Requests whose host is `localhost`, a `*.localhost` name, or a loopback or unspecified address (`127.0.0.0/8`, `::1`, `0.0.0.0`, `::`) are never captured, whatever the allow-list says, so this covers remote, LAN and Docker Compose hosts such as `http://ollama:11434`. Only the native `/api/*` paths are captured, not Ollama's OpenAI-compatible `/v1/chat/completions`. For an Ollama on another port, add its address via `intercept_addresses`.

The Azure AI Services and Foundry hosts are multi-service: the same hostname serves Speech, Vision, Language and Content Safety alongside model inference. Those entries are therefore anchored to the inference paths (`/openai/`, `/models/`) so non-LLM traffic on the same host is not captured. The Foundry portal domain `ai.azure.com` is deliberately not in the list.

Two Azure hosts serve non-LLM workloads and still could not be path-anchored: `inference.ml.azure.com` and its Azure Government twin `inference.ml.azure.us` (Azure Machine Learning managed online endpoints). Those endpoints all score at `/score` regardless of what model is deployed behind them, so no path distinguishes an LLM deployment from a tabular or vision one. Dedicated hosts such as `openai.azure.com` need no anchor because they only ever serve model inference. If you run non-LLM models on managed online endpoints and don't want them captured, extend the deny-list (setting `exclude_api_patterns` *replaces* the defaults, so add to them rather than overwriting):

```python
from coolhand import Coolhand, DEFAULT_EXCLUDE_API_PATTERNS

Coolhand(
    exclude_api_patterns=DEFAULT_EXCLUDE_API_PATTERNS
    + ['inference.ml.azure.com', 'inference.ml.azure.us']
)
```

See [Excluding API Patterns](./configuration.md#excluding-api-patterns).

Azure OpenAI's [On Your Data](https://learn.microsoft.com/azure/ai-foundry/openai/concepts/use-your-data) feature carries datastore credentials in the request body (`data_sources[*].parameters.authentication.key`) rather than in a header. Those are redacted before capture, scoped to the `data_sources` config subtree so message content is logged verbatim.

Non-inference management traffic is filtered by the deny-list rather than the allow-list. Azure OpenAI's `/openai/files`, `/openai/batches`, `/openai/fine_tuning` and `/openai/models` paths are excluded by default, as are their v1 API twins (`/openai/v1/...`) and the equivalent Vertex AI training, dataset and pipeline paths. Fine-tuning file uploads and `client.models.list()` calls therefore aren't captured.

To override: pass `intercept_addresses=[...]` to `Coolhand()`. See [Advanced Configuration](./configuration.md#custom-intercept-addresses).

### URLs in header values

A header is masked whole when its *name* marks it as a credential (`Authorization`, `X-Api-Key`, `Cookie` and the like). Any other request or response header whose *value* contains a URL has that URL redacted the way the request URL is: `user:pass@` userinfo, a `#fragment` and the values of credential-named query parameters (`api_key`, `token`, `signature`, ...) are removed. This covers `Location`, `Content-Location`, `Referer`, `Link` (including relative `<...>` targets and several comma-separated entries) and URLs inside `Forwarded` / `X-Forwarded-*` values or free text; the rest of the header is left byte for byte unchanged. A value longer than 16 KiB is not scanned: if it contains `://` it is replaced with `[REDACTED]`.

### Credentials in request and response bodies

Besides the Azure `data_sources` step above, a narrow redaction pass runs over every captured JSON request and response body (nested objects and arrays included). A field is replaced with `"[REDACTED]"` when its name is one of the following, ignoring case and `-`/`_` separators (so `accessToken` and `access-token` match too):

`authorization_token`, `authorization`, `client_secret`, `api_key`, `apikey`, `access_token`, `bearer_token`

This covers Anthropic `mcp_servers[].authorization_token`, OpenAI Responses MCP tool `authorization`, and the `client_secret` of a realtime ephemeral key in a response. In an MCP server definition (an object with a `server_url` or `url` field), every value in its `headers` object is redacted too.

Deliberate limits:

- Names are matched exactly, never as substrings, so `max_tokens` and `key_points` are untouched. Other credential names (for example `refresh_token` or `password`) are not covered. The GA realtime `client_secrets` endpoint, whose response carries the key as a top-level `value`, is instead [excluded from capture by default](./configuration.md#default-excluded-patterns-vertex-ai-azure-openai-openai-and-cohere-non-inference-endpoints).
- A tool or JSON-schema property that is merely named `authorization` (its value is a schema fragment such as `{"type": "string"}`) is left intact, although credentials nested inside it are still redacted. A fragment that carries a `default`, `const`, `enum`, `example` or `examples` value is redacted whole, since that literal could be a real key. Any other object under one of these names is redacted whole, whatever its fields.
- Only bodies that parse as JSON are walked. A streamed (server-sent events) response, a form-encoded or other non-JSON body, or a JSON document stored inside a string field (such as a function call's `arguments`) is captured as is.
- A body that is valid JSON but cannot be parsed or redacted (nested more than 100 levels below the top-level object, an integer over Python's 4300-digit limit, or any error during redaction) is replaced whole with `"[REDACTED: body could not be sanitized]"` rather than forwarded. The request your app sends is never changed.
- When a request fails before any response arrives (a timeout, a reset connection, a refused connection), the exception text is sent as an `error` field next to `status_code: 0`. It is scrubbed first: URLs in it lose secret query parameters and userinfo, bearer tokens, `sk-` style keys and `key=value` credential pairs are masked, and it is cut to 1000 characters.
- A record carries `raw_request.duration_ms` whenever a duration is known: the time from the start of the call to its end, measured with a monotonic clock (`time.perf_counter()`, so a system clock adjustment cannot distort it). The backend stores it as `latency_ms` when the provider reports none. A call that fails before any response arrives reports the time it ran before failing, not `0`; a streamed response reports the time to the end of the stream (or to the point it was closed, failed, or finalized by the garbage collector after being abandoned, which can be later than the last chunk). The exceptions are `requests` calls with `stream=True`, whose body is never read and so are timed to the response headers, Copilot records that got no `assistant.message` (they carry no duration, since the wait was ended by the interceptor's own timer, not by the call), and Copilot records that did, which are timed from the request to the `assistant.message` event using the wall clock. If no duration is known, the field is omitted.
- If building a request's capture record fails (reading headers or the body, or the context snapshot), the original request is sent once, uncaptured, and the failure is logged at DEBUG (`Request capture preparation failed`). The host call's response, lazy stream, exceptions and cancellation are unchanged; that request is simply not counted or logged. This covers httpx, httpx2, `requests` and the Copilot `session.send` / `session.sendAndWait` paths.

---

## Streaming Support

Streaming responses (SSE / `text/event-stream` and NDJSON) are captured differently from non-streaming:

- The patched `send` (sync and async, for both `httpx` and `httpx2`) wraps the response's iterator methods (`iter_bytes`, `iter_lines`, `iter_text`, `iter_raw`, and their `aiter_*` counterparts) to accumulate chunks as they stream past. Arguments such as `chunk_size` are passed through untouched, so your code sees the same chunks at the same time.
- A stream is complete only if the wrapped iterator was exhausted. Capture and submission then happen once, after your code has consumed the full stream, however many of the iterator layers your code or the SDK uses.
- The captured body is the concatenated stream content (everything read before the stream ended or was abandoned), with `is_streaming: true` in the logged metadata. A sync call such as `anthropic.Anthropic().messages.stream(...)` is logged with its full SSE body, so token usage and the message id can be extracted.
- A stream that is abandoned before it ends is reported with whatever had arrived and `raw_request.stream_incomplete: true`. A stream that ends normally is sent without the field. See [Abandoned streams](#abandoned-streams-stream_incomplete).
- A stream with no content is not reported.
- A sync `send()` that already read an SSE/NDJSON body (not made with `stream=True`) is reported immediately with that body.
- `requests` calls are the exception: with `stream=True` (passed to `send()`/`request()` or set as `Session.stream`) or an SSE/NDJSON content type, the response is recorded with the placeholder body `"[streaming]"` and `is_streaming: true`. The body is never read, so your code keeps true streaming (no buffering, no added first-byte latency), but the response content is not captured — even for plain JSON responses.

### Abandoned streams (`stream_incomplete`)

A streamed response your code stops reading before it ends is logged with the partial body and `raw_request.stream_incomplete: true`, instead of being dropped. The backend then nulls latency, and nulls token counts unless the provider's final usage event is in the captured body; the SDK never computes tokens, cost or latency for a partial body.

| Path | Marked `stream_incomplete: true` when |
|------|----------------------------------------|
| Sync `iter_bytes` / `iter_lines` / `iter_text` / `iter_raw` (`httpx`, `httpx2`) | the wrapped iterator is closed (`break` out of a loop that holds the only reference, or `close()` on the iterator) or garbage-collected before the stream is exhausted. `response.close()` alone does not trigger it |
| Async `aiter_*` (`httpx`, `httpx2`) | the same, plus `aclose()`, a cancelled task, or the event loop finalising the abandoned generator (including at `asyncio.run()` shutdown) |
| Transport error mid-stream (reset, timeout, dropped connection) | the error reaches your code; the body read so far is sent |
| OpenAI SDK (sync and async) | the SDK stops at `data: [DONE]` and closes the response without draining the iterator, so every stream read through it is marked, even one your code reads to the end. Set `stream_options={"include_usage": True}` so the final usage event is in the body and token counts survive; latency is not kept for a marked record |

- There is one rule: complete means the iterator was exhausted. A stream that stops after `data: [DONE]` is still marked, and the body it carries is whole. The backend decides what to do with it.
- The marker is independent of the size cap. A body longer than `max_body_bytes` that was read to the end is truncated but not marked; one that was abandoned is marked whether or not it was truncated.
- Exactly one record is sent per response. The first outcome wins, so a late `close()`, a second `aclose()` or a garbage-collection finaliser cannot send another.
- For an async generator abandoned with `break`, the record is sent when the event loop finalises the generator, so it can arrive a moment after the `break`. A generator that is never finalised (the loop is already closed when it is garbage-collected) sends nothing.
- A stream finalised by Python's cycle collector (as opposed to `break`, `close()`, `aclose()` or exhaustion, which still report synchronously on your thread) is reported asynchronously, from a daemon thread named `coolhand-abandoned-streams`. The collector can run a finaliser on a thread that is inside the Coolhand client holding one of its locks, so the finaliser only queues the record. The thread starts when monitoring starts and stops on `unpatch()` / `set_handler(None)`, which first deliver anything already queued; `shutdown()` waits briefly for it. A record finalised after monitoring has stopped is dropped.
- For a sync stream whose iterator is kept alive by a reference cycle (the OpenAI and Anthropic SDK `Stream` objects), a `break` is reported when Python's cycle collector next frees it, which can be later than the `break`. A process that exits before that collection loses the record.
- A trailing multibyte character split by the cut is dropped from a partial body rather than logged as a replacement character.
- `requests` calls are unaffected: their streamed bodies are never read, so there is no partial body to send.

---

## Binary Content

Responses with an `audio/*`, `video/*`, `image/*`, or `application/octet-stream` content type (e.g. ElevenLabs text-to-speech, image generation endpoints) are captured with the body replaced by the placeholder string `"[binary]"` rather than the raw bytes — avoiding sending large, non-text payloads to Coolhand. `is_streaming`-style metadata is unaffected; only the body content differs.

---

## Thread and Process Safety

- **Thread workers** (Dramatiq, Celery with threads): patches are class-level and visible across all threads. Works out of the box.
- **Process workers** (forked subprocesses): patches survive `fork()` but not `spawn()`. See the [Dramatiq guide](./dramatiq.md#gap-1--process-based-workers) for the workaround. A forked child (`os.fork()`, `multiprocessing`'s fork start method, a preforking server) gets a fresh delivery queue, fresh locks and no worker thread automatically, so a lock that was held in the parent at fork time can't hang the child. What the parent had queued before the fork is delivered by the parent only, never by the child as well. The Dramatiq middleware's own reset stays valid and does nothing extra once this has run. `spawn()` starts a new interpreter, so nothing is inherited.
  - **Dramatiq:** `CoolhandDramatiqMiddleware`'s `after_process_boot` hook performs the same reset explicitly; with the automatic reset above it is now redundant but harmless.
- **asyncio**: async patching is fully compatible with any event loop. `asyncio.run()` inside a thread worker also works correctly.

---

## Delivery is asynchronous and best-effort

Captured interactions aren't sent to Coolhand synchronously. `flush()` hands them off to a bounded in-memory queue drained by a single background thread, so it returns immediately — including from inside an async event loop — without waiting for the HTTP request to complete. Three consequences:

- **Under sustained backpressure, interactions are dropped, not queued indefinitely.** If Coolhand is slow or unreachable for long enough that the delivery queue fills up (1000 interactions), newer interactions are dropped rather than blocking your application; `get_stats()["logging"]["dropped_count"]` tracks how many. This is distinct from `delivery_failure_count`, which tracks interactions that *did* reach the delivery queue but whose POST itself failed (bad API key, non-2xx status, network error) — a client with a revoked API key has `dropped_count: 0` (the queue isn't full) but a growing `delivery_failure_count`. The queue is also capped by *memory*: the captured bodies waiting for delivery may hold at most `max_queued_bytes` serialized bytes (default **16 MiB**, see [configuration](./configuration.md#limiting-queued-memory)). Past that, newer interactions are dropped and counted in `dropped_count` just like a full queue, so a long outage cannot grow memory without limit even when each body is near the `max_body_bytes` cap. Queued [experiment events](./experiments.md#the-experiment-event-service-ingest-key) count toward the same budget. `get_stats()["logging"]["queued_bytes"]` shows the current figure, experiment events included. The "dropped" warning is logged at most once every 30 seconds, with the number dropped since the last one, instead of once per request.
- **`get_stats()["logging"]` has two queue-size fields that track different things.** `queue_size` is the number of captured interactions waiting to be handed off by the next `flush()` call (near-zero in practice with the default `auto_submit=True`, since `flush()` runs after every capture). `pending_delivery` is the number of interactions already handed off and *waiting* on the background worker (queued experiment events are not counted) — it excludes whatever the worker is actively POSTing at that instant, so `pending_delivery == 0` doesn't guarantee everything has actually been delivered; `shutdown()` is the call that actually waits for delivery to finish.
- **`flush()` is not a delivery barrier — `shutdown()` is.** `flush()` only guarantees the hand-off happened, not that delivery completed. If you need to know queued interactions were actually sent (e.g. right before a script exits), call `shutdown()` instead — it waits (up to a bounded timeout) for the background worker to finish.
