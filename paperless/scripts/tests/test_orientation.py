"""Tests for the EXIF orientation repair.

Two properties matter beyond "it works":

* The tag written must reflect the page's real orientation. An invalid tag means
  the metadata is corrupt, so assuming "upright" stores sideways scans sideways
  (the marriage certificate was stored landscape needing 270°).
* The result must be deterministic for identical input, because duplicate
  detection compares the repaired bytes against a re-upload.
"""

import hashlib
import os
import subprocess
import sys

import pytest
from PIL import Image

import orientation


def make_jpeg(path, orientation_value=0, size=(40, 30), color=(200, 100, 50)):
    """A JPEG carrying a specific Orientation tag."""
    im = Image.new("RGB", size, color)
    exif = im.getexif()
    if orientation_value is not None:
        exif[orientation.ORIENTATION_TAG] = orientation_value
    im.save(path, "JPEG", quality=90, exif=exif.tobytes())
    return path


def read_orientation(path):
    with Image.open(path) as im:
        return im.getexif().get(orientation.ORIENTATION_TAG)


def sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def osd_output(rotate=None, confidence=10.0, orientation_degrees=None):
    """Realistic `tesseract --psm 0` output."""
    lines = ["Page number: 0"]
    if orientation_degrees is not None:
        lines.append(f"Orientation in degrees: {orientation_degrees}")
    if rotate is not None:
        lines.append(f"Rotate: {rotate}")
    lines.append(f"Orientation confidence: {confidence}")
    lines.append("Script: Latin")
    return "\n".join(lines) + "\n"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv("PAPERLESS_ORIENTATION_OSD", raising=False)
    monkeypatch.delenv("PAPERLESS_ORIENTATION_MIN_CONFIDENCE", raising=False)
    monkeypatch.delenv("PAPERLESS_ORIENTATION_MIN_VALID_CONFIDENCE", raising=False)
    yield


class FakeCompleted:
    def __init__(self, stdout="", returncode=0):
        self.stdout = stdout
        self.stderr = ""
        self.returncode = returncode


@pytest.fixture()
def fake_osd(monkeypatch):
    """Replace the tesseract call; records invocations."""

    def install(stdout="", returncode=0, raises=None):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if raises is not None:
                raise raises
            return FakeCompleted(stdout=stdout, returncode=returncode)

        monkeypatch.setattr(orientation.subprocess, "run", fake_run)
        return calls

    return install


class TestParseOsd:
    @pytest.mark.parametrize(
        ("rotate", "expected"),
        [(0, 0), (90, 90), (180, 180), (270, 270), (360, 0)],
    )
    def test_parses_rotate(self, rotate, expected):
        got, _ = orientation.parse_osd(osd_output(rotate=rotate))
        assert got == expected

    def test_reads_rotate_not_orientation_degrees(self):
        """The two are opposites; using the wrong one rotates every page backwards."""
        text = "Orientation in degrees: 90\nRotate: 270\nOrientation confidence: 13.5\n"
        rotate, confidence = orientation.parse_osd(text)
        assert rotate == 270
        assert confidence == pytest.approx(13.5)

    def test_parses_confidence(self):
        _, confidence = orientation.parse_osd(osd_output(rotate=90, confidence=4.25))
        assert confidence == pytest.approx(4.25)

    def test_missing_rotate_is_none(self):
        rotate, _ = orientation.parse_osd("Orientation confidence: 5.0\n")
        assert rotate is None

    def test_garbage_is_none(self):
        assert orientation.parse_osd("not osd output")[0] is None

    def test_empty_is_none(self):
        assert orientation.parse_osd("")[0] is None

    def test_bad_confidence_defaults_to_zero(self):
        _, confidence = orientation.parse_osd(
            "Rotate: 90\nOrientation confidence: abc\n"
        )
        assert confidence == 0.0

    def test_malformed_confidence_number_defaults_to_zero(self):
        # Digits and dots only, so float() is reached and fails.
        _, confidence = orientation.parse_osd("Rotate: 90\nOrientation confidence: 1.2.3\n")
        assert confidence == 0.0


