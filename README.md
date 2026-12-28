# triage-index (0.2.0)

An **unofficial, experimental, read-only** unified FreeBSD triage index for
Bugzilla, Differential (Phabricator/Phorge) and the GitHub pull requests for
`freebsd/freebsd-src`, `freebsd/freebsd-ports` and `freebsd/freebsd-doc`.

This is a local coordination tool, **not** a new official tracker. It neither
creates nor modifies upstream issues, pull requests, revisions or comments. It
does not automatically merge records. Each upstream submission retains its own
identity and native status; Bugmeister coordination state remains in SQLite.

## Quick start (FreeBSD/Linux/macOS)

Requirements: Python 3.10+ with its standard `sqlite3` module, and SQLite 3.24+
(the SQLite executable is optional). No external Python packages, no server.

From the extracted directory:

```sh
python3 -m unittest discover -s tests -v
./triage-index --help
./triage-index --db demo.sqlite demo
./triage-index --db demo.sqlite list
./triage-index --db demo.sqlite relationships
./triage-index --db demo.sqlite duplicates
./triage-index --db demo.sqlite stats
```

The demo is deliberately synthetic. Its source IDs and URLs are fabricated; never
use them as real issue references. The CLI refuses to live-sync a demo database.
Alternatively invoke `python3 -m triage_index` instead of `./triage-index`.

### Live data

Start with a small, approved sampling of public records. Keep the database local
and set restrictive permissions before using credentials or recording notes:

```sh
umask 077
./triage-index --db triage.sqlite init

# Begin with one GitHub repository (anonymous works for public repositories
# when the API permits it; an optional read-only token raises the rate limit).
./triage-index --db triage.sqlite sync --platform github \
    --repo freebsd/freebsd-ports --limit 20

# Other sources, after confirming you have approved API access:
./triage-index --db triage.sqlite sync --platform bugzilla --limit 20
./triage-index --db triage.sqlite sync --platform differential --limit 20

# All three platforms (GitHub: src, ports and doc).
./triage-index --db triage.sqlite sync --all --limit 100
```

By default, the sync examines at most 100 records per source scope, modified in
the last 30 days, and waits at least one second between requests. GitHub has
three source scopes, Bugzilla and Differential have one each. The date window and
record cap are independent: `--since 2026-11-01` expands the modification window;
`--all-history` removes the date cutoff (but not the record cap). Increase limits
only after agreement on an appropriate query rate. Query ordering depends on the
upstream API; Bugzilla's order is server-dependent. No persistent incremental
watermark exists yet. The default window is a sampling strategy, not an
exhaustive census or guarantee that all previously indexed items are refreshed.

**Authentication** (only supply tokens for platforms you are allowed to query):

| Environment variable | Purpose |
| --- | --- |
| `TRIAGE_GITHUB_TOKEN` (or `GITHUB_TOKEN`) | Optional token with pull-request read access for the three public FreeBSD repositories |
| `TRIAGE_BUGZILLA_API_KEY` | Optional Bugzilla API key if required/approved by Bugmeister |
| `TRIAGE_DIFFERENTIAL_TOKEN` | Required FreeBSD reviews.freebsd.org Conduit API token |
| `TRIAGE_INDEX_DB` | Default SQLite path; overridden by `--db` |

Export tokens in your own shell using a secure credential mechanism; avoid
putting secrets in shell history. Obtain a Conduit API token in the reviews
site's Settings -> Conduit API Tokens. The tool uses tokens only for the fixed
upstream HTTPS endpoints, never stores them in SQLite or prints them. It refuses
redirects and has no challenge-solving or rate-limit bypass logic.

FreeBSD Bugzilla may return an Anubis challenge or another access restriction to
automated API requests. If this happens, stop and ask Bugmeister for an approved
access mechanism. Do not work around the site's protections. A non-JSON response,
error, timeout or missing Conduit token is reported as a failed scope. Successful
scopes still commit; the combined command returns nonzero on any failed scope.

