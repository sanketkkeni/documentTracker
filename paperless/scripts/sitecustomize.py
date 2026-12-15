"""Duplicate detection fixes for paperless-ngx.

Two problems, both fixed here rather than by editing files inside the image:

1. **Trashed documents counted as duplicates.** paperless-ngx rejects a
   re-uploaded file when *any* document matches its SHA-256, including one
   sitting in the trash, so you cannot delete a document and re-add its source
   without emptying the trash first. Only live matches are treated as
   duplicates here.

2. **Orientation repair made the checksums disagree.** Android cameras write
   EXIF Orientation = 0, which img2pdf rejects, so `fix-orientation.py` repairs
   it as a pre-consume script. But paperless-ngx hashes the *original* for the
   duplicate check while storing the checksum of the repaired *working copy*, so
   a re-uploaded phone photo never matched and every one could be added twice.

   The hashes are aligned here by hashing the *repaired result* without touching
   the original: the source file in the consume folder may not even be writable
   by the worker, and rewriting a user's input file is not something a duplicate
   check should do.

Because the checksums no longer match upstream's raw-hash comparison, this
wrapper owns the whole check rather than delegating.

Loaded via PYTHONPATH + sitecustomize, so it applies to the webserver and the
Celery worker without touching files inside the image. Enabled by
PAPERLESS_DEDUPE_IGNORE_TRASH; disabled it does nothing at all.
"""

import logging
import os

log = logging.getLogger("sitecustomize")

_ENABLED = os.getenv("PAPERLESS_DEDUPE_IGNORE_TRASH", "").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)


def _candidate_checksums(original):
    """Checksums a document might have been stored under.

    The raw file's own checksum covers everything that needed no repair; the
    repaired checksum covers files `fix-orientation.py` rewrote. "Needs repair"
    includes a *valid* tag that OSD contradicts, not just an invalid one: a
    sideways page with a stale Orientation = 1 is repaired too, so its stored
    checksum differs from the raw upload.
    """
    from pathlib import Path

    from documents.utils import compute_checksum

    sums = {compute_checksum(Path(original))}

    try:
        import shutil
        import tempfile

        from orientation import decide_repair, repair_in_place

        if decide_repair(original) is None:
            return sums

        with tempfile.TemporaryDirectory() as tmpdir:
            scratch = Path(tmpdir) / "repaired.jpg"
            shutil.copyfile(original, scratch)
            repair_in_place(scratch)
            sums.add(compute_checksum(scratch))
    except Exception:
        # The raw checksum is still a valid candidate.
        log.debug("duplicate check: orientation repair probe failed", exc_info=True)

    return sums


def _patch() -> None:
    try:
        from pathlib import Path

        from documents.consumer import ConsumerPreflightPlugin
        from documents.models import Document

        cls = ConsumerPreflightPlugin

        if getattr(cls.pre_check_duplicate, "_ignore_trash", False):
            return

        def pre_check_duplicate(self) -> None:
            from django.conf import settings
            from django.db.models import Q

            from documents.consumer import (
                ConsumerStatusShortMessage,
                ConsumeFileDuplicateError,
            )
            from documents.consumer import ProgressStatusOptions

            try:
                sums = _candidate_checksums(self.input_doc.original_file)
            except Exception as exc:  # noqa: BLE001
                self.log.warning(
                    f"duplicate check: cannot hash {self.filename}: {exc}",
                )
                return

            match = Q()
            for value in sums:
                match |= Q(checksum=value) | Q(archive_checksum=value)

            existing = Document.global_objects.filter(match)
            if not existing.exists():
                return

            existing = existing.order_by("-created")
            # Only live documents count: a trashed one must not block a
            # re-upload of the same file.
            live = existing.filter(deleted_at__isnull=True)
            if not live.exists():
                self.log.warning(
                    f"Not treating {self.filename} as a duplicate: "
                    f"{existing.count()} matching document(s) are in the trash.",
                )
                return

            self.log.warning(
                f"Consuming duplicate {self.filename}: "
                f"{live.count()} existing document(s) share the same content.",
            )

            if not settings.CONSUMER_DELETE_DUPLICATES:
                return

            duplicate = live.first()
            label = (
                duplicate.title
                or duplicate.original_filename
                or (Path(duplicate.filename).name if duplicate.filename else None)
                or str(duplicate.pk)
            )
            Path(self.input_doc.original_file).unlink()
            failure_msg = (
                f"Not consuming {self.filename}: "
                f"It is a duplicate of {label} (#{duplicate.pk})"
            )
            self._send_progress(
                100,
                100,
                ProgressStatusOptions.FAILED,
                ConsumerStatusShortMessage.DOCUMENT_ALREADY_EXISTS,
            )
            self.log.error(failure_msg)
            raise ConsumeFileDuplicateError(
                f"{self.filename}: {failure_msg}",
                duplicate.pk,
                in_trash=False,
            )

        pre_check_duplicate._ignore_trash = True
        cls.pre_check_duplicate = pre_check_duplicate

        # The re-upload that arrives for an already-stored document carries the
        # stored document's own, already-repaired checksum. That case is caught
        # by the raw comparison, so no extra hook is needed here.
    except Exception as exc:
        # Import-time problems must not stop the process from starting — but they
        # must not be silent either: an upgrade that renames the consumer class
        # would otherwise disable trash-aware dedupe and checksum alignment with
        # no visible failure.
        log.warning(
            "sitecustomize: could not patch duplicate detection (paperless-ngx API changed?): %s",
            exc,
        )


if _ENABLED:
    import django

    _original_setup = django.setup

    def setup(*args, **kwargs):
        result = _original_setup(*args, **kwargs)
        _patch()
        return result

    django.setup = setup

    # If Django was set up before this module loaded, patch immediately.
    from django.apps import apps

    if apps.ready:
        _patch()
