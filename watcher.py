#!/usr/bin/env python3
"""Zero-commit GitHub Actions release watcher.

Checks GHCR OCI tags, GitHub releases, and kernel.org releases.json,
opening a GitHub Issue only when a strictly newer upstream version is found
that has not already been recorded in baseline.json or prior issue markers.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

ISSUE_LABEL = "release-watcher"
USER_AGENT = "release-watcher/1.0"
DISCORD_USER_AGENT = "DiscordBot (https://github.com/slaughty101/release-watcher, 1.0)"
TOFA_PACKAGE_URL = (
    "https://github.com/orgs/tofatv/packages/container/tofa/versions"
    "?filters%5Bversion_type%5D=tagged"
)
KERNEL_RELEASES_URL = "https://www.kernel.org/releases.json"

MARKER_RE = re.compile(r"<!--\s*release-watcher:(\{.*?\})\s*-->")
VersionKey = tuple[tuple[int, ...], int, tuple[int, ...]]

PRERELEASE_STAGE_RANK: dict[str, int] = {
    "a": 0,
    "alpha": 0,
    "b": 1,
    "beta": 1,
    "pre": 2,
    "preview": 2,
    "rc": 3,
}
FINAL_STAGE_RANK = 4

VERSION_RE = re.compile(
    r"^(?:[a-zA-Z][a-zA-Z0-9_-]*?-)?v?(\d+(?:\.\d+)*)"
    r"(?:-(alpha|a|beta|b|preview|pre|rc)(?:[._-]?(\d+(?:\.\d+)*))?)?$",
    re.IGNORECASE,
)
TOFA_TAG_RE = re.compile(r"^v?(\d+\.\d+\.\d+(?:\.\d+)?)$")
NEXT_LINK_RE = re.compile(r'<([^>]+)>\s*;\s*([^,]*)')
DISCORD_WEBHOOK_URL_RE = re.compile(
    r"(https?://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/)[^?\s]+"
)

GITHUB_SOURCES: list[tuple[str, str, str, bool]] = [
    ("jellyfin", "Jellyfin", "jellyfin/jellyfin", False),
    ("sonarr", "Sonarr", "Sonarr/Sonarr", True),
    ("plezy", "Plezy", "edde746/plezy", True),
    ("tracearr", "Tracearr", "connorgallopo/Tracearr", False),
]

RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


def redact_url(url: str) -> str:
    """Mask sensitive Discord webhook tokens before logging URLs."""
    return DISCORD_WEBHOOK_URL_RE.sub(r"\1***", url)


class HttpStatusError(RuntimeError):
    """Raised when an HTTP request fails with a non-2xx status code."""

    def __init__(self, status: int, url: str, body: str = "") -> None:
        self.status = status
        self.url = redact_url(url)
        self.body = body
        detail = f"HTTP {status} for {self.url}"
        if body:
            detail = f"{detail}: {body[:300]}"
        super().__init__(detail)


def parse_version(raw: str) -> VersionKey | None:
    """Parse a release/tag string into a comparable version tuple.

    Trailing zero components are stripped so e.g. ``2.26.0`` and ``2.26``
    compare identically. Pre-release stages sort in order
    ``alpha < beta < pre/preview < rc < final`` (e.g.
    ``3.0.0-beta.6 < 3.0.0-beta.7 < 3.0.0-rc.1 < 3.0.0`` and
    ``7.4-rc5 < 7.4-rc6 < 7.4``).
    """
    match = VERSION_RE.match(raw.strip())
    if not match:
        return None
    nums = [int(part) for part in match.group(1).split(".")]
    while len(nums) > 1 and nums[-1] == 0:
        nums.pop()
    stage_raw = match.group(2)
    if stage_raw is not None:
        stage_rank = PRERELEASE_STAGE_RANK[stage_raw.lower()]
        pre_num_str = match.group(3)
        if pre_num_str:
            pre_nums = [int(part) for part in pre_num_str.split(".")]
            while len(pre_nums) > 1 and pre_nums[-1] == 0:
                pre_nums.pop()
        else:
            pre_nums = [0]
        return (tuple(nums), stage_rank, tuple(pre_nums))
    return (tuple(nums), FINAL_STAGE_RANK, (0,))


def is_newer(candidate: str, seen: set[str]) -> bool:
    """Return True if candidate is unseen and strictly newer than seen versions."""
    if candidate in seen:
        return False
    if not seen:
        return True
    cand_key = parse_version(candidate)
    if cand_key is None:
        return True
    seen_keys = [k for k in (parse_version(v) for v in seen) if k is not None]
    if not seen_keys:
        return True
    return cand_key > max(seen_keys)


def _version_series(parsed_key: VersionKey) -> tuple[int, int]:
    """Return the (major, minor) branch series for a parsed version key."""
    nums = parsed_key[0]
    return (nums[0], nums[1] if len(nums) > 1 else 0)


def is_newer_kernel_stable(candidate: str, seen: set[str]) -> bool:
    """Determine whether a kernel stable version is newer than seen stable branches.

    Supports overlapping active stable branches (e.g. ``7.4.1`` and ``7.3.10``
    both marked ``stable`` during a kernel transition window) while ignoring
    older series.
    """
    if candidate in seen:
        return False
    if not seen:
        return True
    cand_key = parse_version(candidate)
    if cand_key is None:
        return True

    seen_by_series: dict[tuple[int, int], list[VersionKey]] = {}
    for item in seen:
        key = parse_version(item)
        if key is None:
            continue
        series = _version_series(key)
        seen_by_series.setdefault(series, []).append(key)

    if not seen_by_series:
        return True

    cand_series = _version_series(cand_key)
    if cand_series in seen_by_series:
        return cand_key > max(seen_by_series[cand_series])
    return cand_series > max(seen_by_series.keys())


def http_request(
    url: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    retries: int = 3,
    timeout: int = 20,
) -> tuple[int, dict[str, str], bytes]:
    """Perform an HTTP request with retries on transient errors."""
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)

    data: bytes | None = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")

    last_error: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, resp_headers, resp.read()
        except urllib.error.HTTPError as exc:
            body_text = ""
            try:
                body_text = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            if exc.code in RETRYABLE_STATUS_CODES and attempt < retries - 1:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                delay = 1.5 * (2**attempt)
                if retry_after:
                    try:
                        delay = min(max(float(retry_after), delay), 30.0)
                    except ValueError:
                        pass
                time.sleep(delay)
                last_error = HttpStatusError(exc.code, url, body_text)
                continue
            raise HttpStatusError(exc.code, url, body_text) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt < retries - 1:
                time.sleep(1.5 * (2**attempt))
                continue
            safe_url = redact_url(url)
            raise RuntimeError(
                f"Request failed for {safe_url}: {redact_url(str(exc))}"
            ) from exc

    raise RuntimeError(f"Request failed for {redact_url(url)}: {last_error}")


def parse_next_link(link_header: str | None, base_url: str) -> str | None:
    """Extract the RFC 5988 rel='next' URL from a Link response header."""
    if not link_header:
        return None
    for match in NEXT_LINK_RE.finditer(link_header):
        target = match.group(1).strip()
        params = match.group(2)
        if re.search(r'(?:^|;)\s*rel\s*=\s*"?[^"]*\bnext\b', params, re.IGNORECASE):
            return urllib.parse.urljoin(base_url, target)
    return None


def fetch_tofa_latest() -> dict[str, Any]:
    """Fetch the latest stable semver tag for tofatv/tofa via the GHCR OCI API."""
    _, _, token_bytes = http_request(
        "https://ghcr.io/token?service=ghcr.io&scope=repository:tofatv/tofa:pull"
    )
    token = json.loads(token_bytes.decode("utf-8"))["token"]

    all_tags: list[str] = []
    next_url: str | None = "https://ghcr.io/v2/tofatv/tofa/tags/list?n=1000"
    visited: set[str] = set()
    while next_url and next_url not in visited:
        visited.add(next_url)
        _, hdrs, body = http_request(
            next_url,
            headers={"Authorization": f"Bearer {token}"},
        )
        payload = json.loads(body.decode("utf-8"))
        tags = payload.get("tags") or []
        all_tags.extend(tags)
        next_url = parse_next_link(hdrs.get("link"), next_url)

    stable_candidates: list[tuple[VersionKey, str]] = []
    for tag in all_tags:
        if not TOFA_TAG_RE.match(tag):
            continue
        parsed = parse_version(tag)
        if parsed is not None:
            stable_candidates.append((parsed, tag))

    if not stable_candidates:
        raise RuntimeError(
            f"No stable semver tags found for tofatv/tofa (saw {len(all_tags)} tags)"
        )

    _, best_tag = max(stable_candidates, key=lambda item: item[0])
    return {
        "source": "tofa",
        "display_name": "tofatv/tofa (GHCR)",
        "version": best_tag,
        "url": TOFA_PACKAGE_URL,
        "ghcr_token": token,
    }


def fetch_tofa_digest(tag: str, token: str) -> str | None:
    """Best-effort lookup of the OCI manifest digest for a GHCR tofa tag."""
    accept = ", ".join(
        [
            "application/vnd.oci.image.index.v1+json",
            "application/vnd.oci.image.manifest.v1+json",
            "application/vnd.docker.distribution.manifest.list.v2+json",
            "application/vnd.docker.distribution.manifest.v2+json",
        ]
    )
    try:
        _, hdrs, _ = http_request(
            f"https://ghcr.io/v2/tofatv/tofa/manifests/{urllib.parse.quote(tag, safe='')}",
            headers={"Authorization": f"Bearer {token}", "Accept": accept},
        )
        return hdrs.get("docker-content-digest")
    except Exception:
        return None


def _fetch_github_json(url: str, github_token: str | None) -> Any:
    """Fetch JSON from GitHub API, falling back to unauthenticated request on 401/403."""
    base_headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    try:
        headers = dict(base_headers)
        if github_token:
            headers["Authorization"] = f"Bearer {github_token}"
        _, _, body = http_request(url, headers=headers)
    except HttpStatusError as exc:
        if github_token and exc.status in (401, 403):
            _, _, body = http_request(url, headers=base_headers)
        else:
            raise
    return json.loads(body.decode("utf-8"))


def fetch_github_release(
    source_id: str,
    display_name: str,
    repo: str,
    github_token: str | None,
    *,
    include_prereleases: bool = False,
) -> dict[str, Any]:
    """Fetch the latest non-draft GitHub release (optionally including prereleases)."""
    if include_prereleases:
        url = f"https://api.github.com/repos/{repo}/releases?per_page=30"
        releases = _fetch_github_json(url, github_token)
        if not isinstance(releases, list):
            raise RuntimeError(f"Unexpected releases payload for {repo}")

        best_key: VersionKey | None = None
        best_release: dict[str, Any] | None = None
        best_tag = ""
        for rel in releases:
            if not isinstance(rel, dict) or rel.get("draft"):
                continue
            tag = (rel.get("tag_name") or "").strip()
            if not tag:
                continue
            parsed = parse_version(tag)
            if parsed is None:
                continue
            if best_key is None or parsed > best_key:
                best_key = parsed
                best_release = rel
                best_tag = tag

        if best_release is None:
            raise RuntimeError(f"No valid release payload found for {repo}")
        release = best_release
        tag_name = best_tag
    else:
        url = f"https://api.github.com/repos/{repo}/releases/latest"
        release = _fetch_github_json(url, github_token)
        if not isinstance(release, dict):
            raise RuntimeError(f"Unexpected latest release payload for {repo}")
        tag_name = (release.get("tag_name") or "").strip()
        if not tag_name or release.get("draft") or release.get("prerelease"):
            raise RuntimeError(f"Invalid latest release payload for {repo}: {tag_name!r}")

    return {
        "source": source_id,
        "display_name": display_name,
        "version": tag_name,
        "url": release.get("html_url") or f"https://github.com/{repo}/releases",
        "published_at": release.get("published_at"),
        "notes": release.get("body") or "",
    }


def fetch_kernel_releases() -> list[dict[str, Any]]:
    """Fetch mainline and stable kernel releases from kernel.org/releases.json."""
    _, _, body = http_request(KERNEL_RELEASES_URL)
    payload = json.loads(body.decode("utf-8"))
    releases = payload.get("releases") or []

    results: list[dict[str, Any]] = []
    has_mainline = False
    has_stable = False

    for rel in releases:
        moniker = rel.get("moniker")
        if moniker not in ("mainline", "stable"):
            continue
        version = (rel.get("version") or "").strip()
        if not version:
            continue

        released = rel.get("released") or {}
        patch = rel.get("patch") or {}
        if moniker == "mainline":
            has_mainline = True
            source_id = "kernel-mainline"
            display_name = "Linux Kernel (mainline)"
        else:
            has_stable = True
            source_id = "kernel-stable"
            display_name = "Linux Kernel (stable)"

        results.append(
            {
                "source": source_id,
                "display_name": display_name,
                "version": version,
                "url": KERNEL_RELEASES_URL,
                "published_at": released.get("isodate"),
                "tarball_url": rel.get("source"),
                "patch_url": patch.get("full"),
                "git_url": rel.get("git"),
                "iseol": bool(rel.get("iseol", False)),
            }
        )

    if not has_mainline or not has_stable:
        raise RuntimeError(
            f"kernel.org releases.json missing expected branches "
            f"(mainline={has_mainline}, stable={has_stable})"
        )
    return results


def fetch_issue_ledger(api_repo: str, github_token: str) -> dict[str, set[str]]:
    """Load all previously notified (source, version) pairs from GitHub Issues."""
    ledger: dict[str, set[str]] = {}
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {github_token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    label_q = urllib.parse.quote(ISSUE_LABEL, safe="")
    next_url: str | None = (
        f"https://api.github.com/repos/{api_repo}/issues"
        f"?state=all&labels={label_q}&per_page=100"
    )
    visited: set[str] = set()

    while next_url and next_url not in visited:
        visited.add(next_url)
        _, resp_headers, raw = http_request(next_url, headers=headers)
        items = json.loads(raw.decode("utf-8"))
        for issue in items:
            if "pull_request" in issue:
                continue
            body = issue.get("body") or ""
            for match in MARKER_RE.finditer(body):
                try:
                    marker = json.loads(match.group(1))
                except json.JSONDecodeError:
                    continue
                src = marker.get("source")
                ver = marker.get("version")
                if isinstance(src, str) and isinstance(ver, str) and src and ver:
                    ledger.setdefault(src, set()).add(ver)
        next_url = parse_next_link(resp_headers.get("link"), next_url)

    return ledger


def _ensure_label(api_repo: str, github_token: str) -> None:
    """Best-effort ensure the release-watcher issue label exists in the repo."""
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {github_token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    encoded_label = urllib.parse.quote(ISSUE_LABEL, safe="")
    try:
        http_request(
            f"https://api.github.com/repos/{api_repo}/labels/{encoded_label}",
            headers=headers,
        )
        return
    except HttpStatusError as exc:
        if exc.status != 404:
            return
    try:
        http_request(
            f"https://api.github.com/repos/{api_repo}/labels",
            method="POST",
            headers=headers,
            json_body={
                "name": ISSUE_LABEL,
                "color": "0e8a16",
                "description": "Automated software release update notification",
            },
        )
    except Exception:
        pass


def _latest_seen_label(prev_versions: set[str]) -> str:
    """Format the highest previously seen version for display in an issue body."""
    if not prev_versions:
        return "none"
    parsed = [(parse_version(v), v) for v in prev_versions]
    valid = [(k, v) for k, v in parsed if k is not None]
    if valid:
        return max(valid, key=lambda item: item[0])[1]
    return sorted(prev_versions)[-1]


def format_issue_payload(
    candidate: dict[str, Any], prev_versions: set[str]
) -> tuple[str, str]:
    """Build the GitHub Issue title and Markdown body with machine-readable marker."""
    source = candidate["source"]
    display_name = candidate["display_name"]
    version = candidate["version"]
    prev_label = _latest_seen_label(prev_versions)

    title = f"[{display_name}] New release: {version}"

    lines = [
        f"## {display_name} update available",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| **Source** | `{source}` |",
        f"| **New version** | `{version}` |",
        f"| **Previous tracked** | `{prev_label}` |",
    ]
    if candidate.get("published_at"):
        lines.append(f"| **Published** | `{candidate['published_at']}` |")
    lines.append(f"| **Link** | {candidate['url']} |")

    if source == "tofa":
        lines.extend(
            [
                "",
                "### Container pull",
                "```bash",
                f"docker pull ghcr.io/tofatv/tofa:{version}",
                "```",
            ]
        )
        digest = candidate.get("digest")
        if not digest and candidate.get("ghcr_token"):
            digest = fetch_tofa_digest(version, candidate["ghcr_token"])
        if digest:
            lines.append(f"- **Manifest digest:** `{digest}`")

    if source.startswith("kernel-"):
        extras = []
        if candidate.get("tarball_url"):
            extras.append(f"- **Tarball:** {candidate['tarball_url']}")
        if candidate.get("patch_url"):
            extras.append(f"- **Full patch:** {candidate['patch_url']}")
        if candidate.get("git_url"):
            extras.append(f"- **Git tree:** {candidate['git_url']}")
        if extras:
            lines.extend(["", "### Kernel artifacts", *extras])

    notes = (candidate.get("notes") or "").strip()
    if notes:
        max_len = 1500
        truncated = notes[:max_len]
        if len(notes) > max_len:
            truncated = truncated.rstrip() + "\n\n... (truncated)"
        lines.extend(["", "### Release notes", "", truncated])

    marker = json.dumps(
        {"source": source, "version": version},
        separators=(",", ":"),
        sort_keys=True,
    )
    lines.extend(["", f"<!-- release-watcher:{marker} -->"])
    return title, "\n".join(lines)


def open_issue(
    api_repo: str,
    github_token: str,
    owner: str | None,
    candidate: dict[str, Any],
    prev_versions: set[str],
) -> str:
    """Create a GitHub Issue for an upstream release update."""
    _ensure_label(api_repo, github_token)
    title, body = format_issue_payload(candidate, prev_versions)
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {github_token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    url = f"https://api.github.com/repos/{api_repo}/issues"
    payload: dict[str, Any] = {
        "title": title,
        "body": body,
        "labels": [ISSUE_LABEL],
    }
    if owner:
        payload["assignees"] = [owner]

    try:
        _, _, resp_bytes = http_request(url, method="POST", headers=headers, json_body=payload)
    except HttpStatusError as exc:
        if "assignees" in payload and exc.status == 422:
            payload.pop("assignees", None)
            _, _, resp_bytes = http_request(
                url, method="POST", headers=headers, json_body=payload
            )
        else:
            raise

    created = json.loads(resp_bytes.decode("utf-8"))
    return created["html_url"]


def format_discord_payload(
    candidate: dict[str, Any], prev_versions: set[str], issue_url: str
) -> dict[str, Any]:
    """Build a Discord webhook JSON payload for an upstream release update."""
    source = candidate["source"]
    display_name = candidate["display_name"]
    version = candidate["version"]
    prev_label = _latest_seen_label(prev_versions)

    fields: list[dict[str, Any]] = [
        {"name": "Quelle", "value": f"`{source}`", "inline": True},
        {"name": "Neue Version", "value": f"`{version}`", "inline": True},
        {"name": "Bisherige Version", "value": f"`{prev_label}`", "inline": True},
    ]
    if candidate.get("published_at"):
        fields.append(
            {
                "name": "Veröffentlicht",
                "value": f"`{candidate['published_at']}`",
                "inline": True,
            }
        )
    fields.append(
        {
            "name": "Links",
            "value": f"[GitHub Issue]({issue_url}) • [Upstream Release]({candidate['url']})",
            "inline": False,
        }
    )
    if source == "tofa":
        fields.append(
            {
                "name": "Container Pull",
                "value": f"`docker pull ghcr.io/tofatv/tofa:{version}`",
                "inline": False,
            }
        )

    embed: dict[str, Any] = {
        "title": f"{display_name} — {version}",
        "url": issue_url,
        "color": 0x0E8A16,
        "fields": fields,
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "footer": {"text": "slaughty101/release-watcher"},
    }

    notes = (candidate.get("notes") or "").strip()
    if notes:
        if len(notes) > 600:
            notes = notes[:597].rstrip() + "..."
        embed["description"] = notes

    return {
        "username": "Release Watcher",
        "content": f"🔔 **Update verfügbar:** **{display_name}** `{version}`",
        "embeds": [embed],
    }


def send_discord_notification(webhook_url: str, payload: dict[str, Any]) -> None:
    """Send a JSON notification payload to a Discord webhook."""
    http_request(
        webhook_url,
        method="POST",
        headers={"User-Agent": DISCORD_USER_AGENT},
        json_body=payload,
    )


def send_discord_test(webhook_url: str | None) -> int:
    """Send a connectivity test message to the configured Discord webhook."""
    if not webhook_url:
        print("ERROR: DISCORD_WEBHOOK_URL is not set", file=sys.stderr)
        return 1

    payload = {
        "username": "Release Watcher",
        "content": "✅ **Release Watcher Test** — Discord-Webhook ist erfolgreich verbunden.",
        "embeds": [
            {
                "title": "slaughty101/release-watcher",
                "url": "https://github.com/slaughty101/release-watcher",
                "description": (
                    "Dieser Kanal erhält ab sofort Benachrichtigungen, "
                    "sobald ein überwachtes Upstream-Release erscheint."
                ),
                "color": 0x0E8A16,
                "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "footer": {"text": "slaughty101/release-watcher"},
            }
        ],
    }
    send_discord_notification(webhook_url, payload)
    print("Sent test notification to Discord webhook.")
    return 0


def load_baseline(path: Path) -> dict[str, set[str]]:
    """Load seeded baseline versions from baseline.json."""
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    versions = raw.get("versions") if isinstance(raw, dict) else {}
    if not isinstance(versions, dict):
        return {}

    result: dict[str, set[str]] = {}
    for source_id, value in versions.items():
        if isinstance(value, str) and value:
            result[source_id] = {value}
        elif isinstance(value, list):
            result[source_id] = {str(v) for v in value if v}
    return result


def collect_all_candidates(
    github_token: str | None,
    strict: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Collect current latest release candidates across all watched sources."""
    candidates: list[dict[str, Any]] = []
    errors: list[str] = []

    def _record_error(source_label: str, exc: Exception) -> None:
        msg = f"{source_label}: {exc}"
        errors.append(msg)
        if not strict:
            print(f"::warning::{msg}", file=sys.stderr)

    try:
        candidates.append(fetch_tofa_latest())
    except Exception as exc:
        _record_error("tofa (GHCR)", exc)

    for source_id, display_name, repo, include_prereleases in GITHUB_SOURCES:
        try:
            candidates.append(
                fetch_github_release(
                    source_id,
                    display_name,
                    repo,
                    github_token,
                    include_prereleases=include_prereleases,
                )
            )
        except Exception as exc:
            _record_error(f"{source_id} ({repo})", exc)

    try:
        candidates.extend(fetch_kernel_releases())
    except Exception as exc:
        _record_error("kernel.org", exc)

    return candidates, errors


