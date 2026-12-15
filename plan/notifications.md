# Batch-completion notification — design plan

Goal: get pinged when a batch of submitted documents has finished processing, so
there's no need to keep re-opening the pipeline UI. This is a design document;
nothing is implemented yet.

## What "done" means

A document keeps the `ocr-title` tag through **both** OCR and title generation.
paperless-gpt then swaps it to `ocr-title-done` (or `paperless-gpt-failed` on
error). So **"the batch is done" = the set of documents tagged `ocr-title`
transitions non-empty → empty.**

paperless-ngx has no notion of a "batch" — this transition is the definition to
use. It already works via
`GET /api/documents/?tags__id__all=<ocr-title-id>`.

## Channel and payload (decided)

- **Channel:** ntfy.
- **Payload:** report everything — each finished document with title, per-document
  model/key, and elapsed time.
- **Config surface:** ntfy topic + server URL as env vars in `.env`, so the target
  changes with no code edit.

## Placement and mechanism

The notifier lives in the **`semantic-search`** service — it already runs a
background thread (`indexer.start_background()`), already holds the paperless-ngx
token, and already has `pipeline.fetch_tag_names()` to resolve tag names → ids.
No new service.

- New module `paperless/semantic-search/notifier.py`, started as a sibling thread
  in `app.py` alongside the indexer.
- Poll `GET /api/documents/?tags__id__all=<ocr-title-id>` on an interval; detect the
  non-empty → empty transition; POST the ntfy notification once.

## Edge cases to handle

1. **Don't fire on startup when the queue is already empty** — only fire on a
   transition from a *seen non-empty* set to empty.
2. **Debounce mid-batch arrivals** — a new `ocr-title` doc arriving after the queue
   drains must not reset the trigger incorrectly.
3. **Failure tagging** — `paperless-gpt-failed` docs are reported as *failed*, not
   silently counted as "done".

## Two caveats baked into the design (not discovered later)

1. **`pipeline_runs` history only accrues while `/pipeline` is open** (5s poll, no
   background poller). Per-document model/key in the notification therefore cannot
   come from that table — the notifier would have to persist runs itself, or the
   notification reports title/status *without* per-run model/key. Per-doc model/key
   is marked **future work** unless the notifier also records runs.
2. **keypool `/health` is in-memory and per-request** — a container restart
   mid-document can snapshot a model/key from a different run. The notifier must
   not rely on keypool snapshots for per-document attribution.

## Open question (defer to implementation)

Whether the notifier also persists its own run records (so it *can* report
per-document model/key) or stays read-only and reports title/status only. The
read-only version is simpler and ships first; persistence is a follow-up if the
"report everything" payload genuinely needs model/key per document.
