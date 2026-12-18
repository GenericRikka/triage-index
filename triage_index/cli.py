"""Command line interface. All edits affect only the local database."""
import argparse
import json
import os
import sqlite3
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from . import __version__
from .correlate import correlate
from .db import Index
from .http import ApiError, Client
from .model import INTERNAL_STATUSES, Item, PLATFORMS, utcnow
from .reference_sync import plan_targets, fetch_targets
from .sources import GITHUB_REPOS, bugzilla_items, differential_items, github_items

def positive_int(value):
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a positive integer") from None
    if n < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return n

def delay_value(value):
    try:
        n = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be at least 1 second") from None
    if not 1 <= n <= 3600:
        raise argparse.ArgumentTypeError("must be between 1 and 3600 seconds")
    return n

def date_value(value):
    try:
        date = datetime.fromisoformat(value.replace("Z","+00:00"))
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return date.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00","Z")
    except ValueError:
        raise argparse.ArgumentTypeError("use YYYY-MM-DD or an ISO-8601 timestamp") from None

def recent_date():
    return (datetime.now(timezone.utc)-timedelta(days=30)).isoformat(timespec="seconds").replace("+00:00","Z")

def safe(value):
    if value is None:
        return ""
    return "".join(" " if unicodedata.category(c).startswith("C") else c for c in str(value))

def table(rows, columns, widths=None):
    if not rows:
        print("(no records)")
        return
    widths = widths or {}
    fields = []
    for key, label in columns:
        cap = widths.get(key, 60)
        width = min(cap, max(len(label), *(len(safe(r.get(key))) for r in rows)))
        fields.append((key,label,width))
    def cell(value, width):
        value = safe(value)
        return (value[:width-1]+"…" if len(value)>width else value).ljust(width)
    print("  ".join(cell(label,w) for _,label,w in fields))
    print("  ".join("-"*w for _,_,w in fields))
    for row in rows:
        print("  ".join(cell(row.get(key),w) for key,_,w in fields))

def json_print(value):
    # JSON escapes control characters and can be piped directly to another tool.
    print(json.dumps(value, indent=2, ensure_ascii=True))

def parse(argv=None):
    p = argparse.ArgumentParser(prog="triage-index", description="Unofficial, read-only FreeBSD triage index")
    p.add_argument("--version",action="version",version=__version__)
    p.add_argument("--db",default=os.environ.get("TRIAGE_INDEX_DB","triage.sqlite"),help="SQLite file (default: triage.sqlite)")
    sub = p.add_subparsers(dest="command",required=True)
    sub.add_parser("init",help="initialize an empty database")
    sub.add_parser("demo",help="populate a separate, empty database with synthetic demo data")
    s = sub.add_parser("sync",help="fetch a bounded set of public records from upstream")
    sel = s.add_mutually_exclusive_group()
    sel.add_argument("--all",action="store_true",help="all three platforms (default)")
    sel.add_argument("--platform",choices=PLATFORMS)
    s.add_argument("--repo",choices=GITHUB_REPOS,action="append",help="GitHub repository (repeatable; defaults to all three)")
    s.add_argument("--limit",type=positive_int,default=100,help="maximum records per source scope, or distinct missing targets with --references (default 100)")
    s.add_argument("--references",action="store_true",help="look up exact unresolved upstream targets instead of recent submissions")
    s.add_argument("--dry-run",action="store_true",help="preview selected targets for --references without network requests")
    dates = s.add_mutually_exclusive_group()
    dates.add_argument("--since",type=date_value,help="modified since date/time, UTC by default (default: last 30 days)")
    dates.add_argument("--all-history",action="store_true",help="remove date cutoff; record limit still applies")
    s.add_argument("--delay",type=delay_value,default=1.0,help="minimum seconds between HTTP requests (default 1)")
    s.add_argument("--bugzilla-comments",action="store_true",help="also collect public Bugzilla comments; extra API request per report")
    l = sub.add_parser("list",help="list indexed items")
    l.add_argument("--platform",choices=PLATFORMS)
    l.add_argument("--status",help="native upstream status")
    l.add_argument("--internal-status",choices=INTERNAL_STATUSES)
    l.add_argument("--assignee",help="local triage assignee")
    l.add_argument("--search",help="title substring or upstream ID")
    l.add_argument("--limit",type=positive_int,default=100)
    l.add_argument("--json",action="store_true")
    show = sub.add_parser("show",help="show a single item in full")
    show.add_argument("id",type=positive_int)
    show.add_argument("--json",action="store_true")
    sub.add_parser("correlate",help="recompute explicit links and potential duplicates")
    for command in ("relationships","duplicates"):
        r=sub.add_parser(command,help="list relationship evidence")
        r.add_argument("--include-rejected",action="store_true")
        r.add_argument("--include-inactive",action="store_true")
        r.add_argument("--json",action="store_true")
    refs=sub.add_parser("references",help="list extracted references, including missing targets")
    refs.add_argument("--unresolved",action="store_true")
    refs.add_argument("--json",action="store_true")
    a=sub.add_parser("assign",help="set local assignee (empty string clears)")
    a.add_argument("id",type=positive_int)
    a.add_argument("assignee")
    st=sub.add_parser("status",help="set local workflow status")
    st.add_argument("id",type=positive_int)
    st.add_argument("status",choices=INTERNAL_STATUSES)
    n=sub.add_parser("note",help="append a local note")
    n.add_argument("id",type=positive_int)
    n.add_argument("text")
    n.add_argument("--replace",action="store_true",help="replace all existing local notes")
    review=sub.add_parser("review",help="confirm/reject/reset a relationship suggestion")
    review.add_argument("id",type=positive_int,help="relationship ID, not item ID")
    review.add_argument("decision",choices=("confirm","reject","reset"))
    stats=sub.add_parser("stats",help="aggregate statistics for indexed records and recent sync attempts")
    stats.add_argument("--json",action="store_true")
    return p.parse_args(argv)

