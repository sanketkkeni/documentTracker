"""Unit tests for pipeline.py â€” phase derivation and elapsed/ETA math."""

from datetime import datetime, timedelta, timezone

import pytest

import pipeline

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)

TAGS = {4: "ocr-title", 5: "ocr-title-done", 1: "other"}

# The autouse no_db fixture below replaces the module attribute; TestRecordHistory
# needs the real implementation, so keep a reference.
REAL_RECORD_HISTORY = pipeline.record_history


@pytest.fixture(autouse=True)
def clean_state():
    pipeline.reset()
    yield
    pipeline.reset()


@pytest.fixture(autouse=True)
def no_db(monkeypatch):
    """status() now writes history; keep the tests off a real database."""
    monkeypatch.setattr(pipeline, "record_history", lambda *a, **k: None)


def doc(doc_id=1, tags=(4,), title="Doc"):
    return {"id": doc_id, "title": title, "tags": list(tags)}


def run(doc_id=1, status="in_progress", started=None, finished=None):
    return {
        "document_id": doc_id,
        "status": status,
        "started_at": started,
        "finished_at": finished,
    }


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f") + "+00:00"


class TestDerivePhase:
    def test_done_tag_wins(self):
        assert pipeline.derive_phase(doc(tags=(4, 5)), TAGS, None) == "done"

    def test_no_trigger_tag_is_idle(self):
        assert pipeline.derive_phase(doc(tags=(1,)), TAGS, None) == "idle"

    def test_trigger_tag_without_run_is_queued(self):
        assert pipeline.derive_phase(doc(tags=(4,)), TAGS, None) == "queued"

    def test_in_progress_run_is_ocr(self):
        assert pipeline.derive_phase(doc(), TAGS, run(status="in_progress")) == "ocr"

    def test_completed_run_is_title(self):
        # OCR finished but the done tag is not applied yet.
        assert pipeline.derive_phase(doc(), TAGS, run(status="completed")) == "title"

    def test_failed_run_is_failed(self):
        assert pipeline.derive_phase(doc(), TAGS, run(status="failed")) == "failed"

    def test_unknown_status_with_trigger_tag_is_title(self):
        assert pipeline.derive_phase(doc(), TAGS, run(status="weird")) == "title"

    def test_unknown_tag_ids_ignored(self):
        assert pipeline.derive_phase(doc(tags=(99,)), TAGS, None) == "idle"


class TestLatestRunsByDocument:
    def test_takes_first_per_document(self):
        runs = [
            run(doc_id=1, status="completed"),
            run(doc_id=1, status="in_progress"),
            run(doc_id=2, status="in_progress"),
        ]
        latest = pipeline.latest_runs_by_document(runs)
        assert latest[1]["status"] == "completed"
        assert latest[2]["status"] == "in_progress"

    def test_skips_runs_without_document_id(self):
        latest = pipeline.latest_runs_by_document([{"status": "x"}])
        assert latest == {}


