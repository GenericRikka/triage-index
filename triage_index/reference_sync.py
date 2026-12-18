"""Resolve a bounded snapshot of missing reference targets; never recurse."""
from collections import defaultdict
from .http import ApiError
from .model import utcnow
from .sources import LOOKUP_BATCH_SIZE, lookup_items, supported_target


def plan_targets(db, limit, platform=None, repos=None):
    """Select unique eligible targets in descending incoming reference count."""
    rows = db.unresolved_targets()
    now = utcnow()
    selected, unsupported, cooldown, eligible = [], 0, 0, 0
    for row in rows:
        kind, scope, number = (row["target_platform"], row["target_scope"], row["target_platform_id"])
        if platform is not None and kind != platform:
            continue
        if kind == "github" and repos is not None and scope not in repos:
            continue
        if not supported_target(kind, scope, number):
            unsupported += 1
            continue
        if row["lookup_result"] == "unavailable" and (row["lookup_retry_after"] or "") > now:
            cooldown += 1
            continue
        eligible += 1
        if len(selected) < limit:
            selected.append(row)
    return {"selected": selected, "unique": len(rows), "eligible": eligible,
            "unsupported": unsupported, "cooldown": cooldown}


def fetch_targets(db, client, selected, tokens, comments=False, progress=None, error=None):
    """Batch exact lookups by source; never add newly discovered targets mid-run.

    A platform error (including access/rate limits) stops further requests to
    that platform for this invocation; other platforms can still succeed.
    """
    progress = progress or (lambda message: None)
    error = error or (lambda message: None)
    grouped = defaultdict(list)
    for row in selected:
        grouped[(row["target_platform"],row["target_scope"])].append(row["target_platform_id"])
    totals = {"attempted": 0, "retrieved": 0, "unavailable": 0, "errors": 0, "skipped": 0}
    stopped = set()
    for (platform,scope), numbers in grouped.items():
        size = 1 if platform == "github" else LOOKUP_BATCH_SIZE
        for offset in range(0,len(numbers),size):
            batch = numbers[offset:offset+size]
            if platform in stopped:
                totals["skipped"] += len(batch)
                continue
            label = f"{platform}/{scope}"
            progress(f"Looking up {label}: {', '.join(batch)}")
            totals["attempted"] += len(batch)
            try:
                found = lookup_items(client,platform,scope,batch,tokens.get(platform),comments)
                # All matching records validated by adapter; atomic DB upsert.
                db.upsert(found.values())
            except (ApiError,ValueError,TypeError,KeyError,AttributeError) as exc:
                detail = str(exc) if isinstance(exc,ApiError) else f"invalid upstream data ({type(exc).__name__})"
                for number in batch:
                    db.log_reference_fetch(platform,scope,number,"error",detail)
                stopped.add(platform)
                totals["errors"] += len(batch)
                error(f"{label}: {detail}; stopping further {platform} reference requests this run")
                continue
            for number in batch:
                if number in found:
                    totals["retrieved"] += 1
                    db.log_reference_fetch(platform,scope,number,"ok")
                else:
                    totals["unavailable"] += 1
                    db.log_reference_fetch(platform,scope,number,"unavailable",
                                           "No matching public record returned; retry after 24 hours")
    return totals
