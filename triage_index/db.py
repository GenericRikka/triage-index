"""SQLite storage and durable local coordination."""
import json
import os
import sqlite3
from pathlib import Path
from datetime import datetime, timedelta
from .model import Item, INTERNAL_STATUSES, utcnow

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
 id INTEGER PRIMARY KEY,
 platform TEXT NOT NULL CHECK(platform IN ('bugzilla','github','differential')),
 scope TEXT NOT NULL,
 platform_id TEXT NOT NULL,
 repository TEXT NOT NULL DEFAULT '',
 title TEXT NOT NULL,
 url TEXT NOT NULL,
 status TEXT NOT NULL,
 upstream_resolution TEXT NOT NULL DEFAULT '',
 description TEXT NOT NULL DEFAULT '',
 upstream_assignee TEXT NOT NULL DEFAULT '',
 created_at TEXT,
 updated_at TEXT,
 synced_at TEXT NOT NULL,
 upstream_links TEXT NOT NULL DEFAULT '[]',
 declared_duplicate TEXT,
 internal_status TEXT NOT NULL DEFAULT 'untriaged'
   CHECK(internal_status IN ('untriaged','needs-review','in-progress','stale','blocked','done')),
 internal_assignee TEXT NOT NULL DEFAULT '',
 internal_notes TEXT NOT NULL DEFAULT '',
 internal_updated_at TEXT,
 UNIQUE(platform, scope, platform_id)
);
CREATE INDEX IF NOT EXISTS items_internal_status_idx ON items(internal_status);
CREATE INDEX IF NOT EXISTS items_source_status_idx ON items(platform, status);
CREATE TABLE IF NOT EXISTS item_references (
 source_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
 target_platform TEXT NOT NULL,
 target_scope TEXT NOT NULL,
 target_platform_id TEXT NOT NULL,
 relationship_type TEXT NOT NULL CHECK(relationship_type IN ('cross-link','duplicate')),
 evidence TEXT NOT NULL,
 PRIMARY KEY(source_id, target_platform, target_scope, target_platform_id, relationship_type)
);
CREATE TABLE IF NOT EXISTS relationships (
 id INTEGER PRIMARY KEY,
 source_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
 target_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
 relationship_type TEXT NOT NULL CHECK(relationship_type IN ('cross-link','duplicate','possible-duplicate')),
 confidence REAL NOT NULL CHECK(confidence BETWEEN 0 AND 1),
 evidence TEXT NOT NULL,
 verified INTEGER NOT NULL DEFAULT 0 CHECK(verified IN (-1,0,1)),
 active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
 first_seen TEXT NOT NULL,
 last_seen TEXT NOT NULL,
 reviewed_at TEXT,
 CHECK(source_id != target_id),
 UNIQUE(source_id, target_id, relationship_type)
);
CREATE INDEX IF NOT EXISTS rel_target_idx ON relationships(target_id);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reference_fetches (
 target_platform TEXT NOT NULL,
 target_scope TEXT NOT NULL,
 target_platform_id TEXT NOT NULL,
 result TEXT NOT NULL CHECK(result IN ('ok','unavailable','error')),
 attempted_at TEXT NOT NULL,
 retry_after TEXT,
 attempt_count INTEGER NOT NULL DEFAULT 1,
 detail TEXT NOT NULL DEFAULT '',
 PRIMARY KEY(target_platform,target_scope,target_platform_id)
);
CREATE TABLE IF NOT EXISTS sync_runs (
 id INTEGER PRIMARY KEY, platform TEXT NOT NULL, scope TEXT NOT NULL,
 started_at TEXT NOT NULL, finished_at TEXT NOT NULL,
 result TEXT NOT NULL CHECK(result IN ('ok','error')),
 record_count INTEGER NOT NULL, detail TEXT NOT NULL DEFAULT ''
);
"""
UPSERT = """
INSERT INTO items
(platform,scope,platform_id,repository,title,url,status,upstream_resolution,
 description,upstream_assignee,created_at,updated_at,synced_at,upstream_links,declared_duplicate)