class TestCompute:
    def test_elapsed_for_ocr_phase(self):
        started = NOW - timedelta(seconds=90)
        result = pipeline.compute(
            [doc()],
            TAGS,
            [run(status="in_progress", started=iso(started))],
            now=NOW,
        )
        entry = result["documents"][0]
        assert entry["phase"] == "ocr"
        assert entry["elapsed"] == pytest.approx(90, abs=1)

    def test_elapsed_for_title_phase_uses_ocr_finish(self):
        finished = NOW - timedelta(seconds=400)
        result = pipeline.compute(
            [doc()],
            TAGS,
            [run(status="completed", finished=iso(finished))],
            now=NOW,
        )
        entry = result["documents"][0]
        assert entry["phase"] == "title"
        assert entry["elapsed"] == pytest.approx(400, abs=1)

    def test_idle_documents_are_excluded(self):
        result = pipeline.compute([doc(tags=(1,))], TAGS, [], now=NOW)
        assert result["documents"] == []

    def test_counts(self):
        docs = [
            doc(1, tags=(4,)),
            doc(2, tags=(4,)),
            doc(3, tags=(4, 5)),
        ]
        runs = [
            run(1, status="in_progress", started=iso(NOW - timedelta(seconds=5))),
            run(2, status="completed", finished=iso(NOW - timedelta(seconds=5))),
        ]
        result = pipeline.compute(docs, TAGS, runs, now=NOW)
        assert result["counts"]["ocr"] == 1
        assert result["counts"]["title"] == 1
        assert result["counts"]["done"] == 1

    def test_sorted_ocr_before_title_before_queued(self):
        docs = [doc(1, tags=(4,)), doc(2, tags=(4,)), doc(3, tags=(4,))]
        runs = [
            run(1, status="completed", finished=iso(NOW - timedelta(seconds=5))),
            run(2, status="in_progress", started=iso(NOW - timedelta(seconds=5))),
            # doc 3 has no run -> queued
        ]
        result = pipeline.compute(docs, TAGS, runs, now=NOW)
        phases = [e["phase"] for e in result["documents"]]
        assert phases == ["ocr", "title", "queued"]

    def test_missing_started_at_gives_no_elapsed(self):
        result = pipeline.compute(
            [doc()], TAGS, [run(status="in_progress")], now=NOW
        )
        assert result["documents"][0]["elapsed"] is None

    def test_naive_timestamp_treated_as_utc(self):
        naive = (NOW - timedelta(seconds=30)).replace(tzinfo=None)
        result = pipeline.compute(
            [doc()],
            TAGS,
            [run(status="in_progress", started=naive.isoformat())],
            now=NOW,
        )
        assert result["documents"][0]["elapsed"] == pytest.approx(30, abs=1)

    def test_bad_timestamp_is_ignored(self):
        result = pipeline.compute(
            [doc()], TAGS, [run(status="in_progress", started="not-a-date")], now=NOW
        )
        assert result["documents"][0]["elapsed"] is None

    def test_z_suffix_timestamp(self):
        stamp = (NOW - timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
        result = pipeline.compute(
            [doc()], TAGS, [run(status="in_progress", started=stamp)], now=NOW
        )
        assert result["documents"][0]["elapsed"] == pytest.approx(60, abs=1)

    def test_future_timestamp_clamps_to_zero(self):
        future = NOW + timedelta(seconds=100)
        result = pipeline.compute(
            [doc()], TAGS, [run(status="in_progress", started=iso(future))], now=NOW
        )
        assert result["documents"][0]["elapsed"] == 0

    def test_title_falls_back_to_document_id_when_untitled(self):
        result = pipeline.compute(
            [{"id": 7, "title": "", "tags": [4]}], TAGS, [], now=NOW
        )
        assert result["documents"][0]["title"] == "Document 7"


class TestAverages:
    def test_ocr_eta_from_run_durations(self):
        started = NOW - timedelta(seconds=100)
        finished = NOW - timedelta(seconds=40)
        runs = [run(status="completed", started=iso(started), finished=iso(finished))]
        pipeline._observe([doc()], TAGS, runs, NOW)

        result = pipeline.compute([doc()], TAGS, runs, now=NOW)
        assert result["averages"]["ocr_seconds"] == pytest.approx(60, abs=1)
        assert result["averages"]["ocr_samples"] == 1

    def test_repeated_observation_does_not_duplicate_samples(self):
        started = NOW - timedelta(seconds=100)
        finished = NOW - timedelta(seconds=40)
        runs = [
            dict(run(status="completed", started=iso(started), finished=iso(finished)),
                 job_id="job-1")
        ]
        for _ in range(5):
            pipeline._observe([doc()], TAGS, runs, NOW)

        # Five refreshes must not become five samples.
        assert len(pipeline._ocr_seconds) == 1

    def test_title_eta_from_modified_minus_ocr_finish(self):
        finished = NOW - timedelta(seconds=300)
        runs = [
            dict(
                run(status="completed", finished=iso(finished)),
                job_id="job-2",
            )
        ]
        finished_doc = {
            "id": 1,
            "title": "Doc",
            "tags": [4, 5],
            "modified": iso(finished + timedelta(seconds=25)),
        }
        pipeline._observe([finished_doc], TAGS, runs, NOW)

        assert pipeline._mean(pipeline._title_seconds) == pytest.approx(25, abs=1)

    def test_title_eta_skips_unfinished_documents(self):
        finished = NOW - timedelta(seconds=300)
        runs = [dict(run(status="completed", finished=iso(finished)), job_id="job-3")]
        still_running = {
            "id": 1,
            "title": "Doc",
            "tags": [4],  # no done tag yet
            "modified": iso(finished + timedelta(seconds=25)),
        }
        pipeline._observe([still_running], TAGS, runs, NOW)

        assert len(pipeline._title_seconds) == 0

    def test_title_eta_ignores_late_edits(self):
        finished = NOW - timedelta(seconds=7200)
        runs = [dict(run(status="completed", finished=iso(finished)), job_id="job-4")]
        edited_later = {
            "id": 1,
            "title": "Doc",
            "tags": [4, 5],
            "modified": iso(finished + timedelta(seconds=7200)),
        }
        pipeline._observe([edited_later], TAGS, runs, NOW)

        assert len(pipeline._title_seconds) == 0

    def test_title_eta_ignores_modified_before_finish(self):
        finished = NOW - timedelta(seconds=100)
        runs = [dict(run(status="completed", finished=iso(finished)), job_id="job-5")]
        doc_before = {
            "id": 1,
            "title": "Doc",
            "tags": [4, 5],
            "modified": iso(finished - timedelta(seconds=50)),
        }
        pipeline._observe([doc_before], TAGS, runs, NOW)

        assert len(pipeline._title_seconds) == 0

    def test_no_average_without_samples(self):
        result = pipeline.compute([doc()], TAGS, [], now=NOW)
        assert result["averages"]["ocr_seconds"] is None
        assert result["averages"]["title_seconds"] is None

    def test_queued_eta_sums_both_averages(self):
        pipeline._ocr_seconds.append(100.0)
        pipeline._title_seconds.append(20.0)
        result = pipeline.compute([doc()], TAGS, [], now=NOW)
        assert result["documents"][0]["eta"] == pytest.approx(120.0)

    def test_ocr_eta_applied_to_ocr_phase(self):
        pipeline._ocr_seconds.append(100.0)
        result = pipeline.compute(
            [doc()],
            TAGS,
            [run(status="in_progress", started=iso(NOW))],
            now=NOW,
        )
        assert result["documents"][0]["eta"] == pytest.approx(100.0)


class TestEstimate:
    """Progress/remaining must reflect reality, not pin at 100% while running."""

    def test_time_estimate_is_capped_below_full(self):
        # Elapsed is at the learned average: the bar must not read 100% while
        # the phase is still running.
        progress, remaining, over = pipeline._time_estimate(100.0, 100.0)
        assert progress == pipeline.PROGRESS_CAP
        assert remaining == 0.0
        assert over is None

    def test_overrun_is_reported_not_clamped(self):
        progress, remaining, over = pipeline._time_estimate(400.0, 100.0)
        assert progress == pipeline.PROGRESS_CAP
        assert remaining == 0.0
        assert over == pytest.approx(300.0)

    def test_time_estimate_without_eta_is_none(self):
        assert pipeline._time_estimate(30.0, None) == (None, None, None)
        assert pipeline._time_estimate(None, 100.0) == (None, None, None)

    def test_page_estimate_uses_the_documents_own_pace(self):
        # 2 of 5 pages in 100s -> ~50s/page -> 3 pages left -> ~150s.
        progress, remaining = pipeline._page_estimate(100.0, 2, 5, 60.0)
        assert progress == pytest.approx(0.4)
        assert remaining == pytest.approx(150.0)

    def test_page_estimate_falls_back_to_per_page_mean(self):
        # Nothing OCRed yet, total known: use the archive-wide rate.
        progress, remaining = pipeline._page_estimate(0.0, 0, 4, 30.0)
        assert progress == 0.0
        assert remaining == pytest.approx(120.0)

    def test_page_estimate_without_signal_is_none(self):
        assert pipeline._page_estimate(100.0, 0, 0, 30.0) == (None, None)
        # More pages done than the total is nonsense: ignore it.
        assert pipeline._page_estimate(100.0, 6, 5, 30.0) == (None, None)

    def test_queued_has_zero_progress_and_full_eta(self):
        pipeline._ocr_seconds.append(100.0)
        pipeline._title_seconds.append(20.0)
        entry = pipeline.compute([doc()], TAGS, [], now=NOW)["documents"][0]
        assert entry["phase"] == "queued"
        assert entry["progress"] == 0.0
        assert entry["remaining"] == pytest.approx(120.0)
        assert entry["over_by"] is None

    def test_failed_has_no_estimate(self):
        entry = pipeline.compute(
            [doc()], TAGS, [run(status="failed", started=iso(NOW))], now=NOW
        )["documents"][0]
        assert entry["phase"] == "failed"
        assert (entry["progress"], entry["remaining"], entry["over_by"]) == (
            None,
            None,
            None,
        )


class TestLiveJobProgress:
    def test_ocr_progress_uses_live_page_counters(self):
        started = NOW - timedelta(seconds=100)
        r = dict(
            run(status="in_progress", started=iso(started)),
            job_id="job-1",
        )
        result = pipeline.compute(
            [doc()],
            TAGS,
            [r],
            now=NOW,
            live_jobs={"job-1": {"pages_done": 2, "total_pages": 4}},
        )
        entry = result["documents"][0]
        assert entry["pages_done"] == 2
        assert entry["total_pages"] == 4
        assert entry["progress"] == pytest.approx(0.5)
        assert entry["remaining"] == pytest.approx(100.0)

    def test_live_job_absent_falls_back_to_time_estimate(self):
        pipeline._ocr_seconds.append(100.0)
        started = NOW - timedelta(seconds=40)
        r = dict(run(status="in_progress", started=iso(started)), job_id="job-1")
        entry = pipeline.compute(
            [doc()], TAGS, [r], now=NOW, live_jobs={}
        )["documents"][0]
        assert entry["progress"] == pytest.approx(0.4)

    def test_title_phase_ignores_page_counters(self):
        """A finished run records pages_done == total_pages; the title phase
        must not read 100% because of it."""
        pipeline._title_seconds.append(100.0)
        finished = NOW - timedelta(seconds=40)
        r = dict(
            run(status="completed", started=iso(finished), finished=iso(finished)),
            job_id="job-1",
            pages_done=4,
            total_pages=4,
        )
        entry = pipeline.compute([doc()], TAGS, [r], now=NOW)["documents"][0]
        assert entry["phase"] == "title"
        assert entry["progress"] == pytest.approx(0.4)


class TestObservePerPage:
    def test_finished_run_with_pages_feeds_the_average(self):
        started = NOW - timedelta(seconds=120)
        r = dict(
            run(status="completed", started=iso(started), finished=iso(NOW)),
            job_id="job-pages",
            total_pages=4,
        )
        pipeline._observe([doc()], TAGS, [r], NOW)
        assert pipeline._mean(pipeline._ocr_seconds_per_page) == pytest.approx(30.0)

    def test_run_without_page_total_contributes_nothing(self):
        started = NOW - timedelta(seconds=120)
        r = dict(
            run(status="completed", started=iso(started), finished=iso(NOW)),
            job_id="job-nopages",
        )
        pipeline._observe([doc()], TAGS, [r], NOW)
        assert len(pipeline._ocr_seconds_per_page) == 0


class TestFetchLiveJob:
    def test_returns_payload(self, monkeypatch):
        monkeypatch.setattr(
            pipeline.requests,
            "get",
            lambda url, timeout=None: FakeResp({"pages_done": 1, "total_pages": 3}),
        )
        assert pipeline.fetch_live_job("job-1") == {"pages_done": 1, "total_pages": 3}

    def test_missing_job_id_short_circuits(self):
        assert pipeline.fetch_live_job("") is None

    def test_unreachable_returns_none(self, monkeypatch):
        def boom(url, timeout=None):
            raise pipeline.requests.RequestException("gone")

        monkeypatch.setattr(pipeline.requests, "get", boom)
        assert pipeline.fetch_live_job("job-1") is None

    def test_non_dict_payload_is_none(self, monkeypatch):
        monkeypatch.setattr(
            pipeline.requests, "get", lambda url, timeout=None: FakeResp(["nope"])
        )
        assert pipeline.fetch_live_job("job-1") is None


class FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class TestStatus:
    def test_gathers_and_computes(self, monkeypatch):
        monkeypatch.setattr(
            pipeline, "fetch_documents", lambda: [doc(tags=(4,))]
        )
        monkeypatch.setattr(pipeline, "fetch_tag_names", lambda: TAGS)
        monkeypatch.setattr(
            pipeline,
            "fetch_runs",
            lambda limit=100: [run(status="in_progress", started=iso(NOW))],
        )
        monkeypatch.setattr(pipeline, "fetch_vision_model", lambda: None)
        result = pipeline.status()
        assert result["error"] is None
        assert result["counts"]["ocr"] == 1
        assert result["checked_at"] is not None

    def test_includes_vision_block(self, monkeypatch):
        monkeypatch.setattr(pipeline, "fetch_documents", lambda: [])
        monkeypatch.setattr(pipeline, "fetch_tag_names", lambda: TAGS)
        monkeypatch.setattr(pipeline, "fetch_runs", lambda limit=100: [])
        monkeypatch.setattr(
            pipeline,
            "fetch_vision_model",
            lambda: {"primary": "gemini-3.8-flash", "last_used": "gemini-3.6-flash"},
        )
        result = pipeline.status()
        assert result["vision"]["last_used"] == "gemini-3.6-flash"

    def test_reports_error_instead_of_raising(self, monkeypatch):
        def boom():
            raise RuntimeError("paperless down")

        monkeypatch.setattr(pipeline, "fetch_documents", boom)
        result = pipeline.status()
        assert "paperless down" in result["error"]
        assert result["documents"] == []
        assert result["vision"] is None

    def test_polls_live_jobs_for_in_progress_runs_only(self, monkeypatch):
        monkeypatch.setattr(pipeline, "fetch_documents", lambda: [doc()])
        monkeypatch.setattr(pipeline, "fetch_tag_names", lambda: TAGS)
        monkeypatch.setattr(pipeline, "fetch_vision_model", lambda: None)
        seen = []
        started = NOW - timedelta(seconds=100)

        def fake_live(job_id):
            seen.append(job_id)
            return {"pages_done": 1, "total_pages": 4}

        monkeypatch.setattr(pipeline, "fetch_live_job", fake_live)
        monkeypatch.setattr(
            pipeline,
            "fetch_runs",
            lambda limit=100: [
                dict(
                    run(status="in_progress", started=iso(started)),
                    job_id="running",
                ),
                dict(
                    run(status="completed", started=iso(started), finished=iso(started)),
                    job_id="finished",
                    document_id=2,
                ),
            ],
        )

        result = pipeline.status()

        # Only the in-flight run is polled; finished runs are pruned upstream.
        assert seen == ["running"]
        entry = next(d for d in result["documents"] if d["id"] == 1)
        assert entry["pages_done"] == 1
        assert entry["total_pages"] == 4

    def test_live_job_lookup_failure_is_not_fatal(self, monkeypatch):
        monkeypatch.setattr(pipeline, "fetch_documents", lambda: [doc()])
        monkeypatch.setattr(pipeline, "fetch_tag_names", lambda: TAGS)
        monkeypatch.setattr(pipeline, "fetch_vision_model", lambda: None)
        monkeypatch.setattr(pipeline, "fetch_live_job", lambda job_id: None)
        monkeypatch.setattr(
            pipeline,
            "fetch_runs",
            lambda limit=100: [
                dict(run(status="in_progress", started=iso(NOW)), job_id="job-1")
            ],
        )

        result = pipeline.status()
        assert result["error"] is None
        assert result["documents"][0]["progress"] is None


class TestStoredFilename:
    """The API's archived_file_name is a display name, not the file on disk."""

    def test_strips_the_created_date(self):
        assert (
            pipeline.stored_filename(
                {
                    "created": "2026-11-30",
                    "archived_file_name": "2026-11-30 College marksheet - X.pdf",
                }
            )
            == "College marksheet - X.pdf"
        )

    def test_keeps_a_name_without_the_date(self):
        assert (
            pipeline.stored_filename(
                {"created": "2026-11-30", "archived_file_name": "Ration Card.pdf"}
            )
            == "Ration Card.pdf"
        )

    def test_only_the_leading_date_is_removed(self):
        assert (
            pipeline.stored_filename(
                {
                    "created": "2026-11-29",
                    "archived_file_name": "2026-11-29 2026-11-29 Report.pdf",
                }
            )
            == "2026-11-29 Report.pdf"
        )

    def test_missing_created_keeps_name(self):
        assert (
            pipeline.stored_filename({"archived_file_name": "A.pdf"}) == "A.pdf"
        )

    def test_no_archive_is_none(self):
        assert pipeline.stored_filename({}) is None
        assert pipeline.stored_filename({"archived_file_name": None}) is None

    def test_date_prefix_requires_a_space(self):
        """A title that merely starts with the date must not be truncated."""
        assert (
            pipeline.stored_filename(
                {"created": "2026-11-30", "archived_file_name": "2026-11-30.pdf"}
            )
            == "2026-11-30.pdf"
        )


class TestPersistRuns:
    """Durable history: OCR row on completion, title fields once the doc is done."""

    VISION = {
        "primary": "gemini-3.8-flash",
        "last_ocr": "gemini-3.6-flash",
        "last_title": "gemini-3.5-flash-lite",
        "last_ocr_key": 2,
        "last_title_key": 1,
    }

    def _run(self, doc_id=1, status="completed", elapsed=148.0, job="job-1"):
        started = NOW - timedelta(seconds=elapsed)
        return {
            "job_id": job,
            "document_id": doc_id,
            "status": status,
            "started_at": iso(started),
            "finished_at": iso(NOW),
        }

    def test_records_ocr_model_and_key_from_vision(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            pipeline.db, "upsert_run", lambda conn, run: calls.append(run)
        )
        monkeypatch.setattr(pipeline.db, "upsert_title_run", lambda *a: None)

        pipeline.persist_runs(None, [doc()], TAGS, [self._run()], self.VISION)

        assert calls[0]["job_id"] == "job-1"
        assert calls[0]["paperless_doc_id"] == 1
        assert calls[0]["llm_model"] == "gemini-3.6-flash"
        assert calls[0]["api_key"] == 2
        assert calls[0]["ocr_seconds"] == 148.0

    def test_records_source_and_processed_files(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            pipeline.db, "upsert_run", lambda conn, run: calls.append(run)
        )
        monkeypatch.setattr(pipeline.db, "upsert_title_run", lambda *a: None)
        d = doc()
        d["original_file_name"] = "IMG20261118123819.jpg"
        d["archived_file_name"] = "Marriage certificate.pdf"

        pipeline.persist_runs(None, [d], TAGS, [self._run()], self.VISION)

        assert calls[0]["source_file"] == "IMG20261118123819.jpg"
        assert calls[0]["processed_file"] == "Marriage certificate.pdf"

    def test_missing_document_leaves_files_none(self, monkeypatch):
        """A run for a document not in the page still records, without paths."""
        calls = []
        monkeypatch.setattr(
            pipeline.db, "upsert_run", lambda conn, run: calls.append(run)
        )
        monkeypatch.setattr(pipeline.db, "upsert_title_run", lambda *a: None)

        pipeline.persist_runs(None, [], TAGS, [self._run()], self.VISION)

        assert calls[0]["source_file"] is None
        assert calls[0]["processed_file"] is None

    def test_failed_run_has_no_model(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            pipeline.db, "upsert_run", lambda conn, run: calls.append(run)
        )
        monkeypatch.setattr(pipeline.db, "upsert_title_run", lambda *a: None)

        pipeline.persist_runs(
            None, [doc()], TAGS, [self._run(status="failed")], self.VISION
        )

        assert calls[0]["llm_model"] is None
        # A failed run may never have consumed a key, so indexing one would be
        # a lie.
        assert calls[0]["api_key"] is None
        assert calls[0]["status"] == "failed"

    def test_no_vision_means_no_model(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            pipeline.db, "upsert_run", lambda conn, run: calls.append(run)
        )
        monkeypatch.setattr(pipeline.db, "upsert_title_run", lambda *a: None)

        pipeline.persist_runs(None, [doc()], TAGS, [self._run()], None)

        assert calls[0]["llm_model"] is None
        assert calls[0]["api_key"] is None

    def test_done_document_gets_title_run(self, monkeypatch):
        monkeypatch.setattr(pipeline.db, "upsert_run", lambda c, r: None)
        titles = []
        monkeypatch.setattr(
            pipeline.db,
            "upsert_title_run",
            lambda conn, run: titles.append(run),
        )
        finished = doc(tags=(4, 5))
        finished["modified"] = iso(NOW + timedelta(seconds=2))

        pipeline.persist_runs(None, [finished], TAGS, [self._run()], self.VISION)

        assert len(titles) == 1
        # A title run is its own row, keyed off the OCR job id.
        assert titles[0]["job_id"] == "job-1:title"
        assert titles[0]["paperless_doc_id"] == 1
        assert titles[0]["title_seconds"] == 2.0
        # The title row records the model that served the title (LLM_MODEL), not
        # the OCR model, and the key that served it.
        assert titles[0]["llm_model"] == "gemini-3.5-flash-lite"
        assert titles[0]["api_key"] == 1

    def test_unfinished_document_gets_no_title(self, monkeypatch):
        monkeypatch.setattr(pipeline.db, "upsert_run", lambda c, r: None)
        titles = []
        monkeypatch.setattr(
            pipeline.db, "upsert_title_run", lambda *a: titles.append(a)
        )

        # Trigger tag only, so the title is still running.
        pipeline.persist_runs(None, [doc(tags=(4,))], TAGS, [self._run()], self.VISION)

        assert titles == []

    def test_skips_runs_without_finish_or_job_id(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            pipeline.db, "upsert_run", lambda conn, run: calls.append(run)
        )
        monkeypatch.setattr(pipeline.db, "upsert_title_run", lambda *a: None)

        pipeline.persist_runs(
            None,
            [doc()],
            TAGS,
            [
                run(status="in_progress", started=iso(NOW)),  # no finished_at
                {"document_id": 2, "status": "completed", "finished_at": iso(NOW)},
            ],
            self.VISION,
        )

        assert calls == []

    def test_negative_duration_is_dropped(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            pipeline.db, "upsert_run", lambda conn, run: calls.append(run)
        )
        monkeypatch.setattr(pipeline.db, "upsert_title_run", lambda *a: None)
        backwards = self._run()
        backwards["started_at"] = iso(NOW + timedelta(seconds=30))

        pipeline.persist_runs(None, [doc()], TAGS, [backwards], self.VISION)

        assert calls[0]["ocr_seconds"] is None

    def test_long_gap_is_not_counted_as_title(self, monkeypatch):
        monkeypatch.setattr(pipeline.db, "upsert_run", lambda c, r: None)
        titles = []
        monkeypatch.setattr(
            pipeline.db, "upsert_title_run", lambda *a: titles.append(a)
        )
        finished = doc(tags=(4, 5))
        finished["modified"] = iso(NOW + timedelta(seconds=pipeline.MAX_TITLE_SECONDS + 1))

        pipeline.persist_runs(None, [finished], TAGS, [self._run()], self.VISION)

        assert titles == []

    def test_only_the_latest_run_gets_the_title(self, monkeypatch):
        """Retries create several runs; only the newest produced the title.

        Seen live on doc 50: three runs all got the same title_finished_at with
        inflated durations of 1414s, 1481s and 2380s.
        """
        monkeypatch.setattr(pipeline.db, "upsert_run", lambda c, r: None)
        titles = []
        monkeypatch.setattr(
            pipeline.db,
            "upsert_title_run",
            lambda conn, run: titles.append(run["job_id"]),
        )
        finished = doc(tags=(4, 5))
        finished["modified"] = iso(NOW + timedelta(seconds=2))

        # Newest first, as paperless-gpt returns them.
        runs = [
            self._run(job="latest"),
            self._run(job="retry-1"),
            self._run(job="retry-2"),
        ]

        pipeline.persist_runs(None, [finished], TAGS, runs, self.VISION)

        assert titles == ["latest:title"]


class TestRecordHistory:
    """The history write must never break the live page."""

    def test_writes_and_creates_schema_once(self, monkeypatch):
        monkeypatch.setattr(pipeline, "_schema_ready", False)
        created = []
        written = []

        class Conn:
            def close(self):
                pass

        monkeypatch.setattr(pipeline.db, "connect", lambda: Conn())
        monkeypatch.setattr(
            pipeline.db, "init_schema", lambda conn: created.append(conn)
        )
        monkeypatch.setattr(
            pipeline.db,
            "upsert_run",
            lambda conn, run: written.append(run),
        )
        monkeypatch.setattr(pipeline.db, "upsert_title_run", lambda *a: None)

        r = run(status="completed", started=iso(NOW), finished=iso(NOW))
        r["job_id"] = "j1"
        REAL_RECORD_HISTORY([doc()], TAGS, [r], {"last_ocr": "m"})
        REAL_RECORD_HISTORY([doc()], TAGS, [r], {"last_ocr": "m"})

        assert len(created) == 1, "schema must not be re-created on every poll"
        assert len(written) == 2

    def test_unreachable_db_is_logged_not_raised(self, monkeypatch):
        monkeypatch.setattr(pipeline, "_schema_ready", False)

        def boom():
            raise RuntimeError("no db")

        monkeypatch.setattr(pipeline.db, "connect", boom)

        REAL_RECORD_HISTORY([], TAGS, [], None)  # must not raise

    def test_write_failure_is_logged_not_raised(self, monkeypatch):
        monkeypatch.setattr(pipeline, "_schema_ready", True)
        closed = {"v": False}

        class Conn:
            def close(self):
                closed["v"] = True

        def boom(*a):
            raise RuntimeError("insert failed")

        monkeypatch.setattr(pipeline.db, "connect", lambda: Conn())
        monkeypatch.setattr(pipeline.db, "upsert_run", boom)

        r = run(status="completed", started=iso(NOW), finished=iso(NOW))
        r["job_id"] = "j1"
        REAL_RECORD_HISTORY([doc()], TAGS, [r], None)

        assert closed["v"] is True


class TestFetchVisionModel:
    def test_reads_keypool_health(self, monkeypatch):
        class Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"vision": {"primary": "a", "last_used": "b"}}

        monkeypatch.setattr(pipeline.requests, "get", lambda *a, **k: Resp())
        assert pipeline.fetch_vision_model() == {"primary": "a", "last_used": "b"}

    def test_prefers_last_ocr_over_last_used(self, monkeypatch):
        """The title model runs second and would otherwise claim the OCR pill."""

        class Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return {
                    "vision": {
                        "primary": "gemini-3.8-flash",
                        "last_used": "gemini-3.5-flash-lite",
                        "last_ocr": "gemini-3.6-flash",
                    }
                }

        monkeypatch.setattr(pipeline.requests, "get", lambda *a, **k: Resp())
        vision = pipeline.fetch_vision_model()
        assert vision["last_used"] == "gemini-3.6-flash"

    def test_null_last_ocr_overrides_a_stale_last_used(self, monkeypatch):
        class Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return {
                    "vision": {
                        "primary": "p",
                        "last_used": "title-model",
                        "last_ocr": None,
                    }
                }

        monkeypatch.setattr(pipeline.requests, "get", lambda *a, **k: Resp())
        assert pipeline.fetch_vision_model()["last_used"] is None

    def test_non_dict_vision_is_passed_through(self, monkeypatch):
        class Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"vision": "nonsense"}

        monkeypatch.setattr(pipeline.requests, "get", lambda *a, **k: Resp())
        assert pipeline.fetch_vision_model() == "nonsense"

    def test_returns_none_when_unreachable(self, monkeypatch):
        def boom(*a, **k):
            raise pipeline.requests.ConnectionError("no keypool")

        monkeypatch.setattr(pipeline.requests, "get", boom)
        assert pipeline.fetch_vision_model() is None

    def test_returns_none_on_bad_json(self, monkeypatch):
        class Resp:
            def raise_for_status(self):
                pass

            def json(self):
                raise ValueError("not json")

        monkeypatch.setattr(pipeline.requests, "get", lambda *a, **k: Resp())
        assert pipeline.fetch_vision_model() is None

    def test_missing_vision_key_returns_none(self, monkeypatch):
        class Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"status": "ok"}

        monkeypatch.setattr(pipeline.requests, "get", lambda *a, **k: Resp())
        assert pipeline.fetch_vision_model() is None


