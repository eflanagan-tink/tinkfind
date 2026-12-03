"""Eval harness for AI Search (Phase 1): runs ``eval/queries.jsonl`` against a running core over
HTTP and reports the Phase 0 metrics (``eval/README.md``), with an optional gate on
``docs/targets.json``.

It lives in the service package so it shares the pinned virtualenv, ruff configuration and test
suite, but it is black-box: it imports nothing from the service and talks to a core only through
``/v1/search``, ``/v1/answer`` and ``/metrics``, so it can be pointed at any environment.
"""

HARNESS_VERSION = "1"
