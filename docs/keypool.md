# Keypool — Gemini API key rotation

## Why it exists

Google's Gemini API rate limits apply **per project, not per API key**. Each API
key you generate inside one project shares that project's quota. But keys from
*separate* projects each get their own daily allowance.

The free tier allows ~20 generate requests/day. A single document costs two
generate calls (OCR + title), so an archive of scans burns through one key fast.

`keypool` holds several keys (one per project) and rotates to the next when the
current one reports it is out of quota — no manual `.env` edit, no container
recreate, no interrupted OCR job.

## How it works

```
paperless-gpt    (generation: OCR + title) ─┐
                                            ├─> keypool:8091 ─> generativelanguage.googleapis.com
semantic-search  (embeddings)             ─┘
```

For every request it:

1. Picks the current key for that **bucket** — `generation:<model>` or
   `embedding:<model>`.
2. Forwards the request to Google with that key substituted in
   (`x-goog-api-key` header and `key=` query param).
3. On `429` it reads Google's `quotaId`/`retryDelay`:
   - **Per-day** (`PerDay`, retry in hours) → parks that key **for that model**
     until midnight Pacific, switches to the next key, retries.
   - **Per-minute** (`PerMinute`, retry in seconds) → skips that key for this
     request only; it stays in rotation for the next one.
4. On `400/401/403` (bad key) it skips that key for this request only.
5. On `503` (transient capacity) it retries once, then passes the error through
   (callers already retry these).
6. Returns the successful response unchanged.

Callers never see a `429`, so no document fails and no second paid OCR pass
happens.

### Buckets: model, not just line

| Path contains | Bucket |
|---|---|
| `:generateContent`, `:streamGenerateContent` | `generation:<model>` (e.g. `generation:gemini-3.8-flash`) |
| `:embedContent`, `:batchEmbedContents` | `embedding:<model>` |

Google meters free-tier quota **per model, per day**. An exhausted
`gemini-3.8-flash` key still serves `gemini-3.5-flash-lite`, and embeddings have
their own allowance. Tracking per model means a day-out OCR key is not wrongly
parked for title generation.

## Configuration

### The keys file

`paperless/gemini.api` (gitignored, bind-mounted read-only into the container):

```
# one key per line, one Google project each
AQ.Ab...key1
AQ.Ab...key2
AQ.Ab...key3
```

- Blank lines and `#` comments are ignored.
- **Edits take effect on the next request** — the file is re-read when its
  mtime changes. No restart needed.
- Adding a key mid-day: if all current keys are exhausted, the new one is picked
  up immediately.

### The OCR model fallback list

`paperless/gemini-ocr-models.api` (tracked in git — it holds no secrets):

```
gemini-3.8-flash        # primary
gemini-3.7-flash
gemini-3.6-flash
gemini-3.5-flash
gemini-3.5-flash-lite
```

- **First line is the primary.** The rest are tried in order.
- A model moves to the next one when it fails on **every key** — busy
  (`503`) or out of daily quota — or when it answers `200 OK` with **no
  content** (see below).
- Same live-reload rule as the keys file: edits apply on the next request, no
  restart.
- Missing or empty file = no fallback, single-model behaviour.

**An empty `200` also triggers a fallback.** Google can return `200 OK` with a
candidate carrying no text, and paperless-gpt then fails the page outright
(`a candidate with no content`). keypool detects that and tries the **next
model** — but it does *not* rotate keys first, because an empty answer is a
property of (model, page), not of the key: another key would repeat the same
expensive OCR call for the same nothing. Measured on doc 51, `3.6-flash`
answered empty and `3.5-flash` transcribed the page fine; before this rule the
chain stopped at the empty response and the document failed three times.

The detector only fires on `200` + JSON + a top-level `candidates` key, so
embedding responses (which have no candidates) and error bodies are never
mistaken for empty.

**Only the primary expands into a chain.** A request for any other model is used
as-is, which is what keeps title generation on `gemini-3.5-flash-lite` and keeps
embeddings out of the chain entirely. Without that rule a busy OCR model would
silently start serving title calls.

Why it lives in keypool rather than paperless-gpt: paperless-gpt accepts one
`VISION_LLM_MODEL` and cannot fall back. keypool already rewrites the key on
every request, so rewriting the model segment of the path is the same job — and
paperless-gpt never learns a substitution happened.

### Env vars (set in `docker-compose.yml`)

| Service | Variable | Value |
|---|---|---|
| `paperless-gpt` | `GOOGLE_GEMINI_BASE_URL` | `http://keypool:8091` |
| `semantic-search` | `EMBEDDING_BASE_URL` | `http://keypool:8091` |
| `semantic-search` | `KEYPOOL_BASE_URL` | `http://keypool:8091` (reads `/health` for the pipeline page) |

`GOOGLEAI_API_KEY` and `EMBEDDING_API_KEY` stay in `.env` because both services
validate that they are non-empty at startup — but they are repurposed as the
**keypool shared token**: the callers send them to keypool, which checks them
against `KEYPOOL_TOKEN` (401 on mismatch) and then substitutes a real key from
`gemini.api`. **`gemini.api` is the source of truth.**

### Keypool's own env

