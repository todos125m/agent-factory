"""Source quality for the deterministic FACT guard (app/manager.py::_apply_evidence_guard): the tier of a
cited URL comes from domain rules in `registry/source_tiers.yaml` — pure code, no model calls, no network.
Tier 1 = official/academic/statistics bodies, 2 = app stores, review platforms, company pages and
established publishers, 3 = blogs, forums, social and unknown sites (the lowest tier).
"""

import ipaddress
import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import yaml
from app.storable import clean
from pydantic import BaseModel, Field, PrivateAttr, field_validator, model_validator

SOURCE_TIERS_FILE = Path(__file__).resolve().parent.parent / "registry" / "source_tiers.yaml"
LOWEST_TIER = 3

# Stops at whitespace, quotes, brackets and list punctuation (incl. Persian "،" "؛") so a link written
# inside prose, a Markdown link or a comma-separated list yields its real host.
URL_RE = re.compile(r"https?://[^\s<>\"'()\[\]{},;،؛]+", re.IGNORECASE)
_TRAILING = ".:!?…»”’"
_DOMAIN_RE = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")


class SourceRules(BaseModel):
    default_tier: int = Field(ge=1, le=LOWEST_TIER)
    blog_labels: list[str]
    official_tlds: list[str]
    tiers: dict[int, list[str]]
    _domain_tier: dict[str, int] = PrivateAttr(default_factory=dict)

    @field_validator("blog_labels", "official_tlds")
    @classmethod
    def _lower(cls, labels: list[str]) -> list[str]:
        return [label.lower().strip(".") for label in labels]

    @field_validator("tiers")
    @classmethod
    def _valid_tiers(cls, tiers: dict[int, list[str]]) -> dict[int, list[str]]:
        seen: dict[str, int] = {}
        for tier, domains in tiers.items():
            if not 1 <= tier <= LOWEST_TIER:
                raise ValueError(f"tier {tier} must be between 1 and {LOWEST_TIER}")
            for domain in domains:
                if not _DOMAIN_RE.match(domain) or domain.startswith("www."):
                    raise ValueError(f"'{domain}' must be a bare lowercase domain (no scheme, path or www.)")
                if domain in seen:
                    raise ValueError(f"'{domain}' is listed in tiers {seen[domain]} and {tier}")
                seen[domain] = tier
        return tiers

    @model_validator(mode="after")
    def _index(self) -> "SourceRules":
        self._domain_tier = {d: tier for tier, domains in self.tiers.items() for d in domains}
        return self

    def tier_of(self, domain: str) -> int | None:
        return self._domain_tier.get(domain)


@lru_cache(maxsize=4)
def load_rules(path: Path = SOURCE_TIERS_FILE) -> SourceRules:
    return SourceRules.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def cited_urls(text: str) -> list[str]:
    return [m.rstrip(_TRAILING) for m in URL_RE.findall(text)]


def url_host(url: str) -> str | None:
    """Lowercased ASCII (punycode) host without a leading "www." or a trailing dot; None when there is none."""
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    host = (host or "").rstrip(".")
    try:
        host = host.encode("idna").decode("ascii")  # an internationalized domain matches its punycode entry
    except UnicodeError:
        pass  # not a valid IDN: kept as-is, so it matches no rule and gets the default tier
    host = host[4:] if host.startswith("www.") else host
    return host or None


def host_tier(host: str | None, rules: SourceRules | None = None) -> int:
    rules = rules or load_rules()
    if not host:
        return rules.default_tier
    try:
        ipaddress.ip_address(host)
        return rules.default_tier  # a bare IP is never an identifiable publisher
    except ValueError:
        pass
    if (exact := rules.tier_of(host)) is not None:
        return exact
    labels = host.split(".")
    if labels[0] in rules.blog_labels:
        return LOWEST_TIER
    for i in range(1, len(labels) - 1):  # longest listed parent domain first
        if (parent := rules.tier_of(".".join(labels[i:]))) is not None:
            return parent
    if len(labels) >= 2 and labels[-1] in rules.official_tlds:  # a bare "gov" host is not a publisher
        return 1
    return rules.default_tier


