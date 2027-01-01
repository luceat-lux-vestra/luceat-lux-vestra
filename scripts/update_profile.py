#!/usr/bin/env python3
"""Refresh public profile sections and locally rendered GitHub metrics; retain the last verified snapshot on failure."""
from __future__ import annotations

import base64
import dataclasses
import email.utils
import html
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NoReturn
from xml.parsers import expat

if __package__:
    from .github_metrics_snapshot import MetricsSnapshot
    from .github_metrics_snapshot import count as metric_count
else:
    from github_metrics_snapshot import MetricsSnapshot
    from github_metrics_snapshot import count as metric_count

USER = os.environ.get("GITHUB_USER", "luceat-lux-vestra")
TOKEN = os.environ.get("GITHUB_TOKEN", "")
README_PATH = Path(os.environ.get("README_PATH", "README.md"))
ASSETS_DIR = Path(os.environ.get("ASSETS_DIR", "assets"))
BLOG_FEED = os.environ.get("BLOG_FEED", "https://blog.ox0.uk/rss/")
BLOG_SOURCE_REPO = os.environ.get("BLOG_SOURCE_REPO", "luceat-lux-vestra/ox0-blog")
BLOG_SOURCE_REF = os.environ.get("BLOG_SOURCE_REF", "main")
GITHUB_API = "https://api.github.com"
GITHUB_GRAPHQL = "https://api.github.com/graphql"
YOUTRACK_REPORTER = os.environ.get("YOUTRACK_REPORTER", "")
YOUTRACK_ORIGIN = "https://youtrack.jetbrains.com"
YOUTRACK_PAGE_SIZE = 42
YOUTRACK_PAGE_LIMIT = 10
YOUTRACK_TYPE_FIELD = "$type"
YOUTRACK_PUBLIC_VISIBILITY = "UnlimitedVisibility"
USER_AGENT = "luceat-lux-vestra-profile-updater/2.0"
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_RSS_BYTES = 8 * 1024 * 1024
LATEST_WRITING_LIMIT = 5
NOTABLE_UPSTREAM_LIMIT = 3
NOTABLE_EVIDENCE_THRESHOLD = 7
NOTABLE_OUTCOME_LIMIT = 1
NOTABLE_TIMELINE_PAGE_LIMIT = 10
RECENT_CONTRIBUTION_DAYS = 365
EMPTY_NOTABLE = "_No evidence-rich external contributions identified yet._"
EMPTY_RECENT = "_No recent public contributions to external repositories found._"

SECTIONS = {
    "writing": ("<!-- LATEST-WRITING:START -->", "<!-- LATEST-WRITING:END -->"),
    "notable": ("<!-- OSS-NOTABLE:START -->", "<!-- OSS-NOTABLE:END -->"),
    "contrib": ("<!-- OSS-CONTRIBUTIONS:START -->", "<!-- OSS-CONTRIBUTIONS:END -->"),
}


def _https_origin(url: str) -> tuple[str, str, int]:
    """Validate a transport URL and return its normalized HTTPS origin."""
    if any(ord(char) < 33 or ord(char) == 127 for char in url):
        raise ValueError("HTTPS URL contains a control character or space")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("Only absolute HTTPS URLs are permitted")
    if parsed.username is not None or parsed.password is not None or parsed.fragment:
        raise ValueError("HTTPS URL contains credentials or a fragment")
    if parsed.port not in (None, 443):
        raise ValueError("Only the default HTTPS port is permitted")
    return parsed.scheme, parsed.hostname, 443


