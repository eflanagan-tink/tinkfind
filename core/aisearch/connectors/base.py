"""What every source connector that is pushed to the core has in common: a report of its last
run, and the shape :mod:`aisearch.connectors.push` needs."""

from __future__ import annotations

from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from aisearch.models import Document, SiteRef


@dataclass(slots=True)
class RunReport:
    """What the last ``iter_documents`` run did. ``incomplete`` lists the reasons a full run's
    result must not be used to delete anything (a sitemap that could not be read, a page cap
    hit, pages that failed with a server or network error, a run restricted to some bundles)."""

    counts: Counter[str] = field(default_factory=Counter)
    incomplete: list[str] = field(default_factory=list)
    transient_failures: int = 0
    attempted: int = 0


class ReportingConnector(Protocol):
    """What a push needs of a source connector: its documents, and a report of the last run
    (the sitemap crawler and the Drupal database connector both have one)."""

    report: RunReport

    def iter_documents(
        self, site: SiteRef, *, since: datetime | None = None
    ) -> AsyncIterator[Document]: ...
