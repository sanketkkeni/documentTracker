#!/usr/bin/env python3
"""Repair invalid EXIF orientation before paperless-ngx converts an image to PDF.

Android cameras write Orientation = 0, which is outside the valid 1-8 range.
img2pdf refuses such files ("Invalid rotation (0)"), so paperless-ngx fails the
consume with a ParseError before OCR ever runs.

paperless-ngx calls this with DOCUMENT_WORKING_PATH pointing at the temp copy it
is about to parse. We repair that copy only; the original is never touched.

The tag written is chosen by Tesseract OSD rather than assumed, because an
invalid tag means the metadata is corrupt and cannot say which way up the page
is. Valid orientations are written through unchanged, so files that already work
take the fast path and are not re-encoded.

The repair logic lives in orientation.py because sitecustomize.py applies the
same repair before the duplicate check, and the two must stay identical.
"""

import os
import sys

from orientation import repair_in_place


def main() -> int:
    path = os.environ.get("DOCUMENT_WORKING_PATH")
    if not path or not os.path.isfile(path):
        return 0

    try:
        repaired = repair_in_place(path)
    except Exception as exc:  # noqa: BLE001 - never fail a consume over metadata
        print(f"fix-orientation: {os.path.basename(path)}: {exc}", file=sys.stderr)
        return 0

    if repaired is not None:
        previous, rotation = repaired
        detail = f", rotated {rotation}°" if rotation else ""
        print(
            f"fix-orientation: repaired {os.path.basename(path)} "
            f"(was {previous}{detail})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