class _SameOriginHTTPSRedirect(urllib.request.HTTPRedirectHandler):
    """Allow only HTTPS redirects within the original validated origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """Preserve the standard redirect method handling only on the same origin."""
        if _https_origin(req.full_url) != _https_origin(newurl):
            raise ValueError("Cross-origin HTTPS redirect is not permitted")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@dataclasses.dataclass(frozen=True)
class RequestHeaders:
    """Public content-negotiation headers shared by GET and POST requests."""

    accept: str = "application/vnd.github+json"
    user_agent: str = USER_AGENT


DEFAULT_REQUEST_HEADERS = RequestHeaders()


def request_bytes(
    url: str,
    *,
    negotiation: RequestHeaders = DEFAULT_REQUEST_HEADERS,
    data: bytes | None = None,
    authenticated: bool = True,
) -> bytes:
    """Fetch bounded HTTPS data with origin-scoped credentials; a body selects POST."""
    origin = _https_origin(url)
    headers = {"User-Agent": negotiation.user_agent, "Accept": negotiation.accept}
    if authenticated and TOKEN and origin == _https_origin(GITHUB_API):
        headers["Authorization"] = f"Bearer {TOKEN}"
        headers["X-GitHub-Api-Version"] = "2022-11-28"
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, headers=headers, data=data)
    opener = urllib.request.build_opener(_SameOriginHTTPSRedirect())
    with opener.open(request, timeout=30) as response:
        body = response.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        raise RuntimeError("HTTPS response exceeds the size limit")
    return body


def github_json(path: str, params: dict[str, str | int] | None = None) -> Any:
    """Decode a GitHub REST response using the configured API credential."""
    url = f"{GITHUB_API}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return json.loads(request_bytes(url).decode("utf-8"))


def public_github_json(path: str, params: dict[str, str | int] | None = None) -> Any:
    """Fetch public REST data without including the GitHub credential."""
    url = f"{GITHUB_API}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return json.loads(request_bytes(url, authenticated=False).decode("utf-8"))


def github_graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
    """Read authenticated GraphQL metrics and reject provider-reported errors."""
    if not TOKEN:
        raise RuntimeError("GITHUB_TOKEN is required for GraphQL profile metrics")
    payload = json.dumps({"query": query, "variables": variables}).encode("utf-8")
    result = json.loads(request_bytes(GITHUB_GRAPHQL, data=payload).decode("utf-8"))
    if result.get("errors"):
        raise RuntimeError(f"GitHub GraphQL error: {result['errors']}")
    return result["data"]


def markdown_text(value: str) -> str:
    """Normalize visible provider text and escape Markdown link-label brackets."""
    value = html.unescape(value or "").replace("\n", " ").strip()
    value = re.sub(r"\s+", " ", value)
    return value.replace("[", "\\[").replace("]", "\\]")


def iso_date(value: str | None) -> str:
    """Normalize a timestamp to its UTC date; return empty text for missing or invalid input."""
    if not value:
        return ""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).date().isoformat()
    except ValueError:
        return ""


def update_section(readme: str, section: str, lines: list[str]) -> str:
    """Replace only the first matching managed README region; require both boundary markers."""
    start, end = SECTIONS[section]
    if start not in readme or end not in readme:
        raise RuntimeError(f"README markers missing for {section}")
    pattern = re.compile(re.escape(start) + r".*?" + re.escape(end), re.DOTALL)
    body = "\n".join(lines).strip()
    return pattern.sub(lambda _: f"{start}\n{body}\n{end}", readme, count=1)



def _article_variants(name: str) -> Iterator[tuple[str, str]]:
    """Read canonical locale/slug pairs from one public Article manifest."""
    article = public_github_json(
        f"/repos/{BLOG_SOURCE_REPO}/contents/posts/{urllib.parse.quote(name, safe='')}/article.json",
        {"ref": BLOG_SOURCE_REF},
    )
    if article.get("encoding") != "base64" or not article.get("content"):
        raise RuntimeError(f"Article manifest is not available as base64 content: {name}")
    try:
        manifest = json.loads(base64.b64decode(article["content"]).decode("utf-8"))
    except ValueError as exc:
        raise RuntimeError(f"invalid Article manifest JSON: {name}") from exc
    variants = manifest.get("variants")
    if not isinstance(variants, list):
        raise TypeError(f"Article manifest variants are missing: {name}")
    for variant in variants:
        if not isinstance(variant, dict):
            raise TypeError(f"Article manifest variant is malformed: {name}")
        locale = str(variant.get("locale") or "").strip()
        slug = str(variant.get("slug") or "").strip()
        if not locale or not slug:
            raise RuntimeError(f"Article manifest locale/slug is missing: {name}")
        yield slug, locale


def article_locale_slugs() -> dict[str, str]:
    """Read canonical Article locale projections and reject conflicting slugs."""
    entries = public_github_json(
        f"/repos/{BLOG_SOURCE_REPO}/contents/posts",
        {"ref": BLOG_SOURCE_REF},
    )
    if not isinstance(entries, list):
        raise TypeError("blog source posts listing is not a directory")

    locale_by_slug: dict[str, str] = {}
    for entry in entries:
        if entry.get("type") != "dir":
            continue
        name = str(entry.get("name") or "")
        if not name:
            continue
        for slug, locale in _article_variants(name):
            previous = locale_by_slug.get(slug)
            if previous is not None and previous != locale:
                raise RuntimeError(f"Article slug maps to multiple locales: {slug}")
            locale_by_slug[slug] = locale
    if not locale_by_slug:
        raise RuntimeError("blog source returned no Article locale projections")
    return locale_by_slug


def feed_entry_slug(link: str) -> str:
    """Extract and URL-decode the final path segment for canonical article lookup."""
    path = urllib.parse.urlparse(link).path.rstrip("/")
    return urllib.parse.unquote(path.rsplit("/", 1)[-1]) if path else ""


def _reject_xml_declaration(*_args: object) -> NoReturn:
    """Reject DTDs and entity declarations before expansion or external lookup."""
    raise RuntimeError("RSS XML must not contain DTDs or entity declarations")


@dataclasses.dataclass
class _RSSFrame:
    """Track one open tag and, for direct item fields, its initial text."""

    name: str
    item: dict[str, str] | None = None
    text: list[str] | None = None
    child_started: bool = False


class _RSSProjection:
    """Project RSS item fields directly without constructing an XML tree."""

    def __init__(self) -> None:
        """Initialize an empty ordered RSS projection and parser frame stack."""
        self.stack: list[_RSSFrame] = []
        self.items: list[dict[str, str]] = []

    def start(self, name: str, _attrs: dict[str, str]) -> None:
        """Collect unqualified descendant items in document order."""
        if len(self.stack) >= 256:
            raise RuntimeError("RSS XML exceeds the nesting limit")
        parent = self.stack[-1] if self.stack else None
        frame = _RSSFrame(name)
        if parent is not None:
            parent.child_started = True
            if name == "item":
                frame.item = {}
                self.items.append(frame.item)
            if parent.item is not None and name not in parent.item:
                frame.text = []
        self.stack.append(frame)

    def characters(self, data: str) -> None:
        """Capture only initial direct text, matching RSS field text semantics."""
        if self.stack:
            frame = self.stack[-1]
            if frame.text is not None and not frame.child_started:
                frame.text.append(data)

    def end(self, _name: str) -> None:
        """Retain the first direct field occurrence, including empty fields."""
        frame = self.stack.pop()
        if frame.text is not None:
            parent = self.stack[-1]
            if parent.item is not None:
                parent.item[frame.name] = "".join(frame.text)


def _parse_public_rss(data: bytes) -> list[dict[str, str]]:
    """Parse bounded RSS using Expat; reject DTDs and custom entities in any encoding."""
    if len(data) > MAX_RSS_BYTES:
        raise RuntimeError("RSS XML exceeds the size limit")
    projection = _RSSProjection()
    parser = expat.ParserCreate(namespace_separator="}")
    parser.StartElementHandler = projection.start
    parser.EndElementHandler = projection.end
    parser.CharacterDataHandler = projection.characters
    parser.StartDoctypeDeclHandler = _reject_xml_declaration
    parser.EntityDeclHandler = _reject_xml_declaration
    parser.ExternalEntityRefHandler = _reject_xml_declaration
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.Parse(data, True)
    return projection.items


def latest_writing() -> list[str]:
    """Rank the five newest English articles using canonical locale manifests before title heuristics."""
    locale_by_slug = article_locale_slugs()
    data = request_bytes(
        BLOG_FEED, negotiation=RequestHeaders(accept="application/rss+xml, application/xml;q=0.9, */*;q=0.8")
    )
    items = _parse_public_rss(data)
    posts: list[tuple[datetime, str, str]] = []
    for item in items:
        title = item.get("title", "").strip()
        link = item.get("link", "").strip()
        published = item.get("pubDate", "").strip()
        if not title or not link:
            continue
        slug = feed_entry_slug(link)
        managed_locale = locale_by_slug.get(slug)
        if managed_locale is not None:
            if managed_locale != "en":
                continue
        elif re.search(r"[가-힣]", title):
            # Pre-Article legacy entries have no canonical locale metadata.
            continue
        try:
            dt = email.utils.parsedate_to_datetime(published)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            dt = dt.astimezone(timezone.utc)
        except (TypeError, ValueError):
            dt = datetime.min.replace(tzinfo=timezone.utc)
        posts.append((dt, markdown_text(title), link))
    posts.sort(key=lambda post: post[0], reverse=True)
    if not posts:
        raise RuntimeError("RSS feed returned no English-titled posts")
    return [f"- [{title}]({link}) — {dt.date().isoformat()}" for dt, title, link in posts[:LATEST_WRITING_LIMIT]]


COLLABORATION_SEARCH_LIMIT = 8
COLLABORATION_PAGE_LIMIT = 3
# The updater process can use up to six anonymous search requests; the
# separate overview renderer uses at most two (one issue search per theme).
# GitHub documents a shared anonymous search limit of 10/minute. A failure
# never causes additional public retries in the same process.
PUBLIC_ISSUE_SEARCH_LIMIT = 6


@dataclasses.dataclass
class _PublicIssueSearchState:
    """Per-process budget and qualified anonymous query populations."""

    queries: set[tuple[tuple[str, str | int], ...]] = dataclasses.field(default_factory=set)
    requests: int = 0
    failed: bool = False


_public_issue_state = _PublicIssueSearchState()


class _IssueSearchPRMismatch(RuntimeError):
    """A canonical PR was returned by a query requesting issues only."""


def _search_identity(raw: Any) -> tuple[str, int]:
    """Extract the canonical repository and positive issue/PR number."""
    if not isinstance(raw, dict):
        raise TypeError("GitHub search item is not an object")
    repository_url = raw.get("repository_url")
    repo = re.fullmatch(
        r"https://api\.github\.com/repos/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)",
        repository_url if isinstance(repository_url, str) else "",
    )
    number = raw.get("number")
    if repo is None or type(number) is not int or number <= 0:
        raise RuntimeError("GitHub search item identity is invalid")
    return repo.group(1), number


def _verify_search_row_kind(raw: dict[str, Any], kind: str, name: str, number: int) -> None:
    """Reject contradictory PR/type markers or noncanonical display URLs."""
    marker = raw.get("pull_request")
    if kind == "pr":
        if not isinstance(marker, dict) or str(marker.get("url") or "").lower() != (
            f"{GITHUB_API}/repos/{name}/pulls/{number}".lower()
        ):
            raise RuntimeError("GitHub PR search returned a non-PR or invalid PR item")
        route = "pull"
    else:
        if "pull_request" in raw:
            raise RuntimeError("GitHub issue search returned a pull request")
        route = "issues"
    if str(raw.get("html_url") or "").lower() != f"https://github.com/{name}/{route}/{number}".lower():
        raise RuntimeError("GitHub search item URL contradicts its identity/type")


def _verify_search_row_author(raw: dict[str, Any]) -> None:
    """Require the configured GitHub identity for authored search rows."""
    user = raw.get("user")
    login = user.get("login") if isinstance(user, dict) else None
    if not isinstance(login, str) or login.lower() != USER.lower():
        raise RuntimeError("GitHub authored search returned a different author")


def _search_row_key(raw: Any, kind: str, *, authored: bool) -> tuple[str, int]:
    """Bind returned issue/PR identity to the requested type and canonical resource."""
    try:
        name, number = _search_identity(raw)
    except TypeError as exc:
        raise RuntimeError(str(exc)) from exc
    _verify_search_row_kind(raw, kind, name, number)
    if authored:
        _verify_search_row_author(raw)
    return name.lower(), number


def _validate_search_page(
    result: Any, kind: str, params: dict[str, str | int], *, authored: bool
) -> tuple[int, list[dict[str, Any]]]:
    """Require an explicit complete search receipt; do not reinterpret mismatched rows."""
    if not isinstance(result, dict) or result.get("incomplete_results") is not False:
        raise RuntimeError("GitHub search was incomplete or unverified")
    total = result.get("total_count")
    rows = result.get("items")
    size = int(params["per_page"])
    page = int(params.get("page", 1))
    if type(total) is not int or total < 0 or not isinstance(rows, list):
        raise RuntimeError("GitHub search count/items are invalid")
    expected = min(size, max(0, min(total, 1000) - (page - 1) * size))
    if len(rows) != expected:
        raise RuntimeError("GitHub search count contradicts page population")
    seen: set[tuple[str, int]] = set()
    issue_pr_mismatch = False
    for raw in rows:
        row_kind = kind
        if kind == "issue" and isinstance(raw, dict) and "pull_request" in raw:
            # Validate the contradictory row as a canonical PR. Inspect the
            # whole page before authorizing a public fallback for type alone.
            row_kind = "pr"
            issue_pr_mismatch = True
        key = _search_row_key(raw, row_kind, authored=authored)
        if key in seen:
            raise RuntimeError("GitHub search returned duplicate items")
        seen.add(key)
    if issue_pr_mismatch:
        raise _IssueSearchPRMismatch("GitHub issue search returned a pull request")
    return total, rows


def _public_issue_params(params: dict[str, str | int]) -> dict[str, str | int]:
    """Allow only the three existing public issue queries, with no widened scope."""
    query = params.get("q")
    terms = query.split() if isinstance(query, str) else []
    authored = f"author:{USER}"
    excluded = f"-user:{USER}"
    issue_public = {"is:issue", "is:public"}
    allowed = (
        issue_public | {authored},
        issue_public | {authored, excluded},
        issue_public | {f"commenter:{USER}", excluded},
    )
    if len(terms) != len(set(terms)) or set(terms) not in allowed:
        raise RuntimeError("Public issue search fallback scope is invalid")
    return {**params, "q": " ".join("type:issue" if term == "is:issue" else term for term in terms)}


def _public_issue_page(params: dict[str, str | int], *, authored: bool) -> tuple[int, list[dict[str, Any]]]:
    """Consume one bounded anonymous issue-search request; latch a failed response for the process."""
    if _public_issue_state.failed or _public_issue_state.requests >= PUBLIC_ISSUE_SEARCH_LIMIT:
        raise RuntimeError("Public issue search fallback unavailable or budget exhausted")
    public_params = _public_issue_params(params)
    _public_issue_state.requests += 1
    try:
        result = public_github_json("/search/issues", public_params)
        return _validate_search_page(result, "issue", public_params, authored=authored)
    except Exception:
        # A denied, incomplete or otherwise unusable fallback is not a reason
        # to keep attempting anonymous search in this process.
        _public_issue_state.failed = True
        raise


def _search_page(kind: str, params: dict[str, str | int], *, authored: bool) -> tuple[int, list[dict[str, Any]]]:
    # A qualified fallback population keeps a single transport across pages.
    """Validate native search rows or use a qualified anonymous issue population without mixing pages."""
    identity = tuple(sorted((key, value) for key, value in params.items() if key != "page"))
    if kind == "issue" and identity in _public_issue_state.queries:
        return _public_issue_page(params, authored=authored)
    result = github_json("/search/issues", params)
    try:
        return _validate_search_page(result, kind, params, authored=authored)
    except _IssueSearchPRMismatch:
        # The hosted workflow token has returned real PRs for is:issue.
        # Retry the equivalent PUBLIC query once without that credential,
        # never mixing authenticated and anonymous pages of a population.
        if kind != "issue" or not TOKEN or params.get("page", 1) != 1:
            raise
        print("GitHub issue search returned a pull request; attempting bounded public-only type:issue search")
        qualified = _public_issue_page(params, authored=authored)
        _public_issue_state.queries.add(identity)
        return qualified


def _external_thread(item: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize an external GitHub issue or PR into a candidate with canonical identity."""
    repository_url = str(item.get("repository_url") or "")
    if "/repos/" not in repository_url:
        return None
    repo = repository_url.split("/repos/", 1)[1]
    number = item.get("number")
    if (
        repo.count("/") != 1
        or repo.lower().startswith(f"{USER.lower()}/")
        or not isinstance(number, int)
        or number <= 0
    ):
        return None
    kind = "PR" if "pull_request" in item else "Issue"
    return {
        "key": (repo.lower(), number),
        "repo": repo,
        "number": number,
        "kind": kind,
        "title": markdown_text(str(item.get("title") or "")),
        "url": str(item.get("html_url") or ""),
        "updated_at": str(item.get("updated_at") or item.get("created_at") or ""),
        "notes": set(),
    }