class TestFetch:
    def test_fetch_runs_returns_empty_on_error(self, monkeypatch):
        def boom(*a, **k):
            raise pipeline.requests.RequestException("nope")

        monkeypatch.setattr(pipeline.requests, "get", boom)
        assert pipeline.fetch_runs() == []

    def test_fetch_runs_returns_empty_on_bad_json(self, monkeypatch):
        monkeypatch.setattr(
            pipeline.requests, "get", lambda *a, **k: FakeResp.__new__(FakeResp)
        )

        class Bad(FakeResp):
            def json(self):
                raise ValueError("nope")

        monkeypatch.setattr(pipeline.requests, "get", lambda *a, **k: Bad({}))
        assert pipeline.fetch_runs() == []

    def test_fetch_documents_pages(self, monkeypatch):
        pages = [
            {"results": [doc(1)], "next": "http://x?page=2"},
            {"results": [doc(2)], "next": None},
        ]

        def fake_get(url, headers=None, timeout=None):
            return FakeResp(pages.pop(0))

        monkeypatch.setattr(pipeline.requests, "get", fake_get)
        docs = pipeline.fetch_documents()
        assert [d["id"] for d in docs] == [1, 2]

    def test_fetch_tag_names(self, monkeypatch):
        monkeypatch.setattr(
            pipeline.requests,
            "get",
            lambda *a, **k: FakeResp({"results": [{"id": 4, "name": "ocr-title"}]}),
        )
        assert pipeline.fetch_tag_names() == {4: "ocr-title"}


class TestEndpoints:
    def test_pipeline_status_endpoint(self, monkeypatch):
        from fastapi.testclient import TestClient

        import app as search_app

        monkeypatch.setattr(
            search_app.pipeline,
            "status",
            lambda: {"documents": [], "counts": {}, "averages": {}},
        )
        monkeypatch.setattr(search_app.indexer, "start_background", lambda: None)

        with TestClient(search_app.app) as client:
            resp = client.get("/pipeline/status")

        assert resp.status_code == 200
        assert resp.json()["documents"] == []

    def test_pipeline_page_served(self, monkeypatch):
        from fastapi.testclient import TestClient

        import app as search_app

        monkeypatch.setattr(search_app.indexer, "start_background", lambda: None)

        with TestClient(search_app.app) as client:
            resp = client.get("/pipeline")

        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        assert "Pipeline" in resp.text

