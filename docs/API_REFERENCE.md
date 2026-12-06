# LAS API Reference

REST API for the LAS multi-agent orchestration system.

Base URL: `http://localhost:8000` (configurable)

---

## Architecture

The API has two independently-developed layers (ADR-UI-003):

| Layer | Module | Endpoints | Purpose |
|-------|--------|-----------|---------|
| **Chat** | `app/src/api.py` | `/v1/graph/*`, `/v1/chat/*`, `/v1/models`, `/v1/system/*` | Workflow execution, OpenAI compatibility |
| **Observability** | `app/src/observability/router.py` | `/v1/runs/*`, `/v1/progress/*`, `/v1/traces/*`, `/v1/graph/topology`, `/v1/archives/*` | Monitoring, traces, archives |

The observability layer is mounted as a FastAPI `APIRouter` — same process, clean module boundary. The **event bus** (`observability/event_bus.py`) and **active runs registry** (`observability/active_runs.py`) are the contract surface: chat heads push events, observability reads them.

---

## Core Endpoints

### POST /v1/graph/stream/events

Start a workflow and read its native LAS event stream. The [route handlers and request models](../app/src/api.py) define this route and the synchronous alternative below.

**Request:** `InvokeRequest` requires `input_prompt` (string). Optional inputs include `text_to_process` (text), `image_to_process` (image supplied as a string) and `use_simple_chat` (boolean, default `false`). Streaming also passes through `conversation_id` and `prior_messages` (list of message dictionaries).

```json
{"input_prompt": "What is the capital of France?", "use_simple_chat": true}
```

**Response:** `text/event-stream`. Each `data:` line contains one JSON [AgUiEvent](../app/src/interface/ag_ui_schema.py): `id`, nullable `run_id`, `type`, `timestamp`, `source` and a `data` dictionary whose contents depend on `type`. For example:

```text
data: {"id":"evt-1","run_id":"abc123","type":"workflow_start","timestamp":"2026-02-20T12:00:00","source":"system","data":{"run_id":"abc123"}}
```

Read `state_snapshot` for timeline entries, `status_update` for `data.status` and `error` for node errors in `data.error` / `data.error_report`. On normal exhaustion the [translator](../app/src/interface/translator.py) emits `workflow_end`: `data.final_state` is a **summary** when state accumulated (routing history, artifact names, message summaries, etc.); without state there is only `data.status`. On interrupt, `clarification_required` ends the stream **without** `workflow_end`; keep `data.thread_id` for resume.

**Legacy CLI:** The [`stream` and `distill` commands](../app/src/cli.py) still post to `/v1/graph/stream` and wait for a `FINAL_STATE::` line. That route is not registered. Changing just the URL will not fix the parser: the native stream sends AG-UI events, not that sentinel or OpenAI `[DONE]`.

---

### POST /v1/graph/invoke

**Synchronous alternative.** Uses the same `InvokeRequest`. The sync handler honors `subagent` and `parent_run_id`, not the streaming conversation fields; the streaming handler does not use the subagent or parent fields.

**Response:** A JSON object with a `final_output` dictionary, normally the serialized full state. With `subagent: true` the concise response looks like `{"final_output":{"result":"Paris"}}`. A workflow error can arrive inside `final_output` (`error_report` or a runner `error`); HTTP 200 is not by itself a successful workflow verdict. The CLI `invoke --json-only` prints the inner dictionary, not the HTTP envelope.

---

## OpenAI-Compatible Endpoints (ADR-UI-002)

### POST /v1/chat/completions

**OpenAI-compatible chat endpoint.** Supports streaming and sync. Its stream uses chat completion chunks (which may include `delta.reasoning_content`) and a final `[DONE]`, not LAS AG-UI events.

The `model` field is a routing profile selector, not an LLM model identifier.

**Request:**
```json
{
  "model": "las-default",
  "messages": [{"role": "user", "content": "Analyze this codebase"}],
  "stream": true
}
```

| Model | Behavior |
|-------|----------|
| `las-default` | Full specialist routing (triage → SA → PD → EI) |
| `las-simple` | Simple chat mode (single ChatSpecialist) |

**Streaming response:** Standard OpenAI SSE format:
```
data: {"id":"chatcmpl-...","choices":[{"delta":{"content":"..."}}]}
data: [DONE]
```

**Sync response:** Standard `ChatCompletion` object.