@dataclasses.dataclass
class _VerifiedActivity:
    """A nonempty receipt containing the owner's latest timestamp and activity types."""

    when: str
    notes: set[str]


def _owner_activity_timestamp(record: dict[str, Any], note: str) -> str | None:
    """Return a qualifying owner's canonical UTC activity timestamp, if present."""
    if str((record.get("user") or {}).get("login") or "").lower() != USER.lower():
        return None
    if note == "reviewed" and str(record.get("state") or "").upper() not in (
        "APPROVED", "CHANGES_REQUESTED", "COMMENTED"
    ):
        return None
    timestamp = str((record.get("submitted_at") if note == "reviewed" else record.get("created_at")) or "")
    return _activity_timestamp(timestamp).isoformat() if timestamp else None


def _verified_endpoint_activity(path: str, note: str) -> str:
    """Find the owner's latest activity in a bounded, exhaustively read endpoint."""
    last_activity = ""
    for page in range(1, COLLABORATION_PAGE_LIMIT + 1):
        batch = github_json(path, {"per_page": 100, "page": page})
        if not isinstance(batch, list):
            raise TypeError(f"GitHub collaboration detail is not a list: {path}")
        for record in batch:
            timestamp = _owner_activity_timestamp(record, note)
            if timestamp:
                last_activity = max(last_activity, timestamp)
        if len(batch) < 100:
            return last_activity
    # Do not publish an unverified 'latest' activity from a truncated thread.
    raise RuntimeError(f"GitHub collaboration history exceeds scan limit: {path}")


def _verified_user_activity(
    repo: str, number: int, *, channel: str
) -> _VerifiedActivity | None:
    """Check actual activity, not the thread's updated_at (which anyone can change)."""
    endpoints = (
        [(f"/repos/{repo}/issues/{number}/comments", "commented")]
        if channel == "commented"
        else [
            (f"/repos/{repo}/pulls/{number}/reviews", "reviewed"),
            (f"/repos/{repo}/pulls/{number}/comments", "review comment"),
        ]
    )
    last_activity = ""
    notes: set[str] = set()
    for path, note in endpoints:
        timestamp = _verified_endpoint_activity(path, note)
        if timestamp:
            notes.add(note)
            last_activity = max(last_activity, timestamp)
    return _VerifiedActivity(last_activity, notes) if notes else None


def _external_collaboration() -> dict[tuple[str, int], dict[str, Any]]:
    """Use persistent issue/PR search instead of the 300-event public timeline."""
    merged: dict[tuple[str, int], dict[str, Any]] = {}
    for qualifier, kind, channel in (
        (f"commenter:{USER}", "issue", "commented"),
        (f"commenter:{USER}", "pr", "commented"),
        (f"reviewed-by:{USER}", "pr", "reviewed"),
    ):
        _, rows = _search_page(
            kind,
            {
                "q": f"{qualifier} is:{kind} is:public -user:{USER}",
                "sort": "updated",
                "order": "desc",
                "per_page": COLLABORATION_SEARCH_LIMIT,
            },
            authored=False,
        )
        for raw in rows:
            item = _external_thread(raw)
            if item is None or not item["title"] or not item["url"]:
                continue
            try:
                verified = _verified_user_activity(item["repo"], item["number"], channel=channel)
            except Exception as exc:
                raise RuntimeError(f"could not verify collaboration in {item['repo']}#{item['number']}") from exc
            if verified is None:
                continue
            when, notes = verified.when, verified.notes
            item["updated_at"] = when
            item["notes"] = notes
            previous = merged.get(item["key"])
            if previous is None:
                merged[item["key"]] = item
            else:
                if previous["kind"] != item["kind"]:
                    raise RuntimeError("GitHub collaboration searches disagree on thread type")
                previous["notes"].update(notes)
                previous["updated_at"] = max(previous["updated_at"], when)
    return merged