The default Bugzilla query uses titles, URL fields, see-also links and explicit
duplicate metadata. It intentionally does not retrieve every report's comments.
If approved, use `--bugzilla-comments` for public comment text (one additional
request per inspected public bug; test with a small limit):

```sh
./triage-index --db triage.sqlite sync --platform bugzilla \
    --bugzilla-comments --limit 10
```

The adapter filters out nonpublic or visibility-unknown upstream records and
private Bugzilla comments. However, this is a cache of **previously public**
information, not a guarantee of current visibility. A report, review, repository
or comment later made private may still be cached. Do not publish or share the
raw database; review and remove now-sensitive data locally if necessary. Local
notes and assignees are potentially sensitive too. Avoid using tokens with
broader permissions than needed.

### Reference-driven synchronization (v0.2)

After an initial live synchronization, resolve missing targets directly rather
than broadening the recent-record window. Preview the selected targets first:

```sh
./triage-index --db triage.sqlite sync --references --limit 50 --dry-run
./triage-index --db triage.sqlite sync --references --platform bugzilla --limit 10
./triage-index --db triage.sqlite sync --references --limit 50
./triage-index --db triage.sqlite references --unresolved
./triage-index --db triage.sqlite relationships
./triage-index --db triage.sqlite stats
```

- Selects **distinct** missing upstream identities, ordered by the number of
  distinct indexed records referencing them, with deterministic tie-breaking.
- `--limit` is a global target budget in reference mode, not a per-source
  budget. `--platform` and `--repo` can narrow eligible targets. The original
  date cutoff does not apply to exact-ID fetches; older reports are valuable.
  Explicit `--since` or `--all-history` with `--references` is rejected.
- Batches up to 20 IDs per request for Bugzilla and Differential. GitHub
  retrieves one PR per request, only from the three configured public
  FreeBSD repositories. Keeps the existing request delay and authentication
  rules. Optional `--bugzilla-comments` adds per-bug requests.
- Reuses the existing public-only filters and validates that returned IDs
  were actually requested. No matching public item does not imply deletion
  or closure. Unavailable targets are deferred for 24 hours; their latest
  attempt result is retained in the database.
- An upstream error stops further requests to that platform for this run;
  other platforms may still succeed. Correct the error before rerunning.
  Partial successes are committed batch-by-batch, and the command exits
  nonzero on any upstream error.
- Processes only a fixed initial snapshot. Newly extracted references appear
  after correlation but are **not** followed recursively in the same run.
  A dry run performs no upstream requests and records no lookup attempts.

Existing v0.1 databases are supported in place. The new `reference_fetches`
table is created additively without dropping existing records or changing their
IDs, coordination state or review decisions. Back up your local database
before upgrading. `references --unresolved --json` includes the latest exact
lookup result and cooldown timestamp.

### Triage workflow

```sh
./triage-index list --internal-status untriaged
./triage-index list --platform bugzilla --search "net/"
./triage-index show 1
./triage-index assign 1 GenericRikka
./triage-index status 1 in-progress
./triage-index note 1 "Testing revised patch against ports HEAD"
./triage-index list --assignee GenericRikka
./triage-index status 1 needs-review

./triage-index relationships
./triage-index duplicates
./triage-index references --unresolved
./triage-index review 1 confirm       # RELATIONSHIP ID, not item ID
./triage-index review 2 reject
./triage-index review 2 reset
./triage-index relationships --include-rejected --include-inactive
./triage-index correlate             # also runs automatically after sync
./triage-index stats
./triage-index stats --json
```

The local statuses are `untriaged`, `needs-review`, `in-progress`, `stale`,
`blocked`, and `done`. Assignee and status are deliberately independent. To
clear the local assignee use an empty string. Notes are timestamped and appended
by default (`--replace` intentionally replaces the whole note field). Most read
commands support `--json` for scripting. Use `--db PATH` before the command to
select the database.

## Database

`items` stores internal stable IDs, platform, source scope, original platform
ID, repository/product, title, URL, native status and resolution, description,
upstream assignee, created/modified/synchronized timestamps, explicit upstream
links and duplicate metadata, local status/assignee/notes, local update timestamp.

