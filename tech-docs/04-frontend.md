# Frontend Reference

The UI is two **static HTML pages** served by `semantic-search` — no framework, no build step, no npm.

```
paperless/semantic-search/static/
├── index.html     # Natural-language search page
└── pipeline.html  # OCR/title pipeline watcher + run history
```

Both are served at the root and under `/semantic/` in the cloud:

| URL | Route |
|---|---|
| `http://localhost:8090/` | `GET /` → `index.html` |
| `http://localhost:8090/pipeline` | `GET /pipeline` → `pipeline.html` |
| `https://kenidocs.duckdns.org/semantic/` | Caddy `handle_path /semantic/*` → same app |
| `https://kenidocs.duckdns.org/semantic/pipeline` | Same |

**All fetches and links are relative** (`fetch('search?q=')`, `fetch('pipeline/status')`, `href="pipeline"`, `href="./"`). Absolute paths would break under the `/semantic/` prefix (Caddy's `handle_path` strips it) where paperless-ngx would otherwise receive the request.

## `index.html` — Search page

- Search input + submit; calls `fetch('search?q=' + encodeURIComponent(term))`.
- Renders result cards: score (`(r.score * 100).toFixed(1)%`), title, snippet, link to `r.url` (built server-side as `${PAPERLESS_PUBLIC_URL}/documents/{id}/details`, `target="_blank" rel="noopener"`).
- A 401 from the server (missing/invalid session) is shown as `Search failed: HTTP 401`.
- **XSS-safe**: a single `esc()` helper escapes `& < > " '` for every interpolated value (`url`, `title`, `snippet`, id fallback).
- Shared CSS supports light/dark via `prefers-color-scheme`; no external assets.

## `pipeline.html` — Pipeline watcher

Polls every 5 seconds:

| Call | Endpoint | Renders |
|---|---|---|
| `tick()` | `GET pipeline/status` | Summary pills, active phase table, error banner |
| `tickRuns()` | `GET pipeline/runs?limit=50` | Recent runs table (OCR + title rows) |

### Summary pills

- Counts: OCR running, Title running, Queued, Failed.
- **OCR model pill**: reads `vision.last_used` (the server sets this to keypool's `last_ocr`). Shows `(fallback)` and amber style when `vision.primary && last_used !== primary`.
- Rolling averages: `avg OCR`, `avg OCR/page`, `avg title` with sample counts.

### Phase table

Columns: Document (title + `#id`), Phase badge, Elapsed (with `done/total p` pages during OCR), Est. remaining (or `over +Xs`), Progress bar.

- Phase badge classes: `b-ocr`, `b-title`, `b-queued`, `b-done`, `b-failed`.
- Running progress is capped at 95% server-side; `over_by` shows an amber bar and `over +…` instead of `0s`.
- `done` documents are excluded from the active table (count shown in the footer line: `N finished in this view`).

### Recent runs table

Columns: Document, Type badge (`ocr` / `title`), Source file, Processed file, Model, Key (`#N`), OCR seconds, Title seconds, Status, Finished timestamp.

- `run_type === 'title'` rows show `title_finished_at` and `title_seconds`; OCR rows show `ocr_finished_at`.
- All fields pass through `esc()`; timestamps are parsed client-side from the UTC values returned by the API.

### Failure behaviour

`tick()` and `tickRuns()` catch errors and render an inline banner (`Cannot reach pipeline status: …` / `Cannot load run history: …`); the polling loop keeps running. If auth is required and the session is missing, the request returns the 401 login page and the banner reports `HTTP 401`.

## Data sources

Both pages read only the `semantic-search` API:

| Page | Endpoints |
|---|---|
| `index.html` | `GET /search?q=…` |
| `pipeline.html` | `GET /pipeline/status`, `GET /pipeline/runs?limit=50` |

The API responses are filtered to the requesting user's permitted document ids when `REQUIRE_SESSION_AUTH=true` (see `07-security.md`), so the pages never display out-of-scope titles, file names or snippets.