def _contribution_activity_label(item: dict[str, Any], *, authored: bool) -> str:
    """Place the activity classification before the (potentially long) title."""
    kind = item["kind"]
    notes = item["notes"]
    if authored:
        labels = [kind]
        labels.extend(
            label for note, label in (
                ("commented", "Commented"),
                ("reviewed", "Reviewed"),
                ("review comment", "Review Comment"),
            )
            if note in notes
        )
        return " · ".join(labels)

    if kind == "Issue":
        return "Commented on Issue" if "commented" in notes else "Issue"

    labels = []
    if "commented" in notes:
        labels.append("Commented on PR")
    if "reviewed" in notes:
        labels.append("Reviewed" if labels else "Reviewed PR")
    if "review comment" in notes:
        labels.append("Review Comment" if labels else "Review Comment on PR")
    return " · ".join(labels) or "PR"



def _upstream_evidence_score(raw: dict[str, Any]) -> int:
    """Heuristic for evidence-rich reports, not a judgment of project impact."""
    body = str(raw.get("body") or "")
    if len(body) < 220:
        return 0
    score = 0
    signals = (
        (r"\b(?:steps? to reproduce|reproduction|reproducer)\b", 2),
        (r"\bexpected (?:behavior|result)\b", 1),
        (r"\bactual (?:behavior|result)\b", 1),
        (r"\b(?:environment|versions?|platform)\b", 1),
        (r"\b(?:root cause|source paths?|\.java|\.cpp|\.rs|stack trace)\b", 1),
        (r"\b(?:benchmark|measurement|measured|rss|pss|experiment|comparison)\b", 1),
        (r"\b(?:regression|lifecycle|memory leak|cleanup|performance)\b", 1),
    )
    for pattern, points in signals:
        if re.search(pattern, body, re.IGNORECASE):
            score += points
    if chr(96) * 3 in body:
        score += 1
    if re.search(r"\b\d+(?:\.\d+)?\s*(?:MiB|GiB|MB|GB|ms|%)\b", body, re.IGNORECASE):
        score += 2
    if len(body) >= 1200:
        score += 1
    reactions = raw.get("reactions") or {}
    if isinstance(reactions, dict) and int(reactions.get("total_count") or 0) > 0:
        score += 1
    if int(raw.get("comments") or 0) >= 2:
        score += 1
    return score


def _youtrack_identity(raw: dict[str, Any], seen: set[str]) -> str:
    """Bind an explicitly public row to the configured reporter and unique issue ID."""
    identity = raw.get("idReadable")
    reporter = raw.get("reporter")
    message = "YouTrack issue identity or author could not be verified"
    if not isinstance(identity, str) or not re.fullmatch(r"[A-Z][A-Z\d]*-[1-9]\d*", identity, re.ASCII):
        raise RuntimeError(message)
    if not isinstance(reporter, dict) or reporter.get("login") != YOUTRACK_REPORTER:
        raise RuntimeError(message)
    if raw.get(YOUTRACK_TYPE_FIELD) != "Issue" or identity in seen:
        raise RuntimeError(message)
    seen.add(identity)
    return identity


def _youtrack_classification(raw: dict[str, Any]) -> dict[str, str | None]:
    """Validate Type and State; absent and explicitly null fields are ineligible."""
    custom_fields = raw.get("customFields")
    if not isinstance(custom_fields, list):
        raise TypeError("YouTrack issue fields are invalid")
    classification: dict[str, str | None] = {}
    for field in custom_fields:
        if not isinstance(field, dict):
            raise TypeError("YouTrack issue field is invalid")
        name = field.get("name")
        if name not in ("State", "Type"):
            continue
        if name in classification or "value" not in field:
            raise RuntimeError("YouTrack issue classification is invalid")
        value = field["value"]
        if value is not None and (not isinstance(value, dict) or not isinstance(value.get("name"), str)):
            raise RuntimeError("YouTrack issue classification is invalid")
        classification[name] = None if value is None else value["name"]
    return classification


def _youtrack_evidence(raw: dict[str, Any]) -> tuple[str | None, str, int, datetime]:
    """Validate the evidence fields and normalize the creation time to UTC."""
    body, title = raw.get("description"), raw.get("summary")
    comments, created_ms = raw.get("commentsCount"), raw.get("created")
    message = "YouTrack issue evidence is invalid"
    if body is not None and not isinstance(body, str):
        raise RuntimeError(message)
    if not isinstance(title, str) or not title.strip():
        raise RuntimeError(message)
    if type(comments) is not int or comments < 0:
        raise RuntimeError(message)
    if type(created_ms) is not int or created_ms <= 0:
        raise RuntimeError(message)
    try:
        created = datetime.fromtimestamp(created_ms / 1000, UTC)
    except (OverflowError, OSError, ValueError) as exc:
        raise RuntimeError("YouTrack issue creation timestamp is invalid") from exc
    return body, title, comments, created


def _youtrack_candidate(raw: dict[str, Any], identity: str) -> tuple[int, datetime, str, str, str] | None:
    """Score an eligible bug and escape its title for literal Markdown display."""
    classification = _youtrack_classification(raw)
    state = classification.get("State") or ""
    eligible_states = {"Open", "In Progress", "Reopened", "Submitted", "Fixed", "Verified"}
    if classification.get("Type") != "Bug" or state not in eligible_states:
        return None
    body, title, comments, created = _youtrack_evidence(raw)
    score = _upstream_evidence_score({"body": body, "comments": comments})
    if score < NOTABLE_EVIDENCE_THRESHOLD:
        return None
    # Render a literal title, not third-party Markdown or HTML.
    title = html.escape(" ".join(title.split()), quote=False)
    title = re.sub(r"([\\\[\]`*_~])", lambda match: chr(92) + match.group(0), title)
    return score, created, identity, title, state


def _youtrack_page(page: int) -> list[dict[str, Any]]:
    """Fetch a bounded page anonymously from the fixed JetBrains issue endpoint."""
    fields = (
        f"idReadable,summary,description,reporter(login),created,visibility({YOUTRACK_TYPE_FIELD}),"
        "customFields(name,value(name)),commentsCount"
    )
    params = {
        "query": f"by: {YOUTRACK_REPORTER} sort by: created desc",
        "fields": fields,
        "$top": YOUTRACK_PAGE_SIZE,
        "$skip": page * YOUTRACK_PAGE_SIZE,
    }
    url = f"{YOUTRACK_ORIGIN}/api/issues?{urllib.parse.urlencode(params)}"
    batch = json.loads(request_bytes(url, negotiation=RequestHeaders(accept="application/json"), authenticated=False))
    if not isinstance(batch, list) or len(batch) > YOUTRACK_PAGE_SIZE:
        raise RuntimeError("YouTrack issue search returned an invalid page")
    return batch


def _youtrack_public_row(raw: Any) -> dict[str, Any] | None:
    """Require known visibility; never retain restricted issue content."""
    if not isinstance(raw, dict):
        raise TypeError("YouTrack issue search returned an invalid issue")
    visibility = raw.get("visibility")
    if not isinstance(visibility, dict):
        raise TypeError("YouTrack issue visibility is invalid")
    if visibility.get(YOUTRACK_TYPE_FIELD) == "LimitedVisibility":
        return None
    if visibility != {YOUTRACK_TYPE_FIELD: YOUTRACK_PUBLIC_VISIBILITY}:
        raise RuntimeError("YouTrack issue visibility is invalid")
    return raw


def _youtrack_snapshot() -> tuple[list[dict[str, Any] | None], bool]:
    """Read a bounded complete population, probing once at the exact boundary."""
    rows: list[dict[str, Any] | None] = []
    seen: set[str] = set()
    for page in range(YOUTRACK_PAGE_LIMIT):
        batch = _youtrack_page(page)
        for raw in batch:
            public = _youtrack_public_row(raw)
            if public is not None:
                _youtrack_identity(public, seen)
            rows.append(public)
        if len(batch) < YOUTRACK_PAGE_SIZE:
            return rows, page > 0
    if _youtrack_page(YOUTRACK_PAGE_LIMIT):
        raise RuntimeError("YouTrack issue search exceeds verification limit")
    return rows, True


