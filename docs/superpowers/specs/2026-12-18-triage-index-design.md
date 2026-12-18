# Triage Index — prototype design
Approved by Rikka on 2026-12-18.

Intent: reduce FreeBSD Bugmeister's triage burden without changing contributors' upstream workflows or establishing a new canonical tracker.

Goals:
- Read-only Bugzilla, Differential (Conduit), and GitHub pull-request adapters.
- Stable local IDs for source records; native status, repository, upstream ID, title, URL, description, assignee, timestamps.
- Independent local status, assignee, notes; no sync overwrites them.
- Explicit references and upstream duplicate declarations, plus conservative possible-duplicate candidates. Never merge records automatically.
- CLI initialization, sync, listing/filtering, local assignment/status/notes, statistics, relationship review.
- SQLite and Python 3.10+ standard library; offline tests; no web UI or upstream writes.
- Public data only, bounded reads, optional credentials via environment, respecting rate limits/access restrictions.

Approaches: a canonical tracker policy would require consensus; a unified read-only index leaves all existing workflows intact. A web app would add hosting and authentication requirements prematurely. The selected approach is a local CLI with independent source adapters.

Builder decisions: begin with freebsd-src/ports/doc GitHub PRs; default bounded recent sync, retain unresolved reference targets, distinguish duplicate suggestions from confirmed upstream duplicate declarations. Store future-proof source scope separately from display repository. Review decisions are local and durable. Bugzilla comment fetching is opt-in to reduce load. No official deployment or publication.
