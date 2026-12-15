"""Tests for the duplicate-check patch in sitecustomize.py.

Two regressions these guard against:

1. The wrapper passed a str to compute_checksum (which requires a Path), the
   rejection was swallowed by a bare `except`, and duplicate detection silently
   stopped working while every other test still passed.

2. The wrapper tried to repair the source file in place. The consume worker
   cannot write there (hence it must not try), so the check has to hash the
   repaired *result* from a scratch copy instead.
"""

import hashlib
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def load_sitecustomize(monkeypatch, enabled=True):
    monkeypatch.setenv(
        "PAPERLESS_DEDUPE_IGNORE_TRASH", "true" if enabled else "false"
    )
    sys.modules.pop("sitecustomize", None)
    import importlib

    return importlib.import_module("sitecustomize")


class FakeLog:
    def __init__(self):
        self.warnings = []
        self.errors = []

    def warning(self, msg):
        self.warnings.append(msg)

    def error(self, msg):
        self.errors.append(msg)


class FakeInputDoc:
    def __init__(self, path):
        self.original_file = path


class FakeQuerySet:
    def __init__(self, rows):
        self._rows = list(rows)

    def exists(self):
        return bool(self._rows)

    def filter(self, **kwargs):
        if "deleted_at__isnull" in kwargs:
            return FakeQuerySet([r for r in self._rows if r.deleted_at is None])
        return self

    def order_by(self, *args, **kwargs):
        return self

    def count(self):
        return len(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None


class FakeDoc:
    """Stands in for a Document row."""

    def __init__(self, checksum, deleted_at=None, title="Stored", pk=1):
        self.checksum = checksum
        self.archive_checksum = None
        self.deleted_at = deleted_at
        self.title = title
        self.original_filename = "a.jpg"
        self.filename = "a.jpg"
        self.pk = pk


class FakeDocument:
    rows = []

    class global_objects:
        @staticmethod
        def filter(*args, **kwargs):
            return FakeQuerySet(FakeDocument.rows)


class FakeConsumer:
    def __init__(self, path):
        self.input_doc = FakeInputDoc(path)
        self.filename = os.path.basename(str(path))
        self.log = FakeLog()
        self.progress = []

    def _send_progress(self, *args):
        self.progress.append(args)


@pytest.fixture()
def patched(monkeypatch, tmp_path):
    documents = types.ModuleType("documents")
    consumer_mod = types.ModuleType("documents.consumer")
    models_mod = types.ModuleType("documents.models")
    utils_mod = types.ModuleType("documents.utils")

    class Preflight:
        def pre_check_duplicate(self):
            self.called_upstream = True

    class Settings:
        CONSUMER_DELETE_DUPLICATES = True

    class ProgressStatusOptions:
        FAILED = "failed"

    class ConsumerStatusShortMessage:
        DOCUMENT_ALREADY_EXISTS = "already_exists"

    class ConsumeFileDuplicateError(Exception):
        def __init__(self, msg, pk, *, in_trash):
            super().__init__(msg)
            self.pk = pk
            self.in_trash = in_trash

    consumer_mod.ConsumerPreflightPlugin = Preflight
    consumer_mod.ProgressStatusOptions = ProgressStatusOptions
    consumer_mod.ConsumerStatusShortMessage = ConsumerStatusShortMessage
    consumer_mod.ConsumeFileDuplicateError = ConsumeFileDuplicateError
    models_mod.Document = FakeDocument
    utils_mod.compute_checksum = lambda path: hashlib.sha256(
        open(path, "rb").read()
    ).hexdigest()

    monkeypatch.setitem(sys.modules, "documents", documents)
    monkeypatch.setitem(sys.modules, "documents.consumer", consumer_mod)
    monkeypatch.setitem(sys.modules, "documents.models", models_mod)
    monkeypatch.setitem(sys.modules, "documents.utils", utils_mod)

    django_mod = types.ModuleType("django")
    django_mod.setup = lambda *a, **k: None
    django_conf = types.ModuleType("django.conf")
    django_conf.settings = Settings
    apps_mod = types.ModuleType("django.apps")
    apps_mod.apps = types.SimpleNamespace(ready=False)
    django_mod.apps = apps_mod
    django_mod.conf = django_conf
    db_mod = types.ModuleType("django.db")
    dbmodels_mod = types.ModuleType("django.db.models")

    class Q:
        def __init__(self, **kw):
            self.kw = kw
            self.parts = [kw]

        def __or__(self, other):
            new = Q(**self.kw)
            new.parts = self.parts + other.parts
            return new

    dbmodels_mod.Q = Q
    db_mod.models = dbmodels_mod
    django_mod.db = db_mod

    monkeypatch.setitem(sys.modules, "django", django_mod)
    monkeypatch.setitem(sys.modules, "django.conf", django_conf)
    monkeypatch.setitem(sys.modules, "django.apps", apps_mod)
    monkeypatch.setitem(sys.modules, "django.db", db_mod)
    monkeypatch.setitem(sys.modules, "django.db.models", dbmodels_mod)

    FakeDocument.rows = []
    mod = load_sitecustomize(monkeypatch, enabled=True)
    mod._patch()
    return Preflight, tmp_path, Settings


def make_photo(path, orientation=0):
    from PIL import Image

    im = Image.new("RGB", (40, 30), (10, 20, 30))
    exif = im.getexif()
    exif[274] = orientation
    im.save(path, "JPEG", quality=90, exif=exif.tobytes())
    return path


@pytest.fixture(autouse=True)
def no_real_tesseract(monkeypatch):
    """OSD must never shell out during these tests.

    Without a reading, an invalid tag still gets repaired (to tag 1), which is
    exactly the old behaviour, so the checksum tests stay meaningful.
    """
    import subprocess

    import orientation

    def fake_run(*args, **kwargs):
        raise FileNotFoundError("tesseract not available in tests")

    monkeypatch.setattr(orientation.subprocess, "run", fake_run)


def repaired_digest(path):
    """What paperless-ngx will store: the checksum of the repaired copy."""
    import shutil
    import tempfile

    from orientation import repair_in_place

    with tempfile.TemporaryDirectory() as tmp:
        scratch = os.path.join(tmp, "x.jpg")
        shutil.copyfile(path, scratch)
        repair_in_place(scratch)
        return hashlib.sha256(open(scratch, "rb").read()).hexdigest()


class TestPatchRuns:
    def test_wrapper_is_installed(self, patched):
        Preflight, _, _ = patched
        assert getattr(Preflight.pre_check_duplicate, "_ignore_trash", False) is True

    def test_source_file_is_never_modified(self, patched):
        """The consume worker must not rewrite the user's input file."""
        Preflight, tmp_path, _ = patched
        photo = make_photo(tmp_path / "a.jpg", orientation=0)
        before = hashlib.sha256(open(photo, "rb").read()).hexdigest()

        Preflight.pre_check_duplicate(FakeConsumer(photo))

        after = hashlib.sha256(open(photo, "rb").read()).hexdigest()
        assert before == after

    def test_matches_repaired_checksum(self, patched):
        """A re-upload is caught because the *reparied* hash is also checked."""
        Preflight, tmp_path, _ = patched
        photo = make_photo(tmp_path / "a.jpg", orientation=0)
        consumer = FakeConsumer(photo)

        FakeDocument.rows = [
            FakeDoc(repaired_digest(photo), deleted_at= None, pk=7)
        ]

        with pytest.raises(Exception) as exc:
            Preflight.pre_check_duplicate(consumer)
        assert "duplicate" in str(exc.value).lower()

    def test_matches_raw_checksum(self, patched):
        Preflight, tmp_path, _ = patched
        photo = make_photo(tmp_path / "a.jpg", orientation=1)
        consumer = FakeConsumer(photo)
        digest = hashlib.sha256(open(photo, "rb").read()).hexdigest()
        FakeDocument.rows = [
            FakeDoc(digest, deleted_at=None, pk=8)
        ]

        with pytest.raises(Exception):
            Preflight.pre_check_duplicate(consumer)

    def test_matches_repaired_hash_for_stale_valid_tag(self, patched, monkeypatch):
        """A valid-but-stale tag is also repaired, so dedupe must hash it too.

        Doc 50 arrived as Orientation = 1 (upright) with sideways pixels. The
        repair now rewrites that tag, so the stored checksum differs from the
        raw upload and the re-upload would slip through undetected.
        """
        import orientation

        monkeypatch.setattr(
            orientation, "probe_rotation", lambda path: (270, 17.07)
        )

        Preflight, tmp_path, _ = patched
        photo = make_photo(tmp_path / "marriage.jpg", orientation=1)
        consumer = FakeConsumer(photo)

        FakeDocument.rows = [FakeDoc(repaired_digest(photo), deleted_at=None, pk=50)]

        with pytest.raises(Exception) as exc:
            Preflight.pre_check_duplicate(consumer)
        assert "duplicate" in str(exc.value).lower()

    def test_valid_tag_osd_agrees_needs_no_second_hash(self, patched):
        """Nothing is rewritten, so the raw checksum is the whole story."""
        Preflight, tmp_path, _ = patched
        photo = make_photo(tmp_path / "a.jpg", orientation=1)
        digest = hashlib.sha256(open(photo, "rb").read()).hexdigest()
        FakeDocument.rows = [FakeDoc(digest, deleted_at=None, pk=4)]

        with pytest.raises(Exception):
            Preflight.pre_check_duplicate(FakeConsumer(photo))

    def test_trashed_only_match_is_allowed(self, patched):
        Preflight, tmp_path, _ = patched
        photo = make_photo(tmp_path / "a.jpg", orientation=0)
        consumer = FakeConsumer(photo)
        FakeDocument.rows = [
            FakeDoc(repaired_digest(photo), deleted_at= "2026-01-01", pk=9)
        ]

        Preflight.pre_check_duplicate(consumer)
        assert any("in the trash" in w for w in consumer.log.warnings)

    def test_no_match_is_allowed(self, patched):
        Preflight, tmp_path, _ = patched
        photo = make_photo(tmp_path / "a.jpg", orientation=1)
        consumer = FakeConsumer(photo)
        FakeDocument.rows = []

        Preflight.pre_check_duplicate(consumer)
        assert consumer.log.errors == []

    def test_delete_duplicates_disabled_allows_through(self, patched):
        Preflight, tmp_path, Settings = patched
        photo = make_photo(tmp_path / "a.jpg", orientation=1)
        consumer = FakeConsumer(photo)
        digest = hashlib.sha256(open(photo, "rb").read()).hexdigest()
        FakeDocument.rows = [
            FakeDoc(digest, deleted_at=None, pk=3)
        ]

        Settings.CONSUMER_DELETE_DUPLICATES = False
        try:
            Preflight.pre_check_duplicate(consumer)  # no raise
        finally:
            Settings.CONSUMER_DELETE_DUPLICATES = True

        assert any("Consuming duplicate" in w for w in consumer.log.warnings)

    def test_hash_failure_is_reported(self, patched):
        Preflight, _, _ = patched
        consumer = FakeConsumer("/nonexistent/file.jpg")
        Preflight.pre_check_duplicate(consumer)
        assert any("cannot hash" in w for w in consumer.log.warnings)


class TestDisabled:
    def test_nothing_is_patched_when_disabled(self, monkeypatch):
        mod = load_sitecustomize(monkeypatch, enabled=False)
        assert mod._ENABLED is False