def sync(db,args):
    if db.conn.execute("SELECT value FROM settings WHERE key='demo'").fetchone():
        raise ValueError("This is a synthetic demo database; initialize a separate database for live sync")
    since = None if args.all_history else args.since or recent_date()
    if args.repo and args.platform not in (None,"github"):
        raise ValueError("--repo is relevant only to GitHub")
    if args.bugzilla_comments and args.platform not in (None,"bugzilla"):
        raise ValueError("--bugzilla-comments is relevant only to Bugzilla")
    if args.references:
        if args.since or args.all_history:
            raise ValueError("Date filters do not apply to exact reference lookup")
        return sync_references(db,args)
    if args.dry_run:
        raise ValueError("--dry-run requires --references")
    client = Client(delay=args.delay)
    requested = (args.platform,) if args.platform else PLATFORMS
    jobs = []
    for platform in requested:
        if platform == "bugzilla":
            jobs.append((platform,"freebsd",lambda: bugzilla_items(client,os.environ.get("TRIAGE_BUGZILLA_API_KEY"),args.limit,since,args.bugzilla_comments)))
        elif platform == "differential":
            jobs.append((platform,"freebsd",lambda: differential_items(client,os.environ.get("TRIAGE_DIFFERENTIAL_TOKEN"),args.limit,since)))
        elif platform == "github":
            for repo in dict.fromkeys(args.repo or GITHUB_REPOS):
                jobs.append((platform,repo,lambda repo=repo: github_items(client,repo,os.environ.get("TRIAGE_GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN"),args.limit,since)))
    failed = False
    for platform,scope,fetch in jobs:
        started=utcnow()
        label=f"{platform}/{scope}"
        print(f"Syncing {label} (limit {args.limit}, since {since or 'any date'})...",flush=True)
        try:
            # Buffer one scope: a pagination failure must not partially
            # replace an earlier snapshot of that scope.
            records=list(fetch())
            count=db.upsert(records)
        except (ApiError,ValueError,TypeError,KeyError,AttributeError,sqlite3.Error) as e:
            failed=True
            detail=str(e) if isinstance(e,ApiError) else f"invalid upstream data or storage error ({type(e).__name__})"
            db.log_sync(platform,scope,started,"error",0,detail)
            print(f"{label}: {safe(detail)}; prior records retained",file=sys.stderr)
        else:
            db.log_sync(platform,scope,started,"ok",count,"Bounded snapshot; absence does not establish closure")
            print(f"{label}: {count} public record(s) synchronized")
    counts=correlate(db)
    print(f"Correlation: {counts['references']} references, {counts['relationships']} relationships (including unreviewed candidates)")
    return 1 if failed else 0