class TestDetectRotation:
    @pytest.mark.parametrize(("rotate", "tag"), [(0, 1), (90, 6), (180, 3), (270, 8)])
    def test_detects_each_angle(self, fake_osd, tmp_path, rotate, tag):
        install = fake_osd
        install(stdout=osd_output(rotate=rotate, confidence=10.0))
        photo = make_jpeg(tmp_path / "a.jpg", 0)

        assert orientation.detect_rotation(photo) == rotate
        assert orientation.ROTATE_TO_EXIF[rotate] == tag

    def test_low_confidence_is_ignored(self, fake_osd, tmp_path):
        fake_osd(stdout=osd_output(rotate=90, confidence=1.0))
        photo = make_jpeg(tmp_path / "a.jpg", 0)
        assert orientation.detect_rotation(photo) == 0

    def test_non_zero_exit_is_ignored(self, fake_osd, tmp_path):
        fake_osd(stdout=osd_output(rotate=270), returncode=1)
        photo = make_jpeg(tmp_path / "a.jpg", 0)
        assert orientation.detect_rotation(photo) == 0

    def test_tesseract_missing_is_ignored(self, fake_osd, tmp_path):
        fake_osd(raises=FileNotFoundError("tesseract"))
        photo = make_jpeg(tmp_path / "a.jpg", 0)
        assert orientation.detect_rotation(photo) == 0

    def test_timeout_is_ignored(self, fake_osd, tmp_path):
        fake_osd(raises=subprocess.TimeoutExpired("tesseract", 1))
        photo = make_jpeg(tmp_path / "a.jpg", 0)
        assert orientation.detect_rotation(photo) == 0

    def test_missing_osd_data_is_ignored(self, fake_osd, tmp_path):
        # What tesseract prints when osd.traineddata is unavailable.
        fake_osd(stdout="", returncode=0)
        photo = make_jpeg(tmp_path / "a.jpg", 0)
        assert orientation.detect_rotation(photo) == 0

    def test_unknown_angle_is_ignored(self, fake_osd, tmp_path):
        fake_osd(stdout=osd_output(rotate=45, confidence=10.0))
        photo = make_jpeg(tmp_path / "a.jpg", 0)
        assert orientation.detect_rotation(photo) == 0

    def test_can_be_disabled(self, fake_osd, tmp_path, monkeypatch):
        calls = fake_osd(stdout=osd_output(rotate=270, confidence=10.0))
        monkeypatch.setenv("PAPERLESS_ORIENTATION_OSD", "false")
        photo = make_jpeg(tmp_path / "a.jpg", 0)

        assert orientation.detect_rotation(photo) == 0
        assert calls == []

    def test_confidence_threshold_is_configurable(self, fake_osd, tmp_path, monkeypatch):
        fake_osd(stdout=osd_output(rotate=90, confidence=3.0))
        photo = make_jpeg(tmp_path / "a.jpg", 0)

        monkeypatch.setenv("PAPERLESS_ORIENTATION_MIN_CONFIDENCE", "5.0")
        assert orientation.detect_rotation(photo) == 0

        monkeypatch.setenv("PAPERLESS_ORIENTATION_MIN_CONFIDENCE", "1.0")
        assert orientation.detect_rotation(photo) == 90

    def test_invalid_confidence_value_falls_back_to_default(
        self, fake_osd, tmp_path, monkeypatch
    ):
        fake_osd(stdout=osd_output(rotate=90, confidence=3.0))
        photo = make_jpeg(tmp_path / "a.jpg", 0)
        monkeypatch.setenv("PAPERLESS_ORIENTATION_MIN_CONFIDENCE", "not-a-number")
        # Default 1.5 is below 3.0, so the rotation is trusted.
        assert orientation.detect_rotation(photo) == 90


class TestCurrentOrientation:
    def test_reads_the_tag(self, tmp_path):
        p = make_jpeg(tmp_path / "a.jpg", 6)
        assert orientation.current_orientation(p) == 6

    def test_missing_tag_is_none(self, tmp_path):
        p = make_jpeg(tmp_path / "a.jpg", None)
        assert orientation.current_orientation(p) is None

    def test_png_is_none(self, tmp_path):
        p = tmp_path / "a.png"
        Image.new("RGB", (10, 10)).save(p)
        assert orientation.current_orientation(p) is None

    def test_missing_file_does_not_raise(self, tmp_path):
        assert orientation.current_orientation(tmp_path / "nope.jpg") is None

    def test_corrupt_file_does_not_raise(self, tmp_path):
        p = tmp_path / "bad.jpg"
        p.write_bytes(b"not an image at all")
        assert orientation.current_orientation(p) is None


