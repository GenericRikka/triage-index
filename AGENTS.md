# AGENTS.md

## Project goals

triage-index is a lightweight, unofficial FreeBSD triage
coordination tool that aggregates public records from
Bugzilla, Differential and GitHub.

It is not a replacement for existing upstream issue trackers.

## Contributions

AI-assisted contributions are welcome. Contributors are
responsible for understanding, reviewing, testing and
maintaining the code they submit, regardless of how it
was produced.

## Development guidelines

- Prefer Python standard-library solutions.
- Keep external dependencies to a minimum.
- Follow existing architectural conventions.
- Keep changes focused and maintainable.
- Document changes to CLI behavior and database schemas.
- Preserve compatibility with existing databases whenever
  possible.

## Upstream interactions

- All upstream operations must remain read-only.
- Respect rate limits and access restrictions.
- Never bypass anti-crawler protections.
- Index public records only.
- Never store or log API credentials.
- Prefer bounded, targeted requests over broad crawling.
- Do not follow references recursively without explicit
  limits.

## Data integrity

- Preserve stable internal record identifiers.
- Never overwrite local triage statuses, assignments or
  notes during synchronization.
- Absence from a synchronization result does not imply
  closure or deletion.
- Potential duplicates require human verification.
- Never automatically merge upstream records.

## Testing

Before submitting changes, run:

    python3 -m unittest discover -s tests -v

Tests must not require live upstream access or credentials.
Use mocked API responses for automated tests.

Do not claim live API compatibility without having
performed and documented the relevant live tests.