def _youtrack_notable_report() -> list[str]:
    """Select one evidence-rich public report, independently of GitHub slots.

    Anonymous discovery plus explicit unlimited visibility protects reports
    whose audience is restricted even to registered users. No token is sent,
    and no issue identifier is manually pinned.
    """
    if not YOUTRACK_REPORTER:
        return []
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", YOUTRACK_REPORTER):
        raise RuntimeError("YouTrack reporter identity is invalid")
    rows, paginated = _youtrack_snapshot()
    # Offset pagination is not atomic: require two equal complete observations
    # when crossing a page boundary, rather than accepting a shifted ranking.
    if paginated and _youtrack_snapshot()[0] != rows:
        raise RuntimeError("YouTrack issue population changed during verification")
    candidates = [
        candidate for raw in rows if raw is not None
        if (candidate := _youtrack_candidate(raw, raw["idReadable"])) is not None
    ]
    if not candidates:
        return []
    _, created, identity, title, state = max(candidates)
    return [(
        f"- **Issue · YouTrack · {state}** · "
        f"[JetBrains {identity}: {title}]({YOUTRACK_ORIGIN}/issue/{identity})"
        f" — {created.date().isoformat()}"
    )]


def _verified_fix_event(
    event: dict[str, Any], repo: str, closed: str, closing: re.Pattern[str]
) -> dict[str, Any] | None:
    """Accept only an explicit same-repository PR closure merged before the issue closed."""
    if event.get("event") != "cross-referenced":
        return None
    source = (event.get("source") or {}).get("issue") or {}
    if str(source.get("repository_url") or "").lower() != f"{GITHUB_API}/repos/{repo}".lower():
        return None
    pr = source.get("pull_request") or {}
    merged = str(pr.get("merged_at") or "")
    pr_number = source.get("number")
    if not iso_date(merged) or datetime.fromisoformat(merged) > datetime.fromisoformat(closed):
        return None
    valid_number = isinstance(pr_number, int) and pr_number > 0
    if not valid_number or not closing.search(str(source.get("body") or "")):
        return None
    return {
        "number": pr_number,
        "url": f"https://github.com/{repo}/pull/{pr_number}",
        "merged_at": merged,
    }


def _verified_issue_fix(raw: dict[str, Any], item: dict[str, Any]) -> dict[str, Any] | None:
    """Recognize a same-repository merged PR with an explicit closing reference.

    A closed issue, a commit mention, or a generic cross-reference alone is
    insufficient. Prefer false negatives to claiming an unverified fix.
    """
    if raw.get("state") != "closed" or raw.get("state_reason") != "completed":
        return None
    closed = str(raw.get("closed_at") or "")
    if not iso_date(closed):
        return None
    repo = item["repo"]
    number = item["number"]
    target = rf"(?:{re.escape(repo)})?#{number}\b|https://github\.com/{re.escape(repo)}/issues/{number}\b"
    closing = re.compile(
        rf"^\s*(?:fix(?:es|ed)?|close[sd]?|resolve[sd]?)\s+(?:{target})",
        re.IGNORECASE | re.MULTILINE,
    )
    fixes: dict[int, dict[str, Any]] = {}
    for page in range(1, NOTABLE_TIMELINE_PAGE_LIMIT + 1):
        events = github_json(
            f"/repos/{repo}/issues/{number}/timeline",
            {"per_page": 100, "page": page},
        )
        if not isinstance(events, list):
            raise TypeError("GitHub issue timeline was incomplete")
        for event in events:
            fix = _verified_fix_event(event, repo, closed, closing)
            if fix is not None:
                fixes[fix["number"]] = fix
        if len(events) < 100:
            break
    else:
        raise RuntimeError("GitHub issue timeline exceeds verification limit")
    return max(fixes.values(), key=lambda fix: (fix["merged_at"], fix["number"]), default=None)


_NotableCandidate = tuple[int, dict[str, Any], str]
_CompletedReport = tuple[dict[str, Any], dict[str, Any], str]
_Identity = tuple[str, int]


def _notable_search_rows(kind: str, all_seen: set[_Identity]) -> Iterator[dict[str, Any]]:
    """Read a complete authored population, rejecting changed counts or duplicates."""
    seen: set[_Identity] = set()
    expected_total: int | None = None
    for page in range(1, 11):
        total, batch = _search_page(
            kind,
            {
                "q": f"author:{USER} is:{kind} is:public -user:{USER}",
                "sort": "created",
                "order": "desc",
                "per_page": 100,
                "page": page,
            },
            authored=True,
        )
        if total > 1000:
            raise RuntimeError("GitHub notable contribution search exceeds 1,000 results")
        if expected_total is not None and total != expected_total:
            raise RuntimeError("GitHub notable contribution population changed during pagination")
        expected_total = total
        for raw in batch:
            key = _search_row_key(raw, kind, authored=True)
            if key in all_seen:
                raise RuntimeError("GitHub notable contribution search repeated an identity across results")
            all_seen.add(key)
            seen.add(key)
            yield raw
        if len(seen) == total:
            break


def _collect_notable_reports() -> tuple[dict[_Identity, _NotableCandidate], dict[_Identity, _CompletedReport]]:
    """Collect evidence-rich candidates separately from potentially verified outcomes."""
    candidates: dict[_Identity, _NotableCandidate] = {}
    completed: dict[_Identity, _CompletedReport] = {}
    all_seen: set[_Identity] = set()
    for kind in ("issue", "pr"):
        for raw in _notable_search_rows(kind, all_seen):
            item = _external_thread(raw)
            if item is None or not item["title"] or not item["url"]:
                continue
            created = str(raw.get("created_at") or item["updated_at"])
            if kind == "issue" and raw.get("state") == "closed" and raw.get("state_reason") == "completed":
                completed[item["key"]] = (raw, item, created)
            score = _upstream_evidence_score(raw)
            if score >= NOTABLE_EVIDENCE_THRESHOLD:
                candidates[item["key"]] = (score, item, created)
    return candidates, completed


def _verified_notable_outcomes(
    candidates: dict[_Identity, _NotableCandidate],
    completed: dict[_Identity, _CompletedReport],
) -> list[tuple[dict[str, Any], str, dict[str, Any]]]:
    """Select the bounded outcome lane without duplicating evidence-rich reports."""
    outcomes: list[tuple[dict[str, Any], str, dict[str, Any]]] = []
    for raw, item, created in sorted(
        completed.values(),
        key=lambda entry: (str(entry[0].get("closed_at") or ""), entry[1]["key"]),
        reverse=True,
    ):
        fix = _verified_issue_fix(raw, item)
        if fix is None:
            continue
        outcomes.append((item, created, fix))
        candidates.pop(item["key"], None)
        if len(outcomes) >= NOTABLE_OUTCOME_LIMIT:
            break
    return outcomes


def notable_external_contributions() -> tuple[list[str], set[tuple[str, int]]]:
    """Select recent verified upstream outcomes plus evidence-rich work."""
    candidates, completed = _collect_notable_reports()
    outcomes = _verified_notable_outcomes(candidates, completed)
    ranked = sorted(
        candidates.values(),
        key=lambda entry: (
            entry[0],
            entry[2],
            entry[1]["repo"].lower(),
            entry[1]["number"],
        ),
        reverse=True,
    )
    selected = ranked[:NOTABLE_UPSTREAM_LIMIT]
    lines = [
        f"- **Issue · Upstream fix** · "
        f"[{item['repo']}#{item['number']}: {item['title']}]({item['url']})"
        f" — reported {iso_date(created)} · "
        f"[Fix PR #{fix['number']}]({fix['url']}) merged {iso_date(fix['merged_at'])}"
        for item, created, fix in outcomes
    ]
    lines.extend(
        f"- **{item['kind']}** · "
        f"[{item['repo']}#{item['number']}: {item['title']}]({item['url']})"
        f" — {iso_date(created)}"
        for _, item, created in selected
    )
    lines.extend(_youtrack_notable_report())
    return (
        lines or [EMPTY_NOTABLE],
        {item["key"] for _, item, _ in selected} | {item["key"] for item, _, _ in outcomes},
    )


def _recent_cutoff() -> datetime:
    """Return the UTC lower bound of the rolling contribution window."""
    return datetime.now(timezone.utc) - timedelta(days=RECENT_CONTRIBUTION_DAYS)


def _activity_timestamp(timestamp: object) -> datetime:
    """Validate and normalize a GitHub timestamp from potentially absent JSON data."""
    try:
        if not isinstance(timestamp, str):
            raise TypeError("GitHub contribution timestamp is not text")
        value = datetime.fromisoformat(timestamp)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("GitHub contribution timestamp is invalid") from exc
    if value.tzinfo is None:
        raise RuntimeError("GitHub contribution timestamp has no timezone")
    return value.astimezone(timezone.utc)