def sync_references(db,args):
    plan = plan_targets(db,args.limit,args.platform,args.repo)
    selected = plan["selected"]
    print(f"Reference targets: {plan['unique']} distinct unresolved, {plan['eligible']} eligible, "
          f"{plan['unsupported']} unsupported, {plan['cooldown']} on cooldown; selected {len(selected)}")
    if args.dry_run:
        table(selected,[("target_platform","Platform"),("target_scope","Scope"),
                        ("target_platform_id","Upstream ID"),("incoming","Incoming refs")])
        print("Dry run: no upstream requests or lookup attempts recorded.")
        return 0
    if not selected:
        print("No eligible missing targets to fetch.")
        return 0
    tokens = {
        "bugzilla": os.environ.get("TRIAGE_BUGZILLA_API_KEY"),
        "differential": os.environ.get("TRIAGE_DIFFERENTIAL_TOKEN"),
        "github": os.environ.get("TRIAGE_GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN"),
    }
    totals=fetch_targets(db,Client(delay=args.delay),selected,tokens,args.bugzilla_comments,
                        progress=lambda msg: print(safe(msg),flush=True),
                        error=lambda msg: print(safe(msg),file=sys.stderr))
    counts=correlate(db)
    print(f"Reference sync: {totals['attempted']} targets attempted, {totals['retrieved']} retrieved, "
          f"{totals['unavailable']} unavailable, {totals['errors']} errors, {totals['skipped']} skipped")
    print(f"Correlation: {counts['references']} references, {counts['relationships']} relationships (including unreviewed candidates)")
    return 1 if totals["errors"] else 0


def demo(db):
    if db.items(limit=1):
        raise ValueError("Demo requires an empty database")
    # Deliberately fabricated data, never fetched from upstream. The
    # references mimic real URL formats to exercise the parser.
    db.upsert([
        Item("bugzilla","freebsd","990001","net/demo-port: fix missing shared library",
             "https://bugs.freebsd.org/bugzilla/show_bug.cgi?id=990001","New",repository="Ports & Packages / Individual Port(s)",
             description="Synthetic example only.",upstream_links=["https://reviews.freebsd.org/D990001"]),
        Item("differential","freebsd","990001","net/demo-port: fix missing shared library",
             "https://reviews.freebsd.org/D990001","Needs Review",description="Synthetic review.\nPR: 990001"),
        Item("github","freebsd/freebsd-ports","990001","net/demo-port: fix missing shared library",
             "https://github.com/freebsd/freebsd-ports/pull/990001","open",repository="freebsd/freebsd-ports",
             description="Synthetic example; possible duplicate for manual review."),
        Item("github","freebsd/freebsd-src","990001","Synthetic base system test fix",
             "https://github.com/freebsd/freebsd-src/pull/990001","merged",repository="freebsd/freebsd-src",
             description="Synthetic example; same PR number as ports but a separate record."),
    ])
    with db.conn:
        db.conn.execute("INSERT OR REPLACE INTO settings VALUES ('demo','synthetic')")
    correlate(db)
    print("Created 4 synthetic demo records. Do not treat demo IDs or URLs as real upstream records.")

ITEM_COLUMNS = [("id","ID"),("platform","Platform"),("scope","Scope"),("platform_id","Upstream ID"),
                ("status","Upstream status"),("internal_status","Local status"),("internal_assignee","Assigned"),("title","Title")]
REL_COLUMNS = [("id","Rel ID"),("source_id","From"),("target_id","To"),("relationship_type","Type"),
               ("confidence","Score"),("verified","Review"),("active","Active"),("evidence","Evidence")]

