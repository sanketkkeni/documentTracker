"""Shared EXIF orientation repair.

Two distinct problems, and the difference between them matters:

1. **Invalid tag.** Android cameras write Orientation = 0, outside the valid 1-8
   range, and img2pdf rejects the file so the consume fails before OCR. A tag
   must be written whatever it says.

2. **Valid but stale tag.** The marriage certificate arrived with Orientation = 1
   ("already upright") while its pixels were a landscape photo needing a 270°
   rotation. Nothing in the metadata is broken, so trusting EXIF stores the page
   sideways — which is exactly what happened.

Pixels alone cannot answer either question, so Tesseract OSD is asked. It reads
the *raw* pixels (it does not honour EXIF) and reports the clockwise correction
that would make the text upright, which maps back to the EXIF tag performing it:

    OSD Rotate: 0    -> EXIF 1   (upright)
    OSD Rotate: 90   -> EXIF 6   (rotate 90 clockwise)
    OSD Rotate: 180  -> EXIF 3   (180)
    OSD Rotate: 270  -> EXIF 8   (rotate 270 clockwise, i.e. 90 anticlockwise)

The two cases use different confidence floors because the cost of being wrong
differs:

* Invalid tag: any confident-enough reading beats a value img2pdf refuses.
* Valid tag: EXIF usually wins, so OSD must *disagree* with it and do so
  strongly. A stale tag is the bug, but a noisy 180° guess on a handwritten
  slip must not silently rotate a correct page.

Only the tag changes; pixels are never re-encoded and no document content is
touched. img2pdf, the thumbnail renderer (`convert -auto-orient`) and viewers all
already honour it.

Both callers live here so the repair is byte-for-byte identical:

  * fix-orientation.py, the pre-consume script that runs before parsing.
  * sitecustomize.py, which runs it *before* the duplicate check so the
    checksum it hashes matches what ends up stored on the document.

That equality is why OSD has to be deterministic: the same input bytes must
produce the same tag every time, or the two hashes disagree and re-uploads are
accepted as new documents. Every detection failure therefore falls back to the
fixed value 1, which is what this code did before detection existed — a failure
can only be neutral, never worse.
"""

import os
import re
import subprocess
from pathlib import Path

from PIL import Image

ORIENTATION_TAG = 0x0112
VALID = range(1, 9)

# OSD "Rotate:" value -> the EXIF orientation tag that performs it.
ROTATE_TO_EXIF = {0: 1, 90: 6, 180: 3, 270: 8}
UPRIGHT = 1

# Tags that are pure rotations. 2/4/5/7 also mirror, which OSD cannot express,
# so they are never second-guessed.
PURE_ROTATIONS = {1: 0, 3: 180, 6: 90, 8: 270}

# Below this the OSD estimate is usually noise, so keep the page as it is.
DEFAULT_MIN_CONFIDENCE = 1.5
# A valid tag is only overridden by a much stronger reading: EXIF is normally
# right, and only a clearly sideways page justifies contradicting it.
DEFAULT_MIN_VALID_CONFIDENCE = 5.0
OSD_TIMEOUT = float(os.getenv("PAPERLESS_ORIENTATION_TIMEOUT", "120"))


