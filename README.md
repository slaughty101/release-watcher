# release-watcher

Zero-commit GitHub Actions watcher that runs every 30 minutes (`13,43 * * * *`) and opens a GitHub Issue **only** when a watched upstream source publishes a strictly newer release. When nothing has changed, it writes zero commits, zero artifacts, and zero alerts.

## Watched sources

| Source | Endpoint / Mechanism | Filter |
| --- | --- | --- |
| `tofatv/tofa` | GHCR OCI API (`ghcr.io/token` + `ghcr.io/v2/tofatv/tofa/tags/list`) | Clean semver tags (`^v?\d+\.\d+\.\d+(?:\.\d+)?$`) |
| `jellyfin/jellyfin` | GitHub `/releases/latest` | Latest stable release |
| `Sonarr/Sonarr` | GitHub `/releases?per_page=30` | Höchste Non-Draft-Version (inkl. v5-Prereleases) |
| `edde746/plezy` | GitHub `/releases/latest` | Latest stable release |
| `connorgallopo/Tracearr` | GitHub `/releases/latest` | Latest stable release |
| `scryer-media/scryer` | GitHub `/releases/latest` | Latest stable release |
| `scryer-media/weaver` | GitHub `/releases/latest` | Latest stable release |
| Linux Kernel (`mainline`, `stable`) | `https://www.kernel.org/releases.json` | `mainline` (including `-rc`) & `stable` branches |

## How zero-commit deduplication works

1. `baseline.json` holds the initial seeded versions from repository creation.
2. The workflow runs with `permissions: { contents: read, issues: write }` so it can never push commits.
3. On each run, [`watcher.py`](watcher.py) loads `baseline.json` and scans all `release-watcher`-labeled Issues (both open and closed) for embedded `<!-- release-watcher:{"source":...,"version":...} -->` markers.
4. An Issue (labeled `release-watcher` and assigned to the repository owner) is created **only** when an upstream release is unseen and strictly newer than previously tracked versions.
5. On scheduled runs, transient errors log a GitHub Actions warning without failing the run or firing duplicate issues. Manual `workflow_dispatch` runs pass `--strict` to surface any failures.

## Discord notifications (optional)

Set the repository secret `DISCORD_WEBHOOK_URL` to receive a direct Discord message whenever a new Issue is opened (no notifications are sent when all sources are up to date). You can verify the webhook without opening an Issue by triggering `workflow_dispatch` with `test_discord: true` or running:

```bash
DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/..." python3 watcher.py --test-discord
```

## Usage

```bash
# Run unit tests
python3 -m unittest discover -s tests -v

# Check upstream sources locally without opening issues
python3 watcher.py --dry-run --strict

# Refresh baseline.json locally
python3 watcher.py --init-baseline
```