def main(argv=None):
    args=parse(argv)
    path=Path(args.db).expanduser()
    if args.command not in ("init","demo") and not path.is_file():
        print(f"Database does not exist: {safe(path)}; run init first",file=sys.stderr)
        return 1
    try:
        with Index(path) as db:
            command=args.command
            if command=="init":
                print(f"Initialized {safe(path)}")
            elif command=="demo":
                demo(db)
            elif command=="sync":
                return sync(db,args)
            elif command=="list":
                rows=db.items(args.platform,args.status,args.internal_status,args.assignee,args.search,args.limit)
                if args.json: json_print(rows)
                else: table(rows,ITEM_COLUMNS,{"title":55,"scope":25,"internal_assignee":16})
            elif command=="show":
                row=db.get(args.id)
                if args.json: json_print(row)
                else:
                    for key,value in row.items():
                        if key in ("description","internal_notes"):
                            print(f"{key}:")
                            print("\n".join(safe(line) for line in str(value or "").splitlines()))
                        else: print(f"{key}: {safe(value)}")
            elif command=="correlate":
                json_print(correlate(db))
            elif command in ("relationships","duplicates"):
                rows=db.relationships(args.include_rejected,args.include_inactive,command=="duplicates")
                if args.json: json_print(rows)
                else:
                    display=[dict(row,verified={-1:"rejected",0:"unreviewed",1:"confirmed"}[row["verified"]],
                                  active="yes" if row["active"] else "no") for row in rows]
                    table(display,REL_COLUMNS)
            elif command=="references":
                rows=db.references()
                if args.unresolved: rows=[r for r in rows if r["target_id"] is None]
                if args.json: json_print(rows)
                else: table(rows,[("source_id","From"),("target_platform","Platform"),("target_scope","Scope"),
                                  ("target_platform_id","Upstream ID"),("target_id","Target ID"),("relationship_type","Type"),("lookup_result","Lookup"),("evidence","Evidence")])
            elif command=="assign":
                db.update_local(args.id,internal_assignee=args.assignee)
                print(f"Updated local assignee for item {args.id}")
            elif command=="status":
                db.update_local(args.id,internal_status=args.status)
                print(f"Updated local status for item {args.id}")
            elif command=="note":
                # Single SQL statement for append, so concurrent writers do
                # not silently overwrite each other's local notes.
                msg=f"[{utcnow()}] {args.text}"
                if args.replace: db.update_local(args.id,internal_notes=msg)
                else:
                    with db.conn:
                        cur=db.conn.execute("""UPDATE items SET internal_notes=CASE WHEN internal_notes=''
                            THEN ? ELSE internal_notes||char(10)||? END, internal_updated_at=? WHERE id=?""",
                            (msg,msg,utcnow(),args.id))
                        if cur.rowcount != 1: raise ValueError(f"No item with internal ID {args.id}")
                print(f"Updated local notes for item {args.id}")
            elif command=="review":
                db.review(args.id,{"confirm":1,"reject":-1,"reset":0}[args.decision])
                print(f"Updated local review for relationship {args.id}")
            elif command=="stats":
                stats=db.stats()
                if args.json: json_print(stats)
                else:
                    print(f"Indexed records: {stats['items']}")
                    print(f"Unresolved references: {stats['unresolved_references']}")
                    print(f"Distinct unresolved targets: {stats['unresolved_targets']}")
                    for key in ("upstream_status","internal_status","relationships","reference_fetches","last_sync"):
                        print(f"\n{key.replace('_',' ').capitalize()}:")
                        rows=stats[key]
                        if rows:
                            cols=[(c,c.replace("_"," ").title()) for c in rows[0]]
                            table(rows,cols)
                        else: print("(no records)")
        return 0
    except (ValueError,sqlite3.Error,OSError,ApiError) as e:
        print(f"Error: {safe(e)}",file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted. Previously committed scopes are retained.",file=sys.stderr)
        return 130

if __name__=="__main__":
    raise SystemExit(main())