def _is_recent(timestamp: str, cutoff: datetime) -> bool:
    """Compare a verified activity timestamp to the inclusive rolling cutoff."""
    return _activity_timestamp(timestamp) >= cutoff


def _record_owner_activity(item: dict[str, Any], when: str, notes: set[str]) -> None:
    """Merge owner activity types and retain the most recent verified activity time."""
    item["notes"].update(notes)
    item["updated_at"] = max(
        _activity_timestamp(item["updated_at"]),
        _activity_timestamp(when),
    ).isoformat()


def _verify_authored_activity(item: dict[str, Any]) -> None:
    # Reuse the bounded thread-detail verifier; an actor's own comment or
    # review must actually exist, not merely a recent general thread update.
    """Request the issue or PR channels needed to confirm a newer owner action."""
    channels = ("commented", "reviewed") if item["kind"] == "PR" else ("commented",)
    for channel in channels:
        verified = _verified_user_activity(item["repo"], item["number"], channel=channel)
        if verified is not None:
            _record_owner_activity(item, verified.when, verified.notes)


def _authored_activity_dates(
    item: dict[str, Any], raw: dict[str, Any], cutoff: datetime
) -> datetime | None:
    """Record verified creation and identify a newer, still-unverified thread update."""
    created = _activity_timestamp(raw.get("created_at"))
    item["updated_at"] = created.isoformat()
    thread_updated = _activity_timestamp(raw.get("updated_at"))
    if thread_updated < created:
        raise RuntimeError("GitHub authored thread update predates creation")
    if thread_updated > created and thread_updated >= cutoff:
        return thread_updated
    return None


def _collect_authored_contributions(
    cutoff: datetime,
) -> tuple[dict[_Identity, dict[str, Any]], dict[_Identity, datetime]]:
    """Capture owner-authored baselines and potential newer thread updates."""
    authored: dict[_Identity, dict[str, Any]] = {}
    possible_newer: dict[_Identity, datetime] = {}
    for kind in ("pr", "issue"):
        _, rows = _search_page(
            kind,
            {
                "q": f"author:{USER} is:{kind} is:public -user:{USER}",
                "sort": "updated",
                "order": "desc",
                "per_page": 20,
            },
            authored=True,
        )
        for raw in rows:
            item = _external_thread(raw)
            if item is None:
                continue
            if item["key"] in authored:
                raise RuntimeError("GitHub authored searches repeated an identity across types")
            # Thread updates may belong to someone else. Authoring the thread
            # is verified owner activity; only verified owner collaboration can advance it.
            thread_updated = _authored_activity_dates(item, raw, cutoff)
            if thread_updated is not None:
                possible_newer[item["key"]] = thread_updated
            authored[item["key"]] = item
    return authored, possible_newer


def _merge_authored_activity(
    authored: dict[_Identity, dict[str, Any]], recent: dict[_Identity, dict[str, Any]]
) -> None:
    """Apply verified collaboration timestamps without contradicting authored identity."""
    for key, item in recent.items():
        baseline = authored.get(key)
        if baseline is not None:
            if baseline["kind"] != item["kind"]:
                raise RuntimeError("GitHub authored and collaboration searches disagree on thread type")
            _record_owner_activity(baseline, item["updated_at"], item["notes"])


def _enrich_authored_activity(
    authored: dict[_Identity, dict[str, Any]], possible_newer: dict[_Identity, datetime],
    excluded_keys: set[_Identity],
) -> None:
    """Verify sampled authors when another activity might be newer than known owner activity."""
    # A candidate can be outside the first collaboration-search page despite
    # a newer owner comment. This does not expand the bounded search into an
    # exhaustive global ranking.
    for key, thread_updated in sorted(possible_newer.items()):
        if key not in excluded_keys:
            baseline = authored[key]
            if _activity_timestamp(baseline["updated_at"]) < thread_updated:
                _verify_authored_activity(baseline)


def _select_recent_contributions(
    authored: dict[_Identity, dict[str, Any]], recent: dict[_Identity, dict[str, Any]],
    excluded_keys: set[_Identity], cutoff: datetime,
) -> list[dict[str, Any]]:
    """Rank authored slots first, then fill remaining slots with distinct collaborations."""
    # Preserve four authored slots, then up to two distinct collaboration-only
    # threads. Sort the combined display by verified recent activity.
    authored_items = sorted(
        (item for key, item in authored.items()
         if key not in excluded_keys and _is_recent(item["updated_at"], cutoff)),
        key=lambda item: (item["updated_at"], item["repo"].lower(), item["number"]),
        reverse=True,
    )
    selected = authored_items[:4]
    additional = sorted(
        (item for key, item in recent.items()
         if key not in authored and key not in excluded_keys and _is_recent(item["updated_at"], cutoff)),
        key=lambda item: (item["updated_at"], item["repo"].lower(), item["number"]),
        reverse=True,
    )
    selected.extend(additional[: max(0, 6 - len(selected))])
    selected.sort(
        key=lambda item: (item["updated_at"], item["repo"].lower(), item["number"]),
        reverse=True,
    )
    return selected


def external_contributions(
    *, excluded_keys: set[tuple[str, int]] | None = None
) -> list[str]:
    """Use authored Issues/PRs as baseline and verified collaboration as enrichment."""
    excluded_keys = excluded_keys or set()
    cutoff = _recent_cutoff()
    authored, possible_newer = _collect_authored_contributions(cutoff)
    # A failed search or verification is not "no activity". Abort the refresh
    # so the last published README is retained instead of silently losing data.
    recent = _external_collaboration()
    _merge_authored_activity(authored, recent)
    _enrich_authored_activity(authored, possible_newer, excluded_keys)
    selected = _select_recent_contributions(authored, recent, excluded_keys, cutoff)
    if not selected:
        return [EMPTY_RECENT]

    lines = []
    for item in selected:
        label = _contribution_activity_label(item, authored=item["key"] in authored)
        lines.append(
            f"- **{label}** · "
            f"[{item['repo']}#{item['number']}: {item['title']}]({item['url']})"
            f" — {iso_date(item['updated_at'])}"
        )
    return lines


def _public_repo_name(row: dict[str, Any]) -> str:
    """Bind the canonical repository name to the verified public owner's identity."""
    full_name, owner = row.get("full_name"), row.get("owner")
    if not isinstance(owner, dict) or not isinstance(owner.get("login"), str) or owner["login"].lower() != USER.lower():
        raise RuntimeError("Unverified public repository owner")
    if not isinstance(full_name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", full_name):
        raise RuntimeError("Unverified public repository name")
    name = full_name.lower()
    if not name.startswith(USER.lower() + "/"):
        raise RuntimeError("Unverified public repository identity")
    return name


def _public_repo_metric(row: Any) -> tuple[int, str, bool, int]:
    """Read one qualified public repository record without coercing provider fields."""
    if not isinstance(row, dict):
        raise TypeError("Invalid public repository inventory row")
    identity = row.get("id")
    if type(identity) is not int or identity <= 0:
        raise RuntimeError("Unverified public repository ID")
    if row.get("private") is not False or type(row.get("fork")) is not bool:
        raise RuntimeError("Unverified public repository visibility")
    return identity, _public_repo_name(row), row["fork"], metric_count(row.get("stargazers_count"))


def _register_repo_identity(identity: int, name: str, seen_ids: set[int], seen_names: set[str]) -> None:
    """Reject duplicates and track complete inventory coverage across pages."""
    if identity in seen_ids or name in seen_names:
        raise RuntimeError("Duplicate public repository identity")
    seen_ids.add(identity)
    seen_names.add(name)


def owned_public_repo_stats() -> tuple[int, int]:
    """Count unique owned non-fork public repositories, including archived ones."""
    repo_count = stars = 0
    seen_ids: set[int] = set()
    seen_names: set[str] = set()
    profile_name = f"{USER.lower()}/{USER.lower()}"
    for page in range(1, 31):
        rows = github_json(f"/users/{USER}/repos", {"type": "owner", "sort": "full_name", "per_page": 100, "page": page})
        if not isinstance(rows, list) or len(rows) > 100:
            raise RuntimeError("Invalid public repository inventory page")
        for row in rows:
            identity, name, fork, value = _public_repo_metric(row)
            _register_repo_identity(identity, name, seen_ids, seen_names)
            if name == profile_name and fork:
                raise RuntimeError("Own profile repository identity cannot be a fork")
            if not fork:
                repo_count += 1
                stars += value
        if len(rows) < 100:
            if profile_name not in seen_names:
                raise RuntimeError("Public repository inventory lacks its own profile repository")
            return repo_count, stars
    raise RuntimeError("Public repository inventory pagination limit reached")


def _refresh_date(value: Any) -> str:
    """Verify provider UTC timestamps before using only their calendar date."""
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value):
        raise RuntimeError("Invalid managed refresh activity timestamp")
    try:
        return datetime.fromisoformat(value).date().isoformat()
    except ValueError as exc:
        raise RuntimeError("Invalid managed refresh activity timestamp") from exc


