"""Parser for the model's output protocol, fed with text as it streams.

The model writes (see :mod:`aisearch.llm.prompt`)::

    @@groups
    1 | Change a booking | 3,1
    2 | Refunds | 2
    @@summary
    You can change a booking online [3] up to 24 hours before departure [1].

or the single line ``@@no_answer``. This maps one-to-one onto the SSE events, and each part can
be emitted as soon as it is complete:

* a group line becomes an ``AnswerGroupEvent`` when its line ends;
* summary text becomes ``AnswerSummaryDeltaEvent`` chunks, as it arrives;
* a ``[n]`` marker names a passage the model was shown. The parser validates ``n`` against the
  passages actually sent (an unknown one is dropped from the text, the model's output is
  untrusted), renumbers the markers 1, 2, 3 by first appearance, one per *document* (two passages
  of one page share a marker), and emits the matching ``AnswerCitationEvent`` right after the
  delta that introduced it.

A marker can arrive split across two chunks (``"[1"`` then ``"2]"``), so a trailing partial
marker is held back until it is complete. Nothing here does I/O.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence

from aisearch.interfaces import LLMOutputRejectedError
from aisearch.llm.prompt import GROUPS_MARKER, NO_ANSWER_MARKER, SUMMARY_MARKER
from aisearch.models import (
    AnswerCitationEvent,
    AnswerDeclinedEvent,
    AnswerEvent,
    AnswerGroupEvent,
    AnswerSummaryDeltaEvent,
    AnswerUsageEvent,
    Passage,
)

_MARKER = re.compile(r"( ?)\[(\d{1,3})\]")
_PARTIAL_MARKER = re.compile(r"( ?)\[\d{0,3}$")
MAX_GROUP_TITLE = 120


class AnswerStreamParser:
    """One instance per answer. ``feed`` text deltas, then call ``finish`` once."""

    def __init__(self, passages: Sequence[Passage]) -> None:
        self._passages = tuple(passages)  # passages[n - 1] is the passage shown as id n
        self._state = "preamble"  # preamble | groups | summary | declined
        self._line = ""
        self._held = ""  # a trailing "[" or "[1" that may become a marker
        self._trail = ""  # trailing whitespace, sent only if more text follows
        self._summary_started = False
        self._grouped: set[str] = set()
        self._groups = 0
        self._markers: dict[str, int] = {}  # document id -> marker number
        self.summary_chars = 0

    @property
    def citations(self) -> int:
        return len(self._markers)

    def feed(self, text: str) -> list[AnswerEvent]:
        events: list[AnswerEvent] = []
        if self._state == "declined":
            return events
        if self._state == "summary":
            self._summary(text, events)
            return events
        self._line += text
        while "\n" in self._line and self._state in ("preamble", "groups"):
            line, self._line = self._line.split("\n", 1)
            self._handle_line(line, events)
        if self._state == "summary" and self._line:
            rest, self._line = self._line, ""
            self._summary(rest, events)
        return events

    def finish(self) -> list[AnswerEvent]:
        """Flush what is held. Raises :class:`LLMOutputRejectedError` if the output never reached
        a summary or a decline: nothing usable came out."""
        events: list[AnswerEvent] = []
        if self._state in ("preamble", "groups") and self._line.strip():
            self._handle_line(self._line, events)
            self._line = ""
        if self._state == "summary" and self._held:
            held, self._held = self._held, ""
            self._emit(held, events)
        if self._state in ("preamble", "groups"):
            raise LLMOutputRejectedError("The model output has no summary section.")
        if self._state == "summary" and self.summary_chars == 0:
            raise LLMOutputRejectedError("The model output has an empty summary.")
        return events

    # --- lines before the summary ---------------------------------------------

    def _handle_line(self, raw: str, events: list[AnswerEvent]) -> None:
        line = raw.strip()
        if line == SUMMARY_MARKER:
            self._state = "summary"
        elif line == NO_ANSWER_MARKER:
            self._state = "declined"
            events.append(AnswerDeclinedEvent())
        elif line == GROUPS_MARKER:
            self._state = "groups"
        elif self._state == "groups":
            self._group_line(line, events)
        # Anything else before the first marker is chatter and is ignored.

    def _group_line(self, line: str, events: list[AnswerEvent]) -> None:
        parts = [part.strip() for part in line.split("|")]
        if len(parts) < 3:
            return
        title = " | ".join(parts[1:-1])[:MAX_GROUP_TITLE].strip()
        hit_ids: list[str] = []
        for token in re.findall(r"\d{1,3}", parts[-1]):
            index = int(token)
            if not 1 <= index <= len(self._passages):
                continue  # not a passage we sent
            document_id = self._passages[index - 1].document_id
            if document_id not in self._grouped:
                self._grouped.add(document_id)
                hit_ids.append(document_id)
        if title and hit_ids:
            self._groups += 1
            events.append(AnswerGroupEvent(position=self._groups, title=title, hit_ids=hit_ids))

    # --- the summary ----------------------------------------------------------

    def _summary(self, text: str, events: list[AnswerEvent]) -> None:
        text = self._held + text
        self._held = ""
        partial = _PARTIAL_MARKER.search(text)
        if partial:
            self._held = text[partial.start() :]
            text = text[: partial.start()]
        self._emit(text, events)

    def _emit(self, text: str, events: list[AnswerEvent]) -> None:
        if not self._summary_started:
            text = text.lstrip()
            if not text:
                return
            self._summary_started = True
        text, self._trail = self._trail + text, ""
        new_citations: list[AnswerCitationEvent] = []

        def replace(match: re.Match[str]) -> str:
            index = int(match.group(2))
            if not 1 <= index <= len(self._passages):
                return ""  # unknown id: dropped, with the space before it
            passage = self._passages[index - 1]
            marker = self._markers.get(passage.document_id)
            if marker is None:
                marker = self._markers[passage.document_id] = len(self._markers) + 1
                new_citations.append(
                    AnswerCitationEvent(
                        marker=marker, id=passage.document_id, url=passage.url, title=passage.title
                    )
                )
            return f"{match.group(1)}[{marker}]"

        text = _MARKER.sub(replace, text)
        body = text.rstrip()
        self._trail = text[len(body) :]
        if body:
            self.summary_chars += len(body)
            events.append(AnswerSummaryDeltaEvent(text=body))
        events.extend(new_citations)


def usage_event(*, fresh: int, cache_read: int, cache_write: int, output: int) -> AnswerUsageEvent:
    """The usage of one call: input tokens are the fresh ones plus both cache counts."""
    return AnswerUsageEvent(
        tokens_in=fresh + cache_read + cache_write,
        tokens_out=output,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
    )


def finish_stream(
    parser: AnswerStreamParser,
    usage: AnswerUsageEvent,
    stop_reason: str | None,
    *,
    fallback_text: str = "",
) -> Iterator[AnswerEvent]:
    """The end of an answer, shared by the providers: what is yielded after the last delta.

    A refusal or a cut-off is :class:`LLMOutputRejectedError`, and so is output outside the
    protocol; the usage is yielded before each raise so the call is still accounted for.
    ``fallback_text`` is the complete message of a call that did not stream; it is fed to the
    parser first.
    """
    if stop_reason == "refusal":
        yield usage
        raise LLMOutputRejectedError("The model declined the request.")
    if stop_reason == "max_tokens":
        yield usage
        raise LLMOutputRejectedError("The answer was cut off at the output cap.")
    if fallback_text:
        yield from parser.feed(fallback_text)
    try:
        tail = parser.finish()
    except LLMOutputRejectedError:
        yield usage
        raise
    yield from tail
    yield usage