def init_baseline(baseline_path: Path, github_token: str | None) -> int:
    """Query all live sources and write baseline.json."""
    candidates, errors = collect_all_candidates(github_token, strict=True)
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    grouped: dict[str, list[str]] = {}
    for cand in candidates:
        grouped.setdefault(cand["source"], []).append(cand["version"])

    versions_out: dict[str, str | list[str]] = {}
    for src, vers in grouped.items():
        unique = list(dict.fromkeys(vers))
        versions_out[src] = unique[0] if len(unique) == 1 else unique

    payload = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "versions": versions_out,
    }
    baseline_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {baseline_path} with {len(versions_out)} sources:")
    for src, val in versions_out.items():
        print(f"  {src}: {val}")
    return 0


def run_watch(
    baseline_path: Path,
    dry_run: bool,
    strict: bool,
) -> int:
    """Check all watched sources and open GitHub Issues for unseen newer releases."""
    github_token = os.environ.get("GITHUB_TOKEN") or None
    api_repo = os.environ.get("GITHUB_REPOSITORY") or None
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER") or None
    discord_webhook_url = (os.environ.get("DISCORD_WEBHOOK_URL") or "").strip() or None

    seen_by_source = load_baseline(baseline_path)

    if api_repo and github_token:
        try:
            ledger = fetch_issue_ledger(api_repo, github_token)
            for src, vers in ledger.items():
                seen_by_source.setdefault(src, set()).update(vers)
        except Exception as exc:
            msg = f"Failed to read GitHub Issue ledger for {api_repo}: {exc}"
            if strict:
                print(f"ERROR: {msg}", file=sys.stderr)
                return 1
            print(f"::warning::{msg}; aborting safely without opening issues", file=sys.stderr)
            return 0
    elif not dry_run:
        msg = "GITHUB_REPOSITORY and GITHUB_TOKEN are required unless --dry-run is set"
        if strict:
            print(f"ERROR: {msg}", file=sys.stderr)
            return 1
        print(f"::warning::{msg}", file=sys.stderr)
        return 0

    candidates, errors = collect_all_candidates(github_token, strict=strict)

    updates_found = 0
    for cand in candidates:
        src = cand["source"]
        ver = cand["version"]
        seen = seen_by_source.get(src, set())
        newer = (
            is_newer_kernel_stable(ver, seen)
            if src == "kernel-stable"
            else is_newer(ver, seen)
        )
        if not newer:
            print(f"[up-to-date] {src}: {ver}")
            continue

        updates_found += 1
        if dry_run:
            if src == "tofa" and cand.get("ghcr_token"):
                cand["digest"] = fetch_tofa_digest(ver, cand["ghcr_token"])
            print(f"[dry-run update] {src}: {ver} (seen={sorted(seen)})")
            seen_by_source.setdefault(src, set()).add(ver)
            continue

        try:
            assert api_repo and github_token
            prev_seen = set(seen)
            issue_url = open_issue(api_repo, github_token, owner, cand, prev_seen)
            print(f"[issue opened] {src}: {ver} -> {issue_url}")
            seen_by_source.setdefault(src, set()).add(ver)
        except Exception as exc:
            msg = f"Failed to open issue for {src} {ver}: {exc}"
            errors.append(msg)
            if strict:
                print(f"ERROR: {msg}", file=sys.stderr)
            else:
                print(f"::warning::{msg}", file=sys.stderr)
            continue

        if discord_webhook_url:
            try:
                send_discord_notification(
                    discord_webhook_url,
                    format_discord_payload(cand, prev_seen, issue_url),
                )
                print(f"[discord notified] {src}: {ver}")
            except Exception as exc:
                msg = f"Failed to send Discord notification for {src} {ver}: {exc}"
                errors.append(msg)
                if strict:
                    print(f"ERROR: {msg}", file=sys.stderr)
                else:
                    print(f"::warning::{msg}", file=sys.stderr)

    print(f"Summary: checked {len(candidates)} entries, {updates_found} updates found")
    if strict and errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1
    return 0


def parse_bool_env(name: str) -> bool:
    """Interpret common truthy environment variable strings."""
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = argparse.ArgumentParser(
        description="Check upstream releases and open GitHub Issues on new updates."
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=Path("baseline.json"),
        help="Path to baseline.json (default: baseline.json)",
    )
    parser.add_argument(
        "--init-baseline",
        action="store_true",
        help="Populate baseline.json from current upstream releases and exit.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check sources without opening any GitHub Issues.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero if any upstream source or GitHub API request fails.",
    )
    parser.add_argument(
        "--test-discord",
        action="store_true",
        help="Send a test notification to DISCORD_WEBHOOK_URL and exit.",
    )

    args = parser.parse_args(argv)
    if args.test_discord or parse_bool_env("TEST_DISCORD"):
        webhook_url = (os.environ.get("DISCORD_WEBHOOK_URL") or "").strip() or None
        return send_discord_test(webhook_url)

    if args.init_baseline:
        return init_baseline(args.baseline, os.environ.get("GITHUB_TOKEN") or None)

    dry_run = args.dry_run or parse_bool_env("DRY_RUN")
    return run_watch(args.baseline, dry_run=dry_run, strict=args.strict)


if __name__ == "__main__":
    raise SystemExit(main())