| Variable | Default | Meaning |
|---|---|---|
| `UPSTREAM_BASE` | `https://generativelanguage.googleapis.com` | Where requests are forwarded |
| `KEYS_FILE` | `/secrets/gemini.api` | Path to the key list |
| `VISION_MODELS_FILE` | `/secrets/gemini-ocr-models.api` | Path to the OCR fallback list |
| `UPSTREAM_TIMEOUT` | `900` | Per-request timeout in seconds. Set in compose. Keep it generous — a 40 MP page on `gemini-3.8-flash` with thinking can take 4–6 minutes, and a call cut off here loses that page's OCR (and its cost). |
| `KEYPOOL_TOKEN` | (empty) | Shared secret callers must present (as `x-goog-api-key` or `?key=`). Empty disables the check. `/health` stays open for the pipeline page. |

## Checking state

The health endpoint shows which key is current and which are parked, per line:

```powershell
docker compose -f paperless/docker-compose.yml exec keypool python -c `
  "import urllib.request;print(urllib.request.urlopen('http://localhost:8091/health').read().decode())"
```

```json
{"status":"ok","keys":5,
 "buckets":{
   "generation:gemini-3.8-flash":{"current":1,"exhausted":[1,2,3]},
   "generation:gemini-3.7-flash":{"current":1,"exhausted":[1,2,3,4,5]},
   "generation:gemini-3.6-flash":{"current":1,"exhausted":[]}},
 "vision":{"primary":"gemini-3.8-flash",
           "fallback":["gemini-3.7-flash","gemini-3.6-flash","gemini-3.5-flash","gemini-3.5-flash-lite"],
           "last_used":"gemini-3.5-flash-lite",
           "last_ocr":"gemini-3.6-flash",
           "last_title":"gemini-3.5-flash-lite",
           "last_ocr_key":1,
           "last_title_key":2}}
```

Each bucket is independent, so this reads: keys 1–3 are out of
`gemini-3.8-flash` quota, all five are out of `gemini-3.7-flash`, and
`gemini-3.6-flash` is untouched. `vision.last_ocr` is the model that actually
served the most recent **OCR** request — compare it to `vision.primary` to see
whether a fallback is in play. `last_ocr_key` / `last_title_key` are the
`gemini.api` key indices (1-based) that served them.

**`last_used`, `last_ocr` and `last_title` are separate on purpose.** OCR and
title are both `generateContent` on the same `generation` line, and
paperless-gpt runs the title about a second after the OCR, so `last_used`
normally holds the *title* model. Anything that labels itself "OCR model" must
read `last_ocr`. Only a request for the primary model sets it, so the title
model can never claim it; a generation request for any other model sets
`last_title` instead. The pipeline history records both model and key per run.

The container has no `curl`, hence the `python -c` form.

## Logs

```powershell
docker compose -f paperless/docker-compose.yml logs -f keypool
```

**Every line names the model**, so a substitution is visible without guessing:

| Line | Meaning |
|---|---|
| `loaded 3 key(s)` | Keys file (re)read |
| `loaded 5 OCR model(s) from /secrets/gemini-ocr-models.api` | Fallback list (re)read |
| `key #1 out for the day on generation:gemini-3.8-flash (1/3 used)` | Daily quota for that model |
| `key #1 hit a per-minute limit on generation:gemini-3.8-flash; trying next key` | Per-minute limit; key not parked |
| `key #1 rejected request (401) on generation:gemini-3.8-flash; trying next key` | Invalid key skipped |
| `key #2: model busy (503) on generation:gemini-3.7-flash; trying next key` | Model busy, rotating key first |
| `generation:gemini-3.8-flash failed on all 3 key(s); falling back to gemini-3.7-flash` | **Model switch** |
| `model gemini-3.6-flash returned 200 with no content via key #1 (finishReason=STOP); trying next model` | Empty answer: skip remaining keys, go to next model |
| `POST /v1beta/models/gemini-3.6-flash:generateContent -> 200 (key #1, generation:gemini-3.6-flash, fallback)` | Served by a fallback (`fallback` appears only then) |
| `POST /v1beta/models/gemini-3.8-flash:generateContent -> 200 (key #2, generation:gemini-3.8-flash)` | Served by the primary |

## Behaviour worth knowing

- **State is in memory.** A keypool restart forgets which keys were exhausted and
  tries key #1 again. It gets a `429`, is marked exhausted, and rotation resumes
  — one wasted request per bucket. Nothing else is affected.
- **Quota resets at midnight Pacific** for the per-day limit, matching Google's
  accounting.
- **Per-minute 429s are not parked for the day.** The proxy distinguishes them by
  `quotaId` (`PerMinute` vs `PerDay`) and `retryDelay` (seconds vs hours), so a
  bursty minute rotates instead of losing a key for 24h.
- **Only Gemini routes through keypool.** The OpenAI/Voyage embedders still go
  direct.
- **No host port.** `keypool` is reachable only on the compose network, so the
  keys are not exposed to the LAN.
- **Key format:** both `AIza...` (legacy) and `AQ.Ab...` (mid-2026 onward) are
  valid. An `AQ.` key is not a mistake.
- **Verified:** rotation has fired in production — `/health` showed key #1
  exhausted on a generation bucket with the next key serving, and OCR continued
  with no interrupted jobs.
