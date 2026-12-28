"""Extract evidence-bearing references and suggest conservative duplicates."""
import json
import re
from collections import defaultdict
from itertools import combinations
from .model import utcnow

BZ_URL = re.compile(r"https?://bugs\.freebsd\.org/(?:bugzilla/)?show_bug\.cgi\?[^\s<>\])]*?\bid=(\d+)\b", re.I)
BZ_SHORT_URL = re.compile(r"https?://bugs\.freebsd\.org/(?:bugzilla/)?(?:bug|pr)/(\d+)\b", re.I)
DIFF_URL = re.compile(r"https?://reviews\.freebsd\.org/D(\d+)\b", re.I)
GH_URL = re.compile(r"https?://github\.com/(freebsd/[\w.-]+)/pull/(\d+)\b", re.I)
BZ_METADATA = re.compile(r"(?im)^\s*(?:PR|Bugzilla(?:\s+PR)?)\s*:\s*#?(\d{5,})\b")
DIFF_METADATA = re.compile(r"(?im)^\s*Differential Revision\s*:\s*D(\d+)\b")
GH_LOCAL = re.compile(r"(?i)\b(?:fix(?:es|ed)?|closes?|closed|resolves?|resolved|PR|pull request)\s+#(\d+)\b")
PORT = re.compile(r"^\s*([a-z0-9][a-z0-9+_.-]*/[a-z0-9][a-z0-9+_.-]*)(?:\s*[:\s])", re.I)
STOP = {"a", "an", "the", "of", "on", "in", "to", "for", "and", "with", "fix", "update", "add", "remove", "port", "patch", "freebsd"}

def extract(row):
    """Return unique (platform, scope, id, type, evidence) tuples."""
    found = {}
    def add(platform, scope, number, kind, evidence):
        # Treat references as bounded ASCII identifiers, not arbitrary
        # integers from untrusted upstream text.
        if not re.fullmatch(r"[0-9]{1,18}", number):
            return
        number = number.lstrip("0") or "0"
        target = (platform, scope, number)
        if target != (row["platform"], row["scope"], row["platform_id"]):
            found.setdefault((*target, kind), evidence)
    parts = [row["title"], row["description"], *json.loads(row["upstream_links"])]
    for text in parts:
        for pattern in (BZ_URL, BZ_SHORT_URL, BZ_METADATA):
            for m in pattern.finditer(text):
                add("bugzilla", "freebsd", m[1], "cross-link", m[0][:300].strip())
        for pattern in (DIFF_URL, DIFF_METADATA):
            for m in pattern.finditer(text):
                add("differential", "freebsd", m[1], "cross-link", m[0][:300].strip())
        for m in GH_URL.finditer(text):
            add("github", m[1].lower(), m[2], "cross-link", m[0][:300].strip())
    if row["platform"] == "github":
        # GitHub shorthand applies only to the same repository;
        # never treat a bare #n as a Bugzilla ID.
        for text in (row["description"], row["title"]):
            for m in GH_LOCAL.finditer(text):
                add("github", row["scope"], m[1], "cross-link", m[0][:300].strip())
    if row["platform"] == "bugzilla" and row["declared_duplicate"]:
        add("bugzilla", "freebsd", row["declared_duplicate"], "duplicate", "Bugzilla dupe_of field")
    return [(*key, evidence) for key, evidence in found.items()]

def normalized(title):
    return " ".join(re.findall(r"[a-z0-9]+", title.casefold()))

def tokens(title):
    return set(normalized(title).split()) - STOP

def correlate(db):
    explicit_pairs = set()
    candidates = {}
    stamp = utcnow()

    def record(a, b, kind, confidence, evidence):
        if a != b:
            candidates[(a,b,kind)] = (confidence,evidence)

    with db.conn:
        # Keep the read snapshot and regenerated links in one transaction
        # so a concurrent writer cannot insert records between them.
        db.conn.execute("BEGIN IMMEDIATE")
        rows = db.items()
        by_key = {(r["platform"], r["scope"], r["platform_id"]): r for r in rows}
        db.conn.execute("DELETE FROM item_references")
        for row in rows:
            for platform, scope, number, kind, evidence in extract(row):
                db.conn.execute("INSERT INTO item_references VALUES (?,?,?,?,?,?)",
                                (row["id"], platform, scope, number, kind, evidence))
                target = by_key.get((platform,scope,number))
                if target:
                    a, b = row["id"], target["id"]
                    record(a,b,kind,1.0,evidence)
                    explicit_pairs.add(tuple(sorted((a,b))))
        # Block candidate comparisons on exact normalized title or same port
        # prefix. This avoids quadratic comparisons over unrelated reports.
        groups = defaultdict(list)
        for row in rows:
            title = row["title"]
            if len(tokens(title)) >= 3:
                groups[("title", normalized(title))].append(row)
            match = PORT.search(title)
            if match:
                groups[("port", match[1].casefold())].append(row)
        checked = set()
        for (group_type, _), group in groups.items():
            # Very large generic groups are not useful for manual triage.
            if len(group) > 250:
                continue
            for a,b in combinations(group,2):
                if a["platform"] == b["platform"]:
                    continue
                pair = tuple(sorted((a["id"],b["id"])))
                if pair in checked or pair in explicit_pairs:
                    continue
                checked.add(pair)
                ta,tb = tokens(a["title"]),tokens(b["title"])
                union = ta | tb
                overlap = ta & tb
                similarity = len(overlap)/len(union) if union else 0
                exact = normalized(a["title"]) == normalized(b["title"])
                if exact and len(overlap) >= 3:
                    record(*pair,"possible-duplicate",0.9,"Exact normalized title (not proof of duplication)")
                elif group_type == "port" and len(overlap) >= 3 and similarity >= .65:
                    record(*pair,"possible-duplicate",round(similarity,2),
                           f"Same port prefix and title token overlap ({similarity:.2f}); manual review required")
        # Keep relationship IDs and all review decisions even if evidence
        # disappears; inactive records are omitted from ordinary listings.
        db.conn.execute("UPDATE relationships SET active=0")
        for (a,b,kind),(confidence,evidence) in candidates.items():
            db.conn.execute("""INSERT INTO relationships
            (source_id,target_id,relationship_type,confidence,evidence,active,first_seen,last_seen)
            VALUES (?,?,?,?,?,1,?,?)
            ON CONFLICT(source_id,target_id,relationship_type) DO UPDATE SET
            confidence=excluded.confidence,evidence=excluded.evidence,active=1,last_seen=excluded.last_seen""",
            (a,b,kind,confidence,evidence,stamp,stamp))
    return {"references": len(db.references()), "relationships": len(candidates)}
