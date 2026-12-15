"""Makes orientation.py importable from tests/.

This directory also holds sitecustomize.py, which Python auto-imports when it
appears on sys.path. It is gated on PAPERLESS_DEDUPE_IGNORE_TRASH and wraps
everything in try/except, so importing it during tests is a no-op.
"""