def _env_float(name: str, default: float) -> float:
    """Read per call so the env var can be changed without a restart."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _min_confidence() -> float:
    return _env_float("PAPERLESS_ORIENTATION_MIN_CONFIDENCE", DEFAULT_MIN_CONFIDENCE)


def _min_valid_confidence() -> float:
    return _env_float(
        "PAPERLESS_ORIENTATION_MIN_VALID_CONFIDENCE", DEFAULT_MIN_VALID_CONFIDENCE
    )


def _osd_enabled() -> bool:
    raw = os.getenv("PAPERLESS_ORIENTATION_OSD", "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


def parse_osd(text: str) -> tuple[int | None, float]:
    """Pull the corrective rotation and confidence out of OSD output.

    Reads "Rotate:" — the clockwise correction to apply — not "Orientation in
    degrees", which is the direction the text currently runs. They are
    opposites, and using the wrong one would rotate every page the wrong way.
    """
    rotate = None
    confidence = 0.0

    match = re.search(r"^Rotate:\s*(\d+)\s*$", text, re.MULTILINE | re.IGNORECASE)
    if match:
        rotate = int(match.group(1)) % 360

    match = re.search(
        r"^Orientation confidence:\s*([\d.]+)\s*$", text, re.MULTILINE | re.IGNORECASE
    )
    if match:
        # The pattern only admits digits and dots. A stray dot ("1.2.3") would
        # still fail to parse, so guard the conversion.
        try:
            confidence = float(match.group(1))
        except ValueError:
            confidence = 0.0

    return rotate, confidence


def probe_rotation(path: str | Path) -> tuple[int | None, float]:
    """OSD's corrective rotation and its confidence, without any threshold.

    Returns (None, 0.0) whenever OSD cannot answer: disabled, tesseract missing,
    a timeout, a non-zero exit, or unreadable output.
    """
    if not _osd_enabled():
        return None, 0.0

    try:
        result = subprocess.run(
            ["tesseract", str(path), "-", "--psm", "0"],
            capture_output=True,
            text=True,
            timeout=OSD_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        # OSError covers FileNotFoundError when tesseract is not installed.
        return None, 0.0

    if result.returncode != 0:
        return None, 0.0

    return parse_osd(result.stdout or "")


def detect_rotation(path: str | Path) -> int:
    """Clockwise rotation (0/90/180/270) that makes this page upright.

    Returns 0 whenever the answer is uncertain: OSD disabled, tesseract
    missing, no OSD data, a timeout, unreadable output, or low confidence.
    Callers treat 0 as "leave the orientation alone".
    """
    rotate, confidence = probe_rotation(path)
    if rotate is None or rotate not in ROTATE_TO_EXIF:
        return 0
    if confidence < _min_confidence():
        return 0
    return rotate


def current_orientation(path: str | Path) -> int | None:
    """The file's raw EXIF orientation value, or None if it has none.

    None also covers anything that is not a readable JPEG, so callers can treat
    it as "nothing to do".
    """
    try:
        with Image.open(path) as im:
            if im.format != "JPEG":
                return None
            return im.getexif().get(ORIENTATION_TAG)
    except Exception:
        return None


def decide_repair(path: str | Path) -> tuple[int, int] | None:
    """The EXIF tag this file should carry, and the rotation it applies.

    Returns None when nothing should change.
    """
    current = current_orientation(path)
    if current is None:
        return None

    if current not in VALID:
        # Corrupt metadata: a tag must be written regardless, or img2pdf fails.
        rotation = detect_rotation(path)
        return ROTATE_TO_EXIF.get(rotation, UPRIGHT), rotation

    if current not in PURE_ROTATIONS:
        return None

    # Valid tag, so EXIF normally wins. Only a strong disagreement with what the
    # pixels actually look like overrides it: that is a stale tag.
    implied = PURE_ROTATIONS[current]
    rotation, confidence = probe_rotation(path)
    if rotation is None or rotation == implied:
        return None
    if rotation not in ROTATE_TO_EXIF:
        return None
    if confidence < _min_valid_confidence():
        return None
    return ROTATE_TO_EXIF[rotation], rotation


def repair_in_place(path: str | Path) -> tuple[int | None, int] | None:
    """Fix the orientation tag. Returns (old value, rotation) or None.

    The rotation reported is the clockwise correction applied (0 when the page
    was already upright or detection was unavailable). Lossless: `quality="keep"`
    reuses the original JPEG data, so pixels are untouched and only the
    metadata changes.
    """
    decision = decide_repair(path)
    if decision is None:
        return None

    tag, rotation = decision
    previous = current_orientation(path)

    with Image.open(path) as im:
        exif = im.getexif()
        exif[ORIENTATION_TAG] = tag
        im.save(
            path,
            "JPEG",
            quality="keep",
            subsampling="keep",
            exif=exif.tobytes(),
        )
    return previous, rotation