class TestRepairInPlace:
    @pytest.mark.parametrize(("rotate", "tag"), [(0, 1), (90, 6), (180, 3), (270, 8)])
    def test_writes_detected_tag(self, fake_osd, tmp_path, rotate, tag):
        fake_osd(stdout=osd_output(rotate=rotate, confidence=10.0))
        p = make_jpeg(tmp_path / "a.jpg", 0)

        assert orientation.repair_in_place(p) == (0, rotate)
        assert read_orientation(p) == tag

    def test_sideways_page_is_not_claimed_upright(self, fake_osd, tmp_path):
        """The regression: 270 was stored as 1 (upright) and stayed sideways."""
        fake_osd(stdout=osd_output(rotate=270, confidence=13.5))
        p = make_jpeg(tmp_path / "a.jpg", 0, size=(400, 300))

        orientation.repair_in_place(p)
        assert read_orientation(p) == 8  # rotate 270 clockwise
        assert read_orientation(p) != 1

    def test_falls_back_to_upright_without_osd(self, fake_osd, tmp_path):
        fake_osd(stdout="", returncode=1)
        p = make_jpeg(tmp_path / "a.jpg", 0)
        assert orientation.repair_in_place(p) == (0, 0)
        assert read_orientation(p) == 1

    def test_valid_tag_that_osd_agrees_with_is_left_alone(self, fake_osd, tmp_path):
        fake_osd(stdout=osd_output(rotate=90, confidence=20.0))
        p = make_jpeg(tmp_path / "a.jpg", 6)  # 6 == rotate 90
        before = sha(p)
        assert orientation.repair_in_place(p) is None
        assert sha(p) == before

    def test_valid_file_is_not_rewritten(self, fake_osd, tmp_path):
        fake_osd(stdout=osd_output(rotate=270, confidence=20.0))
        p = make_jpeg(tmp_path / "a.jpg", 8)  # 8 == rotate 270
        before = sha(p)
        orientation.repair_in_place(p)
        assert sha(p) == before

    def test_dimensions_preserved(self, fake_osd, tmp_path):
        """Only the tag changes; pixels are never re-encoded."""
        fake_osd(stdout=osd_output(rotate=90, confidence=10.0))
        p = make_jpeg(tmp_path / "a.jpg", 0, size=(37, 21))
        orientation.repair_in_place(p)
        with Image.open(p) as im:
            assert im.size == (37, 21)

    def test_is_idempotent(self, fake_osd, tmp_path):
        fake_osd(stdout=osd_output(rotate=270, confidence=10.0))
        p = make_jpeg(tmp_path / "a.jpg", 0)
        orientation.repair_in_place(p)
        first = sha(p)
        assert orientation.repair_in_place(p) is None
        assert sha(p) == first

    def test_repair_is_deterministic_across_copies(self, fake_osd, tmp_path):
        """Dedupe depends on this: same upload must always repair identically."""
        fake_osd(stdout=osd_output(rotate=270, confidence=10.0))
        a = make_jpeg(tmp_path / "a.jpg", 0)
        b = tmp_path / "b.jpg"
        b.write_bytes(a.read_bytes())

        orientation.repair_in_place(a)
        orientation.repair_in_place(b)
        assert sha(a) == sha(b)

    def test_changes_checksum_so_repair_must_precede_hashing(self, fake_osd, tmp_path):
        fake_osd(stdout=osd_output(rotate=90, confidence=10.0))
        p = make_jpeg(tmp_path / "a.jpg", 0)
        before = sha(p)
        orientation.repair_in_place(p)
        assert sha(p) != before

    def test_png_is_left_alone(self, fake_osd, tmp_path):
        fake_osd(stdout=osd_output(rotate=90))
        p = tmp_path / "a.png"
        Image.new("RGB", (10, 10)).save(p)
        before = sha(p)
        assert orientation.repair_in_place(p) is None
        assert sha(p) == before

    def test_missing_file_does_not_raise(self, fake_osd, tmp_path):
        fake_osd(stdout=osd_output(rotate=90))
        assert orientation.repair_in_place(tmp_path / "nope.jpg") is None


