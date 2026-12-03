"""robots.txt and ``X-Robots-Tag``, as the crawler honours them (RFC 9309).

Python's ``urllib.robotparser`` ignores the ``*`` and ``$`` wildcards and the longest-match rule
that real sites rely on, so this is a small parser of its own.

Group choice: the groups naming this crawler (its product token, case-insensitive) apply, and
``User-agent: *`` only when no group names it. Inside the applying groups the rule with the
longest matching path wins and ``Allow`` wins a tie.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

AGENT_NAME = "tinkaisearchcrawler"

_KNOWN_DIRECTIVES = frozenset(
    {
        "all",
        "noindex",
        "nofollow",
        "none",
        "noarchive",
        "nosnippet",
        "notranslate",
        "noimageindex",
        "unavailable_after",
        "max-snippet",
        "max-image-preview",
        "max-video-preview",
        "indexifembedded",
        "nocache",
    }
)


@dataclass(frozen=True, slots=True)
class _Rule:
    allow: bool
    pattern: re.Pattern[str]
    length: int


@dataclass(slots=True)
class RobotsRules:
    rules: list[_Rule] = field(default_factory=list)
    sitemaps: list[str] = field(default_factory=list)
    crawl_delay: float | None = None

    @classmethod
    def allow_all(cls) -> RobotsRules:
        return cls()

    @classmethod
    def disallow_all(cls) -> RobotsRules:
        return cls(rules=[_Rule(False, re.compile(r"/"), 1)])

    @classmethod
    def parse(cls, text: str, agent_name: str = AGENT_NAME) -> RobotsRules:
        token = agent_name.lower()
        groups: list[tuple[list[str], list[tuple[str, str]], float | None]] = []
        agents: list[str] = []
        rules: list[tuple[str, str]] = []
        delay: float | None = None
        in_rules = False
        sitemaps: list[str] = []
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            name, sep, value = line.partition(":")
            if not sep:
                continue
            name, value = name.strip().lower(), value.strip()
            if name == "user-agent":
                if in_rules:  # a new group starts after the previous one's rules
                    groups.append((agents, rules, delay))
                    agents, rules, delay, in_rules = [], [], None, False
                agents.append(value.lower())
            elif name in ("allow", "disallow"):
                in_rules = True
                if agents:
                    rules.append((name, value))
            elif name == "crawl-delay":
                in_rules = True
                try:
                    delay = max(0.0, float(value))
                except ValueError:
                    delay = None
            elif name == "sitemap" and value:
                sitemaps.append(value)  # not tied to any group
        if agents:
            groups.append((agents, rules, delay))

        # RFC 9309: the group's product token equals ours (case-insensitive), not a substring of
        # it ("ai" or "crawler" must not pick a group); a "/version" suffix is tolerated.
        named = [g for g in groups if any(_product_token(a) == token for a in g[0])]
        chosen = named or [g for g in groups if "*" in g[0]]
        parsed = cls(sitemaps=sitemaps)
        for _, group_rules, group_delay in chosen:
            for kind, path in group_rules:
                if path:  # an empty Disallow allows everything: no rule
                    parsed.rules.append(_Rule(kind == "allow", _compile(path), len(path)))
            if group_delay is not None:
                parsed.crawl_delay = max(parsed.crawl_delay or 0.0, group_delay)
        return parsed

    def allowed(self, path_and_query: str) -> bool:
        best: _Rule | None = None
        for rule in self.rules:
            if rule.pattern.match(path_and_query) and (
                best is None
                or rule.length > best.length
                or (rule.length == best.length and rule.allow and not best.allow)
            ):
                best = rule
        return best is None or best.allow


def _product_token(agent: str) -> str:
    return agent.split("/", 1)[0].strip().lower()


def _compile(path: str) -> re.Pattern[str]:
    anchored = path.endswith("$")
    body = path[:-1] if anchored else path
    pattern = ".*".join(re.escape(part) for part in body.split("*"))
    return re.compile(pattern + ("$" if anchored else ""))


def x_robots_blocks(values: list[str], agent_name: str = AGENT_NAME) -> bool:
    """True if ``X-Robots-Tag`` header values forbid indexing for this crawler.

    A value is ``noindex, nofollow`` (everybody) or ``<agent>: noindex`` (that agent only);
    other agents' values are ignored. ``none`` means ``noindex, nofollow``.
    """
    for value in values:
        scope, sep, rest = value.partition(":")
        scope = scope.strip().lower()
        if sep and scope not in _KNOWN_DIRECTIVES:
            if not scope or (scope != "*" and _product_token(scope) != agent_name.lower()):
                continue
            directives = rest
        else:
            directives = value
        if {d.strip().lower() for d in directives.split(",")} & {"noindex", "none"}:
            return True
    return False
