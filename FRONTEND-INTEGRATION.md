# Frontend integration — mtrends.online

Base URL: `https://api.mtrends.online` in production — the `mtrends-media-api` Worker in Flames-ui/meta-trends, which fronts this backend running in a Cloudflare Container (job ids are chosen by the Worker; see DEPLOYMENT.md). For local development, `http://localhost:8000`. Everything below is under `/api/v1`. Full reference: API.md; live schema: `/docs`.

## 1. Configure the backend for your frontend
- `CORS_ORIGINS=https://mtrends.online,https://www.mtrends.online` (add preview domains you use; `*` is refused in production).
- `PUBLIC_BASE_URL=https://api.mtrends.online` once the custom domain is live. Without it, links are built from the request host; they are absolute either way.

## 2. Response envelope
```ts
type Ok<T>  = { success: true;  data: T; request_id: string };
type Err    = { success: false; error: { code: string; message: string; details: object }; request_id: string };
```
Show `error.message` to users (it is written for them). Log `request_id` with bug reports. Every HTTP error, including 413/429, uses this shape and carries CORS headers.

## 3. What to show
- `GET /platforms` → render download tools only for platforms whose `status` is `supported_tested` or `supported_with_limitations` (show `notes` for the latter). Hide `unsupported` / `official_api_only`; for `requires_authorized_authentication` show `auth_note`.
- `GET /tools` → tool catalogue: `id, name, category, method, path, input, outputs, options, async_job`, plus `status, limitations, accepts, content_type, fields[]` (2.2.0). Build forms from `fields` (type, required, default, min/max, choices); show `limitations` when `status` is `implemented_with_limitations`; the server validates the same ranges and answers 422 `invalid_parameter` with a readable message.

## 4. Download flow
```ts
const api = "https://api.mtrends.online/api/v1";
const a = await (await fetch(`${api}/media/analyze`, { method: "POST", headers: {"Content-Type": "application/json"},
  body: JSON.stringify({ url }) })).json();            // title, thumbnail, duration, qualities[], formats[]
const j = await (await fetch(`${api}/media/download`, { method: "POST", headers: {"Content-Type": "application/json"},
  body: JSON.stringify({ url, mode: "video", quality: "720" }) })).json();   // 202
const job = await poll(j.data.status_url);
```
`mode`: `video` | `audio` (`audio_format`: mp3, m4a, opus, wav, flac) | `thumbnail`.

## 5. Tool flow (upload)
```ts
const fd = new FormData();
fd.append("file", file);          // or source_job_id + source_output + source_token to chain
fd.append("start", "5"); fd.append("end", "20");
const r = await fetch(`${api}/tools/trim`, { method: "POST", body: fd });   // 202 (inspect: 200, synchronous)
```
Upload limit: `MAX_UPLOAD_MB` (200 MB default) → 413 `too_large`. Check `file.size` before uploading.

## 6. Polling and progress
```ts
async function poll(statusUrl: string) {
  for (;;) {
    const { data } = await (await fetch(statusUrl)).json();
    render(data.status, data.stage, data.progress);   // progress null → indeterminate bar + stage text
    if (["succeeded", "failed", "cancelled", "expired"].includes(data.status)) return data;
    await new Promise(r => setTimeout(r, 1500));
  }
}
```
- Poll every 1–2 s. Polling has its own limit (240/min/IP), separate from other requests.
- Cancel: `POST /jobs/{id}/cancel`. A queued job is cancelled immediately; a running one shows `stage: "cancelling"` first.
- On `failed`, show `error.message`. `worker_restarted` / `worker_shutdown` mean "please try again"; `invalid_output` means the platform or file gave us nothing usable.

## 7. Delivering files
- `outputs[]`: `name, filename, mime, label, size_bytes, download_url, expires_at, token` (+ `media`: duration, dimensions, streams — downloads included since 2.2.0).
- `download_url` is absolute and signed; use it in `<a href download>` or `<video src>` (HTTP Range supported). With S3 it redirects to a presigned URL.
- Files are deleted `JOB_TTL_SECONDS` (1 h default) after the job finished — show `expires_at`.
- To chain tools, pass `source_job_id`, `source_output` (= `name`) and `source_token` (= `token`).

## 8. Rate limits
30 requests/min and 60 jobs/hour per IP by default; at most 3 active jobs per IP. 429 responses include `Retry-After` when known; disable the button and show the message.

## 9. Legacy endpoints
`/download`, `/preview`, `/info`, `/api/video/analyze`, `/api/video/download-file/{id}`, `/fetch/raw` still work for the old frontend. New code should use `/api/v1`.