def public_url(raw: str) -> str | None:
    """Canonical public HTTP citation. Keep path, scheme, www and query distinct. Never fetch model URLs."""
    if not raw or len(raw) > 2048 or re.search(r"[\s\\\x00-\x1f\x7f]|%(?![\da-fA-F]{2})", raw):
        return None
    try:
        parts = urlsplit(raw)
        if parts.scheme not in ("https", "http") or not parts.hostname or parts.username is not None:
            return None
        if parts.port not in (None, 443 if parts.scheme == "https" else 80):
            return None
        host = parts.hostname.rstrip(".").encode("idna").decode("ascii").lower()
    except (UnicodeError, ValueError):
        return None
    suffix = host.split(".")[-1]
    if not _DOMAIN_RE.fullmatch(host) or not (suffix.isalpha() or suffix.startswith("xn--")):
        return None
    if host.endswith((".local", ".internal", ".localhost", ".lan")) or len(host) > 253:
        return None
    if any(label.startswith("-") or label.endswith("-") for label in host.split(".")):
        return None
    return urlunsplit((parts.scheme, host, parts.path or "/", parts.query, ""))


def _normalized(text: str) -> str:
    return " ".join(text.split()).rstrip(".۔。")


def provider_sources(results: list, blocks: list) -> list[dict[str, str]]:
    pages = {}
    for items in results:
        for item in items:
            url = public_url(getattr(item, "url", "") or "")
            if url:
                pages[url] = {"url": url, "title": clean(getattr(item, "title", "") or "")[:200]}
                if getattr(item, "page_age", None):
                    pages[url]["page_age"] = clean(str(item.page_age))[:60]
    quotes = []
    for block in blocks:
        for citation in getattr(block, "citations", None) or []:
            if getattr(citation, "type", "") != "web_search_result_location":
                continue
            url = public_url(getattr(citation, "url", "") or "")
            text = getattr(citation, "cited_text", None)
            if url and text:
                page = pages.get(url, {"url": url, "title": clean(getattr(citation, "title", "") or "")[:200]})
                entry = {**page, "excerpt": clean(text)[:149] + "…" if len(text) > 150 else clean(text)}
                if entry not in quotes:
                    quotes.append(entry)
    cited = {q["url"] for q in quotes}
    return (quotes + [v for k, v in pages.items() if k not in cited])[:40]


def review(claim: str, basis: str, observed: list[dict]) -> dict:
    """Support means an entire quoted sentence matches, never just a domain or an overlapping number."""
    raw = cited_urls(basis)
    urls = list(dict.fromkeys(u for value in raw if (u := public_url(value))))[:12]
    links = []
    status = "no_url" if not raw else "invalid_url"
    target = _normalized(claim)
    priority = ["invalid_url", "low_tier_sources", "not_observed", "no_excerpt", "mismatch", "supported", "conflict"]
    for url in urls:
        host = url_host(url)
        tier = host_tier(host)
        matches = [s for s in observed if public_url(s.get("url", "")) == url]
        link = {"url": url, "host": host, "tier": tier, "observed": bool(matches)}
        if matches:
            link.update({k: matches[0][k] for k in ("title", "page_age") if matches[0].get(k)})
        reason = "not_observed" if not matches else "no_excerpt"
        for item in matches:
            quote = item.get("excerpt", "")
            if not quote:
                continue
            link.setdefault("excerpt", quote)
            if reason == "no_excerpt":
                reason = "mismatch"
            for sentence in re.split(r"(?<=[.。۔])\s+", quote):
                candidate = _normalized(sentence)
                if target and candidate == target and not sentence.endswith(("...", "…")):
                    if reason != "conflict":
                        reason, link["excerpt"] = "supported", quote
                elif (re.search(r"\d", target) and re.sub(r"\d+", "#", candidate) == re.sub(r"\d+", "#", target)
                      and re.findall(r"\d+", target) != re.findall(r"\d+", candidate)):
                    reason, link["conflicting_excerpt"] = "conflict", quote
        if tier == LOWEST_TIER:
            reason = "low_tier_sources"
        link["status"] = reason
        links.append(link)
        if priority.index(reason) > priority.index(status):
            status = reason
    return {"status": status, "links": links}