**Dual-emit (#267):** When streaming, raw LangGraph events are also pushed to the event bus so headless V.E.G.A.S. can observe the run via `GET /v1/runs/{run_id}/events`.

---

### GET /v1/models

**List available routing profiles as OpenAI model objects.**

**Response:**
```json
{
  "object": "list",
  "data": [
    {"id": "las-default", "object": "model", "created": 0, "owned_by": "las"},
    {"id": "las-simple", "object": "model", "created": 0, "owned_by": "las"}
  ]
}
```

---

## Control Endpoints

### POST /v1/graph/cancel/{run_id}

**Request cancellation.** LAS marks the run ID and its registered descendants for cooperative cancellation. It does not check that the ID exists or wait for an in-flight tool or inference call to stop. The response acknowledges the request only.

**Response:**
```json
{"status": "Cancellation requested"}
```

---

### POST /v1/graph/resume

**Resume a checkpointed workflow.** Use the `thread_id` from the `clarification_required` event and the user’s answer. Both fields are required strings.

**Request:**
```json
{
  "thread_id": "abc123",
  "user_input": "User's clarification response"
}
```

**Response:** `text/event-stream`, using the same AG-UI formatter as `POST /v1/graph/stream/events` for the resumed portion. Consume events by `type` and `data`; there is no synchronous resume-status JSON. The resumed stream need not emit `workflow_start` or populate `run_id`.

---

## System Endpoints

### GET /

**Health check.**

**Response:**
```json
{"status": "API is running"}
```

---

### GET /v1/system/llm-providers

**List available LLM providers.**

**Response:**
```json
{
  "providers": [
    {"key": "gemini_pro", "type": "gemini", "model": "gemini-1.5-pro", "is_default": true},
    {"key": "local_default", "type": "local", "model": "llama-3.1", "is_default": false}
  ],
  "current_default": "gemini_pro"
}
```

---

### POST /v1/system/config

**Update runtime configuration.**

**Request:**
```json
{
  "default_llm_config": "local_default"
}
```

**Response:**
```json
{
  "status": "Configuration updated and workflow reloaded",
  "overrides": {"default_llm_config": "local_default"}
}
```

---

## Observability Endpoints

All observability endpoints are served by `app/src/observability/router.py` (mounted as a FastAPI APIRouter). They can be developed and tested independently of the chat layer.

### GET /v1/runs/active

**Discover active run IDs.** V.E.G.A.S. polls this to find externally-initiated runs (e.g., from AnythingLLM via `/v1/chat/completions`).

**Response:**
```json
{
  "runs": [
    {"run_id": "abc123", "model": "las-default", "status": "streaming"}
  ]
}
```

---

### GET /v1/runs/{run_id}/events

**SSE stream for headless observation (#267).** Receives AG-UI events in real time for an active run. Raw LangGraph events are pushed by the chat head's tee and translated to AG-UI format.

**Response:** `text/event-stream` with JSON `AgUiEvent` records, or HTTP 404 if the run is not active. The [observability router](../app/src/observability/router.py) consumes the queue’s `None` sentinel internally; no `None` or `null` record goes to the client.

---

### GET /v1/progress/{run_id}

**Poll intra-node progress entries.** Returns accumulated entries since last poll, then clears them. UI polls every 2-3s while a run is active.

**Response:**
```json
{
  "entries": [
    {"specialist": "project_director", "iteration": 2, "tool": "list_directory", "success": true}
  ]
}
```

---

### GET /v1/traces/{run_id}

**Fetch LangSmith trace tree.**

**Response:**
```json
{
  "runs": [
    {"id": "...", "name": "triage_architect", "start_time": "...", "end_time": "..."},
    {"id": "...", "name": "router_specialist", "start_time": "...", "end_time": "..."}
  ]
}
```

---

### GET /v1/graph/topology

**Graph structure for Neural Grid visualization.** Returns nodes (specialists), edges (routing relationships), and subgraph clustering info.

**Response:**
```json
{
  "nodes": [{"id": "router_specialist", "type": "router", "category": "orchestration", ...}],
  "edges": [{"source": "router_specialist", "target": "project_director", "type": "conditional"}],
  "subgraphs": [{"name": "ChatSubgraph", "managed_specialists": [...]}],
  "entry_point": "triage_architect"
}
```

---

### GET /v1/archives/{filename}

**Download archive zip file.**

**Response:** Binary zip file (`application/zip`)

---

## SSE Parsing Example

```python
import json
import httpx

def stream_workflow(prompt: str):
    with httpx.stream(
        "POST", "http://localhost:8000/v1/graph/stream/events",
        json={"input_prompt": prompt}, timeout=httpx.Timeout(300.0, connect=5.0),
    ) as response:
        response.raise_for_status()
        for line in response.iter_lines():
            if line.startswith("data:"):
                event = json.loads(line[5:])
                kind, data = event["type"], event["data"]
                if kind == "error":
                    print("Node error:", data.get("error_report") or data.get("error"))
                elif kind == "clarification_required":
                    print("Paused:", data)  # includes thread_id for resume
                    return
                elif kind == "workflow_end":
                    print(data["status"], data.get("final_state"))
                    return
        raise RuntimeError("Stream closed without a terminal or pause event")
```

---

## Error Handling

Check the HTTP status before reading a body (e.g., 422 for an invalid request, 503 when the streaming handler has no runner). Once SSE has started, HTTP 200 means the stream opened, not that the workflow succeeded. Inspect AG-UI `error` events and the terminal or pause event. A disconnect or a client-side timeout without either is not confirmation of completion or cancellation.

## Testing

See [API route tests](../app/tests/unit/test_api.py) for the native event stream and [translator tests](../app/tests/unit/test_ag_ui_translator.py) for node errors, interrupts and workflow end payloads. These are source examples, not a check of a running service.