def _profile_pr_identity(row: Any) -> tuple[int, bool]:
    """Read the exact PR number and author before examining owner-only branch evidence."""
    if not isinstance(row, dict) or type(row.get("number")) is not int or row["number"] <= 0:
        raise RuntimeError("Invalid profile PR history row")
    actor = row.get("user")
    login = actor.get("login") if isinstance(actor, dict) else None
    if not isinstance(login, str) or not re.fullmatch(r"[A-Za-z0-9-]+(?:\[bot\])?", login):
        raise RuntimeError("Unknown profile PR author identity")
    return row["number"], login.lower() == USER.lower()


def _profile_pr_branch(row: dict[str, Any]) -> str:
    """An owner-authored historical PR must have an unambiguous branch identity."""
    head = row.get("head")
    ref = head.get("ref") if isinstance(head, dict) else None
    if not isinstance(ref, str):
        raise TypeError("Unknown profile PR branch identity")
    return ref


def _same_managed_origin(row: dict[str, Any], ref: str, repository: str) -> bool:
    """Only same-repository reserved branches can be automation, never a confirmed fork."""
    if not ref.startswith("automation/profile-refresh-"):
        return False
    origin = row["head"].get("repo")
    origin_name = origin.get("full_name") if isinstance(origin, dict) else None
    if not isinstance(origin_name, str):
        raise TypeError("Unknown managed refresh repository identity")
    return origin_name.lower() == repository.lower()


def _managed_refresh_dates(row: dict[str, Any], ref: str, authored: bool) -> set[str]:
    """Prove the reserved automation identity and creation/merge lifecycle dates."""
    body = row.get("body")
    if (not re.fullmatch(r"automation/profile-refresh-[1-9][0-9]*-[1-9][0-9]*", ref)
            or not authored or row.get("title") != "chore: refresh profile activity"
            or not isinstance(body, str) or body.splitlines().count("<!-- managed-profile-refresh:v1 -->") != 1
            or "merged_at" not in row):
        raise RuntimeError("Unverified historical managed refresh identity")
    created = _refresh_date(row.get("created_at"))
    dates = {created}
    if row["merged_at"] is not None:
        merged = _refresh_date(row["merged_at"])
        if row["merged_at"] < row["created_at"]:
            raise RuntimeError("Managed refresh merged before creation")
        dates.add(merged)
    return dates


def managed_refresh_evidence() -> tuple[int, tuple[str, ...], int]:
    """Read complete public profile PR history; identify only verified automation.

    A reviewer may wrap the PR body, so historical read-only classification
    accepts one exact marker line anywhere. Count ordinary owner-authored PRs
    separately, including ordinary work from a fork. Active guards are unchanged.
    """
    repository = f"{USER}/{USER}"
    if not re.fullmatch(r"[A-Za-z0-9-]{1,39}", USER):
        raise RuntimeError("Invalid profile repository identity")
    seen: set[int] = set()
    dates: set[str] = set()
    managed = manual = 0
    for page in range(1, 31):
        rows = github_json(f"/repos/{repository}/pulls", {"state": "all", "per_page": 100, "page": page})
        if not isinstance(rows, list) or len(rows) > 100:
            raise RuntimeError("Invalid profile PR history page")
        for row in rows:
            number, authored = _profile_pr_identity(row)
            if number in seen:
                raise RuntimeError("Duplicate profile PR history row")
            seen.add(number)
            # Verified other authors cannot affect our historical counts. A
            # deleted contributor fork is irrelevant here, but remains subject
            # to the separate strict live-PR overlap and mutation guards.
            if not authored:
                continue
            ref = _profile_pr_branch(row)
            if _same_managed_origin(row, ref, repository):
                dates.update(_managed_refresh_dates(row, ref, authored))
                managed += 1
            else:
                manual += 1
        if len(rows) < 100:
            if not seen:
                raise RuntimeError("Profile PR history unexpectedly empty")
            return managed, tuple(sorted(dates)), manual
    raise RuntimeError("Profile PR history pagination limit reached")


def search_total(query: str) -> int:
    # Provider totals are sampled, not independently enumerated; reject
    # contradictory item types/counts rather than publish an unqualified total.
    """Return a provider total only for a verified public authored issue or PR query."""
    kinds = [term[3:] for term in query.split() if term in ("is:pr", "is:issue")]
    if len(kinds) != 1 or f"author:{USER}" not in query.split() or "is:public" not in query.split():
        raise RuntimeError("GitHub metric search scope is invalid")
    total, _ = _search_page(kinds[0], {"q": query, "per_page": 10}, authored=True)
    return total


def outside_profile_pr_total() -> int:
    """Sample an independent public PR population that excludes the refresh repository."""
    repository = f"{USER}/{USER}"
    query = f"author:{USER} is:pr is:public -repo:{repository}"
    total, rows = _search_page("pr", {"q": query, "per_page": 10}, authored=True)
    if any(_search_identity(row)[0].lower() == repository.lower() for row in rows):
        raise RuntimeError("Independent public PR search included the refresh repository")
    return metric_count(total)


def contribution_calendar() -> tuple[int, list[dict[str, Any]], str, str]:
    """Read the authenticated GraphQL calendar for the last 365 UTC dates."""
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=364)
    query = """
    query ProfileContributions($login: String!, $from: DateTime!, $to: DateTime!) {
      user(login: $login) {
        contributionsCollection(from: $from, to: $to) {
          contributionCalendar {
            totalContributions
            weeks {
              contributionDays {
                contributionCount
                date
              }
            }
          }
        }
      }
    }
    """
    data = github_graphql(
        query,
        {"login": USER, "from": start.isoformat(), "to": now.isoformat()},
    )
    calendar = data["user"]["contributionsCollection"]["contributionCalendar"]
    days: list[dict[str, Any]] = []
    for week in calendar["weeks"]:
        days.extend(week["contributionDays"])
    return metric_count(calendar["totalContributions"]), days, start.date().isoformat(), now.date().isoformat()


def xml_escape(value: str) -> str:
    """Escape provider text for XML text and attribute contexts."""
    return html.escape(str(value), quote=True)