VALUES (?,?,?,?,?,?,?,?,COALESCE(?,''),?,?,?,?,?,?)
ON CONFLICT(platform,scope,platform_id) DO UPDATE SET
 repository=excluded.repository, title=excluded.title, url=excluded.url,
 status=excluded.status, upstream_resolution=excluded.upstream_resolution,
 description=COALESCE(?,items.description), upstream_assignee=excluded.upstream_assignee,
 created_at=excluded.created_at, updated_at=excluded.updated_at, synced_at=excluded.synced_at,
 upstream_links=excluded.upstream_links, declared_duplicate=excluded.declared_duplicate
"""
class Index:
    def __init__(self, path):
        self.path = Path(path)
        # A local triage DB may contain sensitive notes. Do not silently
        # change ownership/mode of an existing database.
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        self.conn = sqlite3.connect(self.path, timeout=10)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=10000")
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1):
            self.conn.close()
            raise ValueError(f"Unsupported database schema version {version}")
        self.conn.executescript(SCHEMA)
        self.conn.execute("PRAGMA user_version=1")
        self.conn.commit()

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def upsert(self, items):
        """Apply one successful scope atomically. No pruning from absence."""
        count = 0
        stamp = utcnow()
        with self.conn:
            for x in items:
                if not isinstance(x, Item):
                    raise TypeError("Expected Item")
                x.validate()
                self.conn.execute(UPSERT, (x.platform, x.scope, x.platform_id, x.repository,
                    x.title, x.url, x.status, x.upstream_resolution, x.description, x.upstream_assignee,
                    x.created_at, x.updated_at, stamp, json.dumps(x.upstream_links), x.declared_duplicate,
                    x.description))
                count += 1
        return count

    def items(self, platform=None, status=None, internal_status=None, assignee=None, search=None, limit=None):
        clauses, params = [], []
        for field, value in (("platform", platform), ("status", status), ("internal_status", internal_status), ("internal_assignee", assignee)):
            if value is not None:
                clauses.append(f"{field}=? COLLATE NOCASE")
                params.append(value)
        if search is not None:
            clauses.append("(instr(lower(title),lower(?))>0 OR platform_id=?)")
            params.extend((search, search))
        sql = "SELECT * FROM items" + (" WHERE " + " AND ".join(clauses) if clauses else "") + " ORDER BY updated_at DESC, id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return [dict(r) for r in self.conn.execute(sql, params)]

    def get(self, item_id):
        row = self.conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
        if row is None:
            raise ValueError(f"No item with internal ID {item_id}")
        return dict(row)

    def update_local(self, item_id, **fields):
        allowed = {"internal_status", "internal_assignee", "internal_notes"}
        if not fields or set(fields) - allowed:
            raise ValueError("Invalid local fields")
        if "internal_status" in fields and fields["internal_status"] not in INTERNAL_STATUSES:
            raise ValueError("Invalid internal status")
        with self.conn:
            cur = self.conn.execute(
                "UPDATE items SET " + ",".join(f"{key}=?" for key in fields) +
                ",internal_updated_at=? WHERE id=?", (*fields.values(), utcnow(), item_id))
            if cur.rowcount != 1:
                raise ValueError(f"No item with internal ID {item_id}")

    def references(self):
        return [dict(r) for r in self.conn.execute("""
          SELECT r.*, t.id AS target_id, f.result AS lookup_result,
                 f.attempted_at AS lookup_attempted_at, f.retry_after AS lookup_retry_after
          FROM item_references r
          LEFT JOIN items t ON t.platform=r.target_platform AND t.scope=r.target_scope
            AND t.platform_id=r.target_platform_id
          LEFT JOIN reference_fetches f ON f.target_platform=r.target_platform
            AND f.target_scope=r.target_scope AND f.target_platform_id=r.target_platform_id
          ORDER BY r.source_id,r.target_platform,r.target_scope,r.target_platform_id
        """)]

    def unresolved_targets(self):
        """One row per unresolved upstream identity, ranked by distinct sources."""
        return [dict(r) for r in self.conn.execute("""
          SELECT r.target_platform,r.target_scope,r.target_platform_id,
                 count(DISTINCT r.source_id) AS incoming,
                 f.result AS lookup_result, f.retry_after AS lookup_retry_after
          FROM item_references r
          LEFT JOIN items t ON t.platform=r.target_platform AND t.scope=r.target_scope
            AND t.platform_id=r.target_platform_id
          LEFT JOIN reference_fetches f ON f.target_platform=r.target_platform
            AND f.target_scope=r.target_scope AND f.target_platform_id=r.target_platform_id
          WHERE t.id IS NULL
          GROUP BY r.target_platform,r.target_scope,r.target_platform_id
          ORDER BY incoming DESC,r.target_platform,r.target_scope,
                   length(r.target_platform_id),r.target_platform_id
        """)]

    def reference_fetches(self):
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM reference_fetches ORDER BY target_platform,target_scope,target_platform_id")]

    def log_reference_fetch(self, platform, scope, number, result, detail=""):
        now = utcnow()
        retry_after = None
        if result == "unavailable":
            retry_after = (datetime.fromisoformat(now.replace("Z","+00:00")) + timedelta(hours=24)).isoformat(
                timespec="seconds").replace("+00:00","Z")
        with self.conn:
            self.conn.execute("""
                INSERT INTO reference_fetches
                (target_platform,target_scope,target_platform_id,result,attempted_at,retry_after,detail)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(target_platform,target_scope,target_platform_id) DO UPDATE SET
                result=excluded.result,attempted_at=excluded.attempted_at,retry_after=excluded.retry_after,
                attempt_count=reference_fetches.attempt_count+1,detail=excluded.detail
            """, (platform,scope,number,result,now,retry_after,detail))

    def relationships(self, include_rejected=False, include_inactive=False, duplicates_only=False):
        conditions = []
        if not include_rejected:
            conditions.append("r.verified != -1")
        if not include_inactive:
            conditions.append("r.active=1")
        if duplicates_only:
            conditions.append("r.relationship_type IN ('duplicate','possible-duplicate')")
        sql = """SELECT r.*, a.title AS source_title, b.title AS target_title,
                a.url AS source_url, b.url AS target_url
                FROM relationships r JOIN items a ON r.source_id=a.id JOIN items b ON r.target_id=b.id"""
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += " ORDER BY r.relationship_type,r.confidence DESC,r.id"
        return [dict(r) for r in self.conn.execute(sql)]

    def review(self, rel_id, decision):
        if decision not in (-1, 0, 1):
            raise ValueError("Invalid relationship decision")
        with self.conn:
            cur = self.conn.execute("UPDATE relationships SET verified=?,reviewed_at=? WHERE id=?",
                                    (decision, utcnow(), rel_id))
            if cur.rowcount != 1:
                raise ValueError(f"No relationship {rel_id}")

    def log_sync(self, platform, scope, started, result, count, detail=""):
        with self.conn:
            self.conn.execute("""INSERT INTO sync_runs
                (platform,scope,started_at,finished_at,result,record_count,detail) VALUES (?,?,?,?,?,?,?)""",
                (platform, scope, started, utcnow(), result, count, detail))

    def stats(self):
        def query(sql):
            return [dict(r) for r in self.conn.execute(sql)]
        return {
            "items": self.conn.execute("SELECT count(*) FROM items").fetchone()[0],
            "upstream_status": query("SELECT platform,status,count(*) AS count FROM items GROUP BY platform,status ORDER BY platform,status"),
            "internal_status": query("SELECT internal_status,count(*) AS count FROM items GROUP BY internal_status ORDER BY internal_status"),
            "relationships": query("SELECT relationship_type,verified,count(*) AS count FROM relationships WHERE active=1 GROUP BY relationship_type,verified"),
            "unresolved_references": sum(r["target_id"] is None for r in self.references()),
            "unresolved_targets": len(self.unresolved_targets()),
            "reference_fetches": query("SELECT result,count(*) AS count FROM reference_fetches GROUP BY result ORDER BY result"),
            "last_sync": query("""SELECT s.* FROM sync_runs s JOIN
                (SELECT platform,scope,max(id) AS id FROM sync_runs GROUP BY platform,scope) recent ON s.id=recent.id
                ORDER BY s.platform,s.scope"""),
        }
