# Triage Index Implementation Plan

> For agentic workers: Use task-by-task execution and test before claiming completion.

**Goal:** Build a portable read-only prototype of the unified triage index.
**Architecture:** Adapters yield normalized records; SQLite upserts upstream fields only and stores local state, relationships, and sync attempts. Correlation is deterministic and conservative.
**Tech stack:** Python 3.10+, sqlite3, urllib, argparse, unittest.
**Spec:** docs/superpowers/specs/2026-12-18-triage-index-design.md

## Constraints
Public upstream records only; no automatic merging, upstream writes, or credential persistence. Default 100 records per source scope, 30 days, 1 second delay; explicit bounds. Offline tests required.

## Review focus
- Repeated refresh preserves internal fields and IDs.
- GitHub PR numbers collide across repositories; never conflate.
- Errors and truncated/partial results never erase previous rows.
- Unresolved references survive until a target arrives; generic PR # numbers are not Bugzilla IDs.
- Private records excluded; local rejection persists across correlation.

## Tasks
1. Define normalized Item, SQLite storage and local operations in model.py/db.py. Tests: test_stable_upsert, test_repository_scope, test_transaction_rollback.
2. Implement bounded read adapters in sources.py and transport in http.py. Tests: native statuses, pagination, missing token, non-JSON, private record exclusion.
3. Implement correlate.py: validated explicit target references, declared duplicates, conservative title similarity, persisted review. Tests: unresolved references, same numbers across repos, rejection survives, no false association of GitHub # with Bugzilla.
4. Implement cli.py and __main__.py with init/list/sync/correlate/duplicates/relationships/assign/status/note/review/stats/demo; test CLI against fixture and failed sync.
5. Write README, package metadata, run offline tests and a CLI demonstration on a temporary SQLite database; archive verified source.

Each task: write tests, observe failure, implement, run passing tests; review entire prototype before delivery. No publication.