class TestStaleValidTag:
    """A valid tag can still be wrong; the marriage certificate proved it.

    Orientation = 1 claimed upright while the pixels were landscape needing 270
    degrees. Detection had to learn to disagree with EXIF.
    """

    def test_sideways_page_with_upright_tag_is_fixed(self, fake_osd, tmp_path):
        fake_osd(stdout=osd_output(rotate=270, confidence=17.07))
        p = make_jpeg(tmp_path / "marriage.jpg", 1, size=(4096, 3072))

        assert orientation.repair_in_place(p) == (1, 270)
        assert read_orientation(p) == 8

    def test_weak_disagreement_does_not_override_exif(self, fake_osd, tmp_path):
        """Handwritten slips give noisy OSD; do not rotate a correct page."""
        fake_osd(stdout=osd_output(rotate=180, confidence=1.65))
        p = make_jpeg(tmp_path / "slip.jpg", 1)
        before = sha(p)

        assert orientation.repair_in_place(p) is None
        assert sha(p) == before

    def test_agreement_leaves_file_untouched(self, fake_osd, tmp_path):
        fake_osd(stdout=osd_output(rotate=180, confidence=30.0))
        p = make_jpeg(tmp_path / "a.jpg", 3)  # 3 == rotate 180
        before = sha(p)
        assert orientation.repair_in_place(p) is None
        assert sha(p) == before

    def test_mirrored_tags_are_never_second_guessed(self, fake_osd, tmp_path):
        """OSD reports rotation only, so it cannot express a mirror."""
        calls = fake_osd(stdout=osd_output(rotate=270, confidence=30.0))
        p = make_jpeg(tmp_path / "a.jpg", 5)  # transpose + mirror

        assert orientation.repair_in_place(p) is None
        assert calls == []

    def test_threshold_is_configurable(self, fake_osd, tmp_path, monkeypatch):
        fake_osd(stdout=osd_output(rotate=270, confidence=6.0))
        p = make_jpeg(tmp_path / "a.jpg", 1)

        monkeypatch.setenv("PAPERLESS_ORIENTATION_MIN_VALID_CONFIDENCE", "10.0")
        assert orientation.repair_in_place(p) is None

        monkeypatch.setenv("PAPERLESS_ORIENTATION_MIN_VALID_CONFIDENCE", "5.0")
        assert orientation.repair_in_place(p) == (1, 270)

    def test_invalid_threshold_value_falls_back(self, fake_osd, tmp_path, monkeypatch):
        fake_osd(stdout=osd_output(rotate=270, confidence=6.0))
        p = make_jpeg(tmp_path / "a.jpg", 1)
        monkeypatch.setenv("PAPERLESS_ORIENTATION_MIN_VALID_CONFIDENCE", "abc")
        assert orientation.repair_in_place(p) == (1, 270)

    def test_osd_unavailable_keeps_exif(self, fake_osd, tmp_path):
        fake_osd(raises=FileNotFoundError("tesseract"))
        p = make_jpeg(tmp_path / "a.jpg", 1)
        before = sha(p)
        assert orientation.repair_in_place(p) is None
        assert sha(p) == before

    def test_unknown_osd_angle_keeps_exif(self, fake_osd, tmp_path):
        fake_osd(stdout=osd_output(rotate=45, confidence=30.0))
        p = make_jpeg(tmp_path / "a.jpg", 1)
        assert orientation.repair_in_place(p) is None

    def test_disabled_osd_keeps_exif(self, fake_osd, tmp_path, monkeypatch):
        calls = fake_osd(stdout=osd_output(rotate=270, confidence=30.0))
        monkeypatch.setenv("PAPERLESS_ORIENTATION_OSD", "false")
        p = make_jpeg(tmp_path / "a.jpg", 1)

        assert orientation.repair_in_place(p) is None
        assert calls == []

    def test_no_tag_at_all_is_left_alone(self, fake_osd, tmp_path):
        calls = fake_osd(stdout=osd_output(rotate=270, confidence=30.0))
        p = make_jpeg(tmp_path / "a.jpg", None)
        assert orientation.repair_in_place(p) is None
        assert calls == []

    def test_decide_repair_reports_the_decision(self, fake_osd, tmp_path):
        fake_osd(stdout=osd_output(rotate=270, confidence=17.07))
        p = make_jpeg(tmp_path / "a.jpg", 1)
        assert orientation.decide_repair(p) == (8, 270)

    def test_decide_repair_on_missing_file(self, tmp_path):
        assert orientation.decide_repair(tmp_path / "nope.jpg") is None