Identity is unique on `(platform, scope, platform_id)`. GitHub PR #42 in src
is not PR #42 in ports. Differential's numeric ID is stored without the D
prefix internally; URLs retain it. Upstream statuses are preserved as returned
(Bugzilla and Differential) except that GitHub `merged_at` distinguishes merged
from closed-unmerged PRs. Differential has an author and reviewers rather than
a single assignee; the upstream assignee field is left empty for that source at
this stage. The repository is a PHID until a later repository lookup is added.

`item_references` holds extracted references even when the target has not been
indexed. `relationships` connects two indexed stable IDs and stores type,
confidence/evidence, review decision, active flag and timestamps. `sync_runs`
records snapshot successes and errors. `reference_fetches` records the latest
exact lookup outcome, retry timestamp, and attempt count per distinct target.
`settings` marks synthetic databases.

A scope is buffered and committed atomically only after the bounded fetch
completes. Upserts update upstream fields but never local fields. Absence from a
bounded response does not imply closure, deletion or a visibility change. The
database is not pruned from absence. Previously fetched Bugzilla comment text
is retained during metadata-only refreshes; use comment refresh when needed.
The database is suitable for local use, not yet as a multi-user coordination
service. Coordinate a single writer for sync/correlation jobs.

With the SQLite command-line tool:

```sql
SELECT id, platform, scope, platform_id, title, status,
       internal_status, internal_assignee
FROM items
WHERE internal_status = 'needs-review';

SELECT platform, status, count(*)
FROM items GROUP BY platform, status;

SELECT * FROM sync_runs ORDER BY id DESC LIMIT 10;
```

The statistics represent only indexed records, **not** official project totals.

## Correlation policy

1. Recognize fully qualified FreeBSD Bugzilla, Differential and GitHub PR URLs,
   FreeBSD-style `PR: 123456` and `Differential Revision: D12345` metadata, and
   explicit same-repository GitHub references in descriptions and titles
   (e.g. `Fixes #42`).
2. Preserve native Bugzilla `dupe_of` as a declared duplicate relationship.
3. Suggest a potential duplicate across platforms for an exact normalized
   non-generic title or similar title tokens with the same leading ports path.
   Very large candidate buckets are skipped for tractability.
4. Save evidence, score, and manual confirm/reject/reset decisions. A score
   is a heuristic, not a calibrated probability. A cross-link is **not**
   itself proof of duplication. Inactive relationships remain available for
   audit when their evidence disappears; reactivation retains the review
   decision.

This first pass does not fetch GitHub review comments or Differential
transactions, inspect patch content, detect semantic duplicates, infer
dependencies or automatically merge identities. It deliberately favors
precision over recall; the title heuristic will still produce both false
positives and false negatives.

## Source and validation

- `triage_index/model.py`: normalized source records
- `triage_index/db.py`: SQLite schema, transactions and local workflow state
- `triage_index/http.py`: conservative JSON transport
- `triage_index/sources.py`: public upstream adapters
- `triage_index/correlate.py`: reference extraction and heuristic candidates
- `triage_index/reference_sync.py`: bounded, deduplicated exact-reference discovery and fetch
- `triage_index/cli.py`: all CLI operations
- `tests/`: network-free unit and integration tests
- `docs/superpowers/`: approved design and implementation plan

API references:

- https://bugzilla.readthedocs.io/en/5.0.4/api/core/v1/bug.html
- https://reviews.freebsd.org/conduit/method/differential.revision.search/
- https://docs.github.com/en/rest/pulls/pulls#list-pull-requests

The original v0.1 recent-record adapters were verified by the project's
contributor against all three live platforms on 2026-12-18 (357 indexed records).
The new v0.2 exact-ID requests and batching have been verified with synthetic
API responses only; live verification is still pending. Start with a low record
cap, inspect the resulting records, and report discrepancies before considering
regular synchronization or deployment. This prototype is not an official
FreeBSD service.
Both traditional and AI-assisted contributions are welcome,
provided contributors take responsibility for the correctness,
maintainability and testing of their changes.