def write_text(path: Path, content: str) -> None:
    """Create parent directories and write a generated asset as UTF-8."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def stats_svg(metrics: list[tuple[str, str]], *, dark: bool) -> str:
    """Render the existing statistics card layout with the selected light or dark palette."""
    bg = "#0d1117" if dark else "#ffffff"
    border = "#30363d" if dark else "#d0d7de"
    title = "#f0f6fc" if dark else "#1f2328"
    muted = "#8b949e" if dark else "#656d76"
    accent = "#58a6ff" if dark else "#0969da"
    width, height = 880, 176
    card_w = 164
    gap = 10
    start_x = 20

    cards = []
    for i, (label, value) in enumerate(metrics):
        x = start_x + i * (card_w + gap)
        cards.append(
            f'<rect x="{x}" y="64" width="{card_w}" height="88" rx="8" fill="{bg}" stroke="{border}"/>'
            f'<text x="{x + 14}" y="91" font-size="13" fill="{muted}">{xml_escape(label)}</text>'
            f'<text x="{x + 14}" y="128" font-size="27" font-weight="600" fill="{accent}">{xml_escape(value)}</text>'
        )

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">'
        f'<rect width="{width}" height="{height}" rx="10" fill="{bg}" stroke="{border}"/>'
        f'<style>text{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif}}</style>'
        f'<text x="20" y="34" font-size="18" font-weight="600" fill="{title}">GitHub · first-party public data</text>'
        f'<text x="20" y="53" font-size="11" fill="{muted}">Generated from GitHub REST and GraphQL APIs by this profile repository</text>'
        + "".join(cards)
        + "</svg>"
    )


def _heatmap_level(count: int, max_count: int) -> int:
    """Map a daily count to the existing relative intensity thresholds."""
    if count <= 0 or max_count <= 0:
        return 0
    ratio = count / max_count
    if ratio <= 0.25:
        return 1
    if ratio <= 0.5:
        return 2
    if ratio <= 0.75:
        return 3
    return 4


def _heatmap_cells(
    parsed: list[tuple[date, int]], levels: list[str], geometry: tuple[int, int, int, int],
) -> list[str]:
    """Render each daily cell in calendar order with its tooltip."""
    cell, gap, grid_x, grid_y = geometry
    first_sunday = parsed[0][0] - timedelta(days=(parsed[0][0].weekday() + 1) % 7)
    max_count = max((count for _, count in parsed), default=0)
    cells = []
    for day_date, count in parsed:
        week = (day_date - first_sunday).days // 7
        weekday = (day_date.weekday() + 1) % 7
        x = grid_x + week * (cell + gap)
        y = grid_y + weekday * (cell + gap)
        cells.append(
            f'<rect x="{x}" y="{y}" width="{cell}" height="{cell}" rx="2" fill="{levels[_heatmap_level(count, max_count)]}">'
            f'<title>{xml_escape(day_date.isoformat())}: {count} contribution{"s" if count != 1 else ""}</title></rect>'
        )
    return cells


def heatmap_svg(total: int, days: list[dict[str, Any]], start_date: str, end_date: str, *, dark: bool) -> str:
    """Render a contribution calendar with the existing light or dark theme."""
    bg, border, title, muted, levels = (
        ("#0d1117", "#30363d", "#f0f6fc", "#8b949e", ["#161b22", "#0e4429", "#006d32", "#26a641", "#39d353"])
        if dark else
        ("#ffffff", "#d0d7de", "#1f2328", "#656d76", ["#ebedf0", "#9be9a8", "#40c463", "#30a14e", "#216e39"])
    )
    width, height = 880, 190
    cell, gap = 10, 3
    grid_x, grid_y = 56, 72

    parsed = [(datetime.fromisoformat(day["date"]).date(), int(day["contributionCount"])) for day in days]
    parsed.sort(key=lambda item: item[0])
    if not parsed:
        raise RuntimeError("Contribution calendar returned no days")
    cells = _heatmap_cells(parsed, levels, (cell, gap, grid_x, grid_y))

    labels = []
    for weekday, name in ((1, "Mon"), (3, "Wed"), (5, "Fri")):
        y = grid_y + weekday * (cell + gap) + 9
        labels.append(f'<text x="20" y="{y}" font-size="10" fill="{muted}">{name}</text>')

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">'
        f'<rect width="{width}" height="{height}" rx="10" fill="{bg}" stroke="{border}"/>'
        f'<style>text{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif}}</style>'
        f'<text x="20" y="32" font-size="18" font-weight="600" fill="{title}">Public contributions · last 365 days</text>'
        f'<text x="20" y="52" font-size="12" fill="{muted}">{total:,} contributions · {xml_escape(start_date)} → {xml_escape(end_date)} · GitHub contributionCalendar</text>'
        + "".join(labels)
        + "".join(cells)
        + "</svg>"
    )


def metric_asset_contents(snapshot: MetricsSnapshot) -> dict[str, str]:
    """Render the four existing cards/calendars from one verified snapshot."""
    snapshot.validated()
    result = {}
    for theme, dark in (("light", False), ("dark", True)):
        result[f"github-stats-{theme}.svg"] = stats_svg(snapshot.labels(), dark=dark)
        result[f"github-contributions-{theme}.svg"] = heatmap_svg(
            snapshot.contributions, snapshot.render_days(), snapshot.start, snapshot.end, dark=dark
        )
    return result


def generate_github_assets() -> None:
    """Read metrics once; both overview themes consume the same public snapshot."""
    repos, stars = owned_public_repo_stats()
    # Keep the raw displayed PR total separate from independent evidence.
    # Search indexing of generated refresh PRs can never itself qualify.
    managed = managed_refresh_evidence()
    prs = search_total(f"author:{USER} is:pr is:public")
    issues = search_total(f"author:{USER} is:issue is:public")
    snapshot = MetricsSnapshot.from_provider(repos, stars, prs, issues, contribution_calendar(), managed, outside_profile_pr_total())
    for path, content in metric_asset_contents(snapshot).items():
        write_text(ASSETS_DIR / path, content)
    (ASSETS_DIR / "github-metrics.json").write_bytes(snapshot.canonical_bytes())
    print(f"github metrics: repos={repos}, stars={stars}, public_prs={prs}, public_issues={issues}, "
          f"365d_contributions={snapshot.contributions}, managed_refreshes={snapshot.managed_refreshes}")


def _all_recent_entries_expired(entries: list[str], cutoff: date) -> bool:
    """A displayed UTC day proves expiry only if it entirely precedes the cutoff day."""
    for entry in entries:
        match = re.search(r" — (\d{4}-\d{2}-\d{2})$", entry)
        if match is None:
            return False
        try:
            if date.fromisoformat(match.group(1)) >= cutoff:
                return False
        except ValueError:
            return False
    return bool(entries)


def _github_notable_lines(lines: list[str]) -> list[str]:
    """Exclude the independent YouTrack lane from GitHub regression checks."""
    return [line for line in lines if not line.startswith("- **Issue · YouTrack · ")]


def _reject_empty_regression(readme: str, section: str, lines: list[str]) -> None:
    """Prevent unexpectedly empty GitHub data from deleting previously verified README entries."""
    empty = {"notable": EMPTY_NOTABLE, "contrib": EMPTY_RECENT}.get(section)
    if empty is None:
        return
    if section == "notable":
        # The independent YouTrack lane must not mask loss of GitHub evidence.
        lines = _github_notable_lines(lines) or [EMPTY_NOTABLE]
    if lines != [empty]:
        return
    start, end = SECTIONS[section]
    if start in readme and end in readme:
        prior = readme.split(start, 1)[1].split(end, 1)[0]
        entries = [line for line in prior.splitlines() if line.startswith("- ")]
        if section == "notable":
            entries = _github_notable_lines(entries)
        if entries and not (section == "contrib" and _all_recent_entries_expired(entries, _recent_cutoff().date())):
            raise RuntimeError(f"GitHub {section} unexpectedly empty; retain prior verified snapshot")


def main() -> int:
    """Collect managed sections and assets; leave the prior README unchanged on any verification error."""
    readme = README_PATH.read_text(encoding="utf-8")
    updated = readme
    failures: list[str] = []
    notable_keys: set[tuple[str, int]] = set()
    for section in ("writing", "notable", "contrib"):
        try:
            if section == "notable":
                lines, notable_keys = notable_external_contributions()
            elif section == "contrib":
                lines = external_contributions(excluded_keys=notable_keys)
            else:
                lines = latest_writing()
            _reject_empty_regression(readme, section, lines)
            updated = update_section(updated, section, lines)
            print(f"updated {section}: {len(lines)} item(s)")
        except Exception as exc:
            # Per-page validation is not the whole population contract:
            # later totals, duplicate identities and downstream verification
            # can invalidate a qualified anonymous result. The refresh can no
            # longer publish, so do not spend more anonymous search allowance
            # in the remaining diagnostic sections.
            if _public_issue_state.queries:
                _public_issue_state.failed = True
            failures.append(section)
            print(f"error: could not update {section}: {exc}", file=sys.stderr)

    if failures:
        # Keep the previously published README and do not commit a partial refresh.
        print(
            f"error: profile refresh incomplete ({', '.join(failures)}); README left unchanged",
            file=sys.stderr,
        )
        return 1

    try:
        generate_github_assets()
    except Exception as exc:
        # The workflow must not publish partially refreshed assets or README content.
        print(f"error: could not refresh GitHub metric assets: {exc}", file=sys.stderr)
        return 1

    if updated != readme:
        README_PATH.write_text(updated, encoding="utf-8")
        print("README updated")
    else:
        print("README already current")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