class TestProbeRotation:
    def test_returns_raw_reading_without_threshold(self, fake_osd, tmp_path):
        """probe_rotation exposes the number so callers can apply their own bar."""
        fake_osd(stdout=osd_output(rotate=270, confidence=0.5))
        p = make_jpeg(tmp_path / "a.jpg", 0)
        assert orientation.probe_rotation(p) == (270, 0.5)

    def test_disabled_returns_none(self, fake_osd, tmp_path, monkeypatch):
        calls = fake_osd(stdout=osd_output(rotate=270, confidence=10.0))
        monkeypatch.setenv("PAPERLESS_ORIENTATION_OSD", "off")
        p = make_jpeg(tmp_path / "a.jpg", 0)
        assert orientation.probe_rotation(p) == (None, 0.0)
        assert calls == []


class TestPreConsumeScript:
    def _load(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "fix_orientation_under_test",
            os.path.join(os.path.dirname(orientation.__file__), "fix-orientation.py"),
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_repairs_and_reports_rotation(
        self, fake_osd, tmp_path, monkeypatch, capsys
    ):
        fake_osd(stdout=osd_output(rotate=270, confidence=13.5))
        p = make_jpeg(tmp_path / "a.jpg", 0)
        monkeypatch.setenv("DOCUMENT_WORKING_PATH", str(p))

        assert self._load().main() == 0
        assert read_orientation(p) == 8
        out = capsys.readouterr().out
        assert "repaired" in out
        assert "rotated 270" in out

    def test_upright_page_omits_rotation_text(
        self, fake_osd, tmp_path, monkeypatch, capsys
    ):
        fake_osd(stdout=osd_output(rotate=0, confidence=10.0))
        p = make_jpeg(tmp_path / "a.jpg", 0)
        monkeypatch.setenv("DOCUMENT_WORKING_PATH", str(p))

        assert self._load().main() == 0
        out = capsys.readouterr().out
        assert "repaired" in out
        assert "rotated" not in out

    def test_no_env_var_is_a_noop(self, monkeypatch, capsys):
        monkeypatch.delenv("DOCUMENT_WORKING_PATH", raising=False)
        assert self._load().main() == 0
        assert capsys.readouterr().out == ""

    def test_missing_file_is_a_noop(self, monkeypatch, tmp_path, capsys):
        monkeypatch.setenv("DOCUMENT_WORKING_PATH", str(tmp_path / "nope.jpg"))
        assert self._load().main() == 0
        assert capsys.readouterr().out == ""

    def test_already_valid_file_prints_nothing(self, fake_osd, monkeypatch, tmp_path, capsys):
        fake_osd(stdout=osd_output(rotate=0))
        p = make_jpeg(tmp_path / "ok.jpg", 1)
        monkeypatch.setenv("DOCUMENT_WORKING_PATH", str(p))
        assert self._load().main() == 0
        assert capsys.readouterr().out == ""

    def test_repair_error_is_reported_not_raised(
        self, fake_osd, monkeypatch, tmp_path, capsys
    ):
        """A failure here must never fail the consume."""
        fake_osd(stdout=osd_output(rotate=270, confidence=10.0))
        p = make_jpeg(tmp_path / "a.jpg", 0)
        monkeypatch.setenv("DOCUMENT_WORKING_PATH", str(p))

        def boom(path):
            raise OSError("disk full")

        mod = self._load()
        monkeypatch.setattr(mod, "repair_in_place", boom)

        assert mod.main() == 0
        captured = capsys.readouterr()
        assert "disk full" in captured.err
