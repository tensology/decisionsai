# Image Edit Contract

Status: active contract for `distr/core/agent/tools/vision/image_generator.py`
(Plan 30, Phase 15, slices 15-T1 and 15-T2). The live provider call (15-T3) is
out of scope for this document.

## Request schema

`ImageEditRequest` is the normalized request passed to one provider attempt.

| Field | Type | Meaning |
| --- | --- | --- |
| `prompt` | `str` | User prompt for the generation or edit. |
| `provider` | `str` | Provider slug (`openrouter`, `kie`, `pixazo`, `openai`, `ollama`). |
| `model` | `str` | Explicit provider model id. Never silently substituted. |
| `reference_images` | `list[str]` | Validated local image paths sent to the provider. |
| `output_path` | `str \| None` | Optional destination path. |
| `style` | `str \| None` | Optional style suffix. |
| `mode` | `str` | `generate` or `edit`. |
| `max_attempts` | `int` | Per-provider attempt cap (`MAX_PROVIDER_ATTEMPTS = 2`). |
| `max_cost_usd` | `float` | Per-run cost cap (`MAX_IMAGE_COST_USD = 5.0`). |

`is_edit` is true when `reference_images` is non-empty.

## Result schema

`ImageEditResult` is the normalized outcome stored on the tool as
`_last_result`.

| Field | Type | Meaning |
| --- | --- | --- |
| `success` | `bool` | Whether an image was produced. |
| `provider` / `model` | `str \| None` | Provider/model that produced or last failed. |
| `image_base64` | `str \| None` | Base64 image payload on success. |
| `status_code` | `int \| None` | Last HTTP or provider business status code. |
| `error` | `str \| None` | User-facing failure reason. |
| `error_code` | `str \| None` | `billing_limit` for terminating billing codes. |
| `retryable` | `bool` | Whether the last failure was retryable. |
| `billing_blocked` | `bool` | True when a terminating billing code was observed. |
| `attempts` | `int` | Total provider attempts made in the run. |
| `cost_usd` | `float \| None` | Reported provider cost, when available. |
| `output_path` | `str \| None` | Saved output path, when applicable. |

The tool also exposes `_last_error`, `_last_status_code`, and `_last_cost_usd`
for the most recent provider attempt. `_generate_with_openrouter_images_endpoint`
must record the non-200 `status_code` and populate `_last_error`.

## Edit eligibility

- An edit request is any request with validated reference images.
- Edits may only route to providers that actually receive the reference image:
  `openrouter` and `kie`.
- A Kie text-to-image model is never sent an edit. It is routed to
  `google/nano-banana-edit`; if no edit-capable provider exists, the request
  fails without falling back to text-to-image.
- `pixazo`, `openai`, and `ollama` are skipped for edit requests.
- Reference paths must exist and have an image extension before routing.

## Provider order

1. Explicit `image_llm_provider` / `image_llm_model` setting.
2. OpenRouter configured models (`google/gemini-nano-banana-3`, then
   `google/gemini-3.1-flash-image`).
3. Kie.ai configured image model.
4. Pixazo configured model.
5. OpenAI configured model.

Candidates are de-duplicated by `(provider, model)` and tried in order. Edit
requests filter the list to edit-capable providers before calling.

## Retry and fallback semantics

- Each provider candidate gets at most `MAX_PROVIDER_ATTEMPTS` (2) attempts.
- A run gets at most `MAX_TOTAL_PROVIDER_ATTEMPTS` (4) paid attempts.
- Only transient failures are retried: HTTP 429, HTTP 5xx, timeouts, and
  network/connection errors.
- Non-retryable failures are not retried: HTTP 400, 401, 403, 404, 413, 422,
  billing codes, and explicit provider validation failures.
- After a candidate exhausts its attempts, the orchestrator falls back to the
  next configured candidate if one exists and the cost/attempt limits allow it.
- Failures are aggregated for edit requests; no image is saved when every
  candidate fails.

## Cost and limit handling

- `usage.cost` returned by OpenRouter is recorded in `_last_cost_usd` and
  `ImageEditResult.cost_usd`; it is never logged with secrets or image bytes.
- Accumulated cost across failed attempts is tracked per run.
- When accumulated cost reaches `MAX_IMAGE_COST_USD`, provider fallback stops
  immediately and the run returns the failure result.
- When `MAX_TOTAL_PROVIDER_ATTEMPTS` is reached, provider fallback stops.
- OpenRouter's `$1` image-output balance requirement is surfaced as
  `OpenRouter balance below $1 for image output` and treated as a billing stop.

## Immediately terminating billing codes

`TERMINATING_BILLING_CODES = {402}`.

A billing code terminates the current provider attempt immediately:

- No retry of the same provider request.
- No secondary endpoint fallback for the same provider (for example, an
  OpenRouter chat/completions HTTP 402 must not call `/api/v1/images`).
- `_last_status_code` is set to `402`, `_last_error` is populated, and the
  structured result marks `billing_blocked=True` / `error_code="billing_limit"`.

Provider mappings:

- **OpenRouter HTTP 402** on chat/completions or `/api/v1/images`: records
  `status_code=402` and `_last_error="OpenRouter balance below $1 for image output"`.
- **Kie HTTP-200 with business code 402** on `createTask` or `recordInfo`:
  records `_last_status_code=402` and a billing-limit `_last_error`, and returns
  without polling, retrying, or calling another endpoint.
- **Kie HTTP 402** from `raise_for_status()` or the text-to-image helper:
  classified as a billing limit and not retried.

The orchestrator may still try a different configured provider after a billing
stop, because each provider has independent billing. It never retries the
billing-blocked provider.

## Security and redaction

- API keys are read from settings/third-party key helpers and never logged.
- Image bytes and full base64 payloads are never logged; only hashes, sizes,
  and counts are logged.
- Error messages may include provider status codes and short error text, but
  never credentials or image data.

## Out of scope

- 15-T3 live provider call and live script execution.
- UI/browser behavior.
- Deployment and unrelated provider refactors.
