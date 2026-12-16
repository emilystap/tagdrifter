"""SQLite persistence: file fingerprint/tag cache, scan history, and issue lifecycle.

Plain `sqlite3` keeps the dependency list short. Schema changes go in MIGRATIONS (append
only); `PRAGMA user_version` records which have run.
"""

from __future__ import annotations

import json
import sqlite3
import zlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .checks import Issue
from .core import is_mbid
from .core.secondary import Exclusion

MIGRATIONS: list[str] = [
    # 1: initial schema
    """
    CREATE TABLE files (
        path      TEXT PRIMARY KEY,     -- library-relative, '/'-separated
        size      INTEGER NOT NULL,
        mtime_ns  INTEGER NOT NULL,
        tags_json TEXT,                 -- NULL when unreadable
        error     TEXT,
        read_at   TEXT NOT NULL
    );
    CREATE TABLE scans (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        started_at      TEXT NOT NULL,
        finished_at     TEXT,
        status          TEXT NOT NULL,  -- running | completed | failed | cancelled
        library_path    TEXT NOT NULL,
        files_total     INTEGER NOT NULL DEFAULT 0,
        files_read      INTEGER NOT NULL DEFAULT 0,
        files_removed   INTEGER NOT NULL DEFAULT 0,
        issues_open     INTEGER NOT NULL DEFAULT 0,
        issues_new      INTEGER NOT NULL DEFAULT 0,
        issues_resolved INTEGER NOT NULL DEFAULT 0,
        error           TEXT
    );
    CREATE TABLE issues (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        check_id        TEXT NOT NULL,
        subject         TEXT NOT NULL,
        severity        TEXT NOT NULL,
        message         TEXT NOT NULL,
        details_json    TEXT NOT NULL,
        first_seen_scan INTEGER NOT NULL REFERENCES scans(id),
        last_seen_scan  INTEGER NOT NULL REFERENCES scans(id),
        resolved_scan   INTEGER REFERENCES scans(id)
    );
    CREATE UNIQUE INDEX issues_open_key ON issues(check_id, subject) WHERE resolved_scan IS NULL;
    CREATE INDEX issues_subject ON issues(subject);
    """,
    # 2: whether an issue's track/album is MBID-tagged (1/0; NULL for artist/library scope)
    """
    ALTER TABLE issues ADD COLUMN mbid_tagged INTEGER;
    """,
    # 3: the album folder an issue belongs to (NULL for artist/library scope, and for issues
    # recorded before this migration until the next scan updates them)
    """
    ALTER TABLE issues ADD COLUMN album TEXT;
    CREATE INDEX issues_album ON issues(album);
    """,
    # 4: rename journal (renamer.py): one batch per applied album, its moves in order
    """
    CREATE TABLE rename_batches (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        album       TEXT NOT NULL,
        created_at  TEXT NOT NULL,
        finished_at TEXT,
        status      TEXT NOT NULL,      -- running | applied | failed | partial | undone
        error       TEXT
    );
    CREATE TABLE rename_moves (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_id INTEGER NOT NULL REFERENCES rename_batches(id),
        kind     TEXT NOT NULL,         -- folder | file | sidecar | cover | other | mkdir | rmdir
        src      TEXT NOT NULL,         -- library-relative; '' for mkdir
        dst      TEXT NOT NULL,         -- library-relative; '' for rmdir
        undone   INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX rename_moves_batch ON rename_moves(batch_id);
    """,
    # 5: MusicBrainz release cache (musicbrainz.py): the raw lookup response, zlib-compressed
    # JSON, or NULL when MusicBrainz has no such release
    """
    CREATE TABLE mb_releases (
        mbid          TEXT PRIMARY KEY, -- as looked up, lower-case
        fetched_at    TEXT NOT NULL,
        refresh_after TEXT NOT NULL,
        data          BLOB
    );
    """,
    # 6: a release group's releases with tracklists, looked up on request to compare an
    # album's lengths with every release (library.compare_release_group); zlib-compressed
    # JSON as returned by MusicBrainzClient.release_group_releases
    """
    CREATE TABLE mb_release_groups (
        mbid       TEXT PRIMARY KEY, -- lower-case
        fetched_at TEXT NOT NULL,
        data       BLOB NOT NULL
    );
    """,
    # 7: why each scan ran (SCAN_REASONS), so the Scans page can hide the routine rescans
    # that follow renames and lookups. Older scans that started within a minute of a rename
    # finishing were that rename's rescan; the rest stay unknown (NULL).
    """
    ALTER TABLE scans ADD COLUMN reason TEXT;
    UPDATE scans SET reason = 'rename' WHERE EXISTS (
        SELECT 1 FROM rename_batches b
        WHERE b.finished_at IS NOT NULL AND scans.started_at >= b.finished_at
          AND julianday(scans.started_at) - julianday(b.finished_at) < 60.0 / 86400
    );
    """,
    # 8: per-track lookups on request (6d follow-up, library.track_sources): a recording with
    # the releases it's on (`kind` 'recording', key = recording MBID) or the recordings with
    # an ISRC ('isrc', key = the ISRC); zlib-compressed JSON, NULL = MusicBrainz has none
    """
    CREATE TABLE mb_lookups (
        kind       TEXT NOT NULL,
        key        TEXT NOT NULL, -- lower-case MBID, or upper-case ISRC
        fetched_at TEXT NOT NULL,
        data       BLOB,
        PRIMARY KEY (kind, key)
    );
    """,
    # 9: what the secondary library leaves out (core/secondary.py EXCLUSION_KINDS)
    """
    CREATE TABLE secondary_exclusions (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        kind       TEXT NOT NULL, -- artist | release | track | path
        key        TEXT NOT NULL, -- lower-case MBID(s), or a library-relative path
        label      TEXT NOT NULL, -- names when it was added, for display
        created_at TEXT NOT NULL,
        UNIQUE (kind, key)
    );
    """,
    # 10: secondary library sync journal (secondary_write.py): each change as it was made
    """
    CREATE TABLE secondary_syncs (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        started_at  TEXT NOT NULL,
        finished_at TEXT,
        status      TEXT NOT NULL, -- running | applied | failed
        trigger     TEXT NOT NULL, -- manual | cli
        error       TEXT
    );
    CREATE TABLE secondary_ops (
        id      INTEGER PRIMARY KEY AUTOINCREMENT,
        sync_id INTEGER NOT NULL REFERENCES secondary_syncs(id),
        kind    TEXT NOT NULL, -- link | move | unlink | replace | mkdir | rmdir
        path    TEXT NOT NULL, -- secondary-relative
        src     TEXT NOT NULL  -- link: library path; move: old path; unlink: why; else ''
    );
    CREATE INDEX secondary_ops_sync ON secondary_ops(sync_id);
    """,
    # 11: where a rename batch's files came from: NULL = renamed within the library, 'triage' =
    # moved in from the triage folder (triage.py; `src` paths are then triage-relative)
    """
    ALTER TABLE rename_batches ADD COLUMN origin TEXT;
    """,
]

# Why a scan ran. Follow-up rescans (FOLLOW_UP_REASONS) are hidden from the Scans page by
# default unless they failed or found new issues.
SCAN_REASONS = {
    "manual": "Scan now",
    "schedule": "Scheduled",
    "cli": "Command line",
    "rename": "After renames",
    "undo": "After undo",
    "musicbrainz": "After MusicBrainz lookups",
    "triage": "After triage",
}
FOLLOW_UP_REASONS = ("rename", "undo", "musicbrainz", "triage")
_ROUTINE_SCAN = (
    f"(coalesce(reason, '') IN ({', '.join(repr(r) for r in FOLLOW_UP_REASONS)})"
    " AND status = 'completed' AND issues_new = 0)"
)


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True)
class CachedFile:
    size: int
    mtime_ns: int
    tags: dict[str, tuple[str, ...]] | None
    error: str | None


@dataclass(frozen=True)
class IssueRow:
    id: int
    check_id: str
    subject: str
    severity: str
    message: str
    details: dict[str, Any]
    first_seen_scan: int
    last_seen_scan: int
    resolved_scan: int | None
    mbid_tagged: bool | None
    album: str | None


@dataclass(frozen=True)
class IssueGroup:
    """Open issues of one album folder (or, without one, of one subject)."""

    key: str  # the album folder, else the subject
    count: int
    worst_severity: str
    checks: dict[str, int]  # check id -> issues
    untagged: int  # issues on files without valid MBIDs


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@dataclass(frozen=True)
class IssueFilter:
    """Filters for open issues. Empty values mean "any"."""

    check_id: str | None = None
    severity: str | None = None
    path_prefix: str | None = None  # library-relative folder or file, e.g. an artist folder
    # False also matches artist/library-scope issues, which have no MBID status.
    mbid_tagged: bool | None = None
    text: str | None = None  # substring of subject or message
    first_seen_scan: int | None = None  # new in this scan

    def where(self) -> tuple[str, list[Any]]:
        sql = "resolved_scan IS NULL"
        params: list[Any] = []
        if self.check_id:
            sql += " AND check_id = ?"
            params.append(self.check_id)
        if self.severity:
            sql += " AND severity = ?"
            params.append(self.severity)
        if self.first_seen_scan is not None:
            sql += " AND first_seen_scan = ?"
            params.append(self.first_seen_scan)
        if self.mbid_tagged is not None:
            sql += (
                " AND mbid_tagged = 1" if self.mbid_tagged else " AND COALESCE(mbid_tagged, 0) = 0"
            )
        if self.path_prefix:
            prefix = self.path_prefix.rstrip("/")
            sql += " AND (subject = ? OR subject LIKE ? ESCAPE '\\')"
            params += [prefix, _like_escape(prefix) + "/%"]
        if self.text:
            sql += " AND (subject LIKE ? ESCAPE '\\' OR message LIKE ? ESCAPE '\\')"
            pattern = f"%{_like_escape(self.text)}%"
            params += [pattern, pattern]
        return sql, params


# Issues group by album folder; issues without one (artist/library scope) stand alone.
GROUP_KEY = "COALESCE(album, subject)"


def _issue_row(r: sqlite3.Row) -> IssueRow:
    return IssueRow(
        id=r["id"],
        check_id=r["check_id"],
        subject=r["subject"],
        severity=r["severity"],
        message=r["message"],
        details=json.loads(r["details_json"]),
        first_seen_scan=r["first_seen_scan"],
        last_seen_scan=r["last_seen_scan"],
        resolved_scan=r["resolved_scan"],
        mbid_tagged=None if r["mbid_tagged"] is None else bool(r["mbid_tagged"]),
        album=r["album"],
    )


class Store:
    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False: the web app opens one Store per request, and FastAPI may run
        # a request's dependency and handler on different threadpool threads.
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._migrate()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _migrate(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        for index, script in enumerate(MIGRATIONS[version:], start=version + 1):
            with self.conn:
                self.conn.executescript(script)
                self.conn.execute(f"PRAGMA user_version = {index}")

    # --- File cache ---------------------------------------------------------------------

    def load_file_cache(self) -> dict[str, CachedFile]:
        return self._cached_files("SELECT path, size, mtime_ns, tags_json, error FROM files")

    def _cached_files(self, sql: str, params: Sequence[Any] = ()) -> dict[str, CachedFile]:
        out = {}
        for row in self.conn.execute(sql, params):
            tags = (
                {k: tuple(v) for k, v in json.loads(row["tags_json"]).items()}
                if row["tags_json"] is not None
                else None
            )
            out[row["path"]] = CachedFile(row["size"], row["mtime_ns"], tags, row["error"])
        return out

    def save_files(
        self, rows: Iterable[tuple[str, int, int, Mapping[str, Sequence[str]] | None, str | None]]
    ) -> None:
        """Upsert (path, size, mtime_ns, tags | None, error | None) rows."""
        now = utcnow()
        with self.conn:
            self.conn.executemany(
                """INSERT INTO files (path, size, mtime_ns, tags_json, error, read_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(path) DO UPDATE SET
                     size=excluded.size, mtime_ns=excluded.mtime_ns,
                     tags_json=excluded.tags_json, error=excluded.error,
                     read_at=excluded.read_at""",
                [
                    (
                        path,
                        size,
                        mtime,
                        json.dumps(tags, ensure_ascii=False) if tags is not None else None,
                        error,
                        now,
                    )
                    for path, size, mtime, tags, error in rows
                ],
            )

    def files_under(self, folder: str) -> dict[str, CachedFile]:
        """Cached files anywhere below a library-relative folder."""
        prefix = folder.rstrip("/") + "/"
        # substr, not LIKE: LIKE ignores ASCII letter case.
        return self._cached_files(
            "SELECT path, size, mtime_ns, tags_json, error FROM files WHERE substr(path, 1, ?) = ?",
            (len(prefix), prefix),
        )

    def files_in_folder(self, folder: str) -> dict[str, CachedFile]:
        """Cached files directly in a library-relative folder."""
        prefix = folder.rstrip("/") + "/"
        return {
            path: entry
            for path, entry in self.files_under(folder).items()
            if "/" not in path[len(prefix) :]
        }

    def delete_files(self, paths: Iterable[str]) -> None:
        with self.conn:
            self.conn.executemany("DELETE FROM files WHERE path = ?", [(p,) for p in paths])

    # --- Scans --------------------------------------------------------------------------

    def start_scan(self, library_path: str, reason: str | None = None) -> int:
        if reason is not None and reason not in SCAN_REASONS:
            raise ValueError(f"unknown scan reason: {reason!r}")
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO scans (started_at, status, library_path, reason)"
                " VALUES (?, 'running', ?, ?)",
                (utcnow(), library_path, reason),
            )
        return int(cur.lastrowid)

    def finish_scan(
        self, scan_id: int, status: str, error: str | None = None, **counts: int
    ) -> None:
        allowed = {
            "files_total",
            "files_read",
            "files_removed",
            "issues_open",
            "issues_new",
            "issues_resolved",
        }
        if unknown := counts.keys() - allowed:
            raise ValueError(f"unknown scan counters: {unknown}")
        sets = ", ".join(f"{k} = :{k}" for k in counts)
        with self.conn:
            self.conn.execute(
                f"UPDATE scans SET finished_at = :now, status = :status, error = :error"
                f"{', ' + sets if sets else ''} WHERE id = :id",
                {"now": utcnow(), "status": status, "error": error, "id": scan_id, **counts},
            )

    def recent_scans(
        self, limit: int = 20, offset: int = 0, *, hide_routine: bool = False
    ) -> list[sqlite3.Row]:
        """Newest first. `hide_routine`: leave out follow-up rescans (after renames, undo or
        MusicBrainz lookups) that completed without finding new issues."""
        where = f"WHERE NOT {_ROUTINE_SCAN}" if hide_routine else ""
        return self.conn.execute(
            f"SELECT * FROM scans {where} ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset)
        ).fetchall()

    def count_scans(self) -> tuple[int, int]:
        """(all scans, routine follow-up rescans) for the Scans page."""
        row = self.conn.execute(
            f"SELECT count(*), coalesce(sum({_ROUTINE_SCAN}), 0) FROM scans"
        ).fetchone()
        return int(row[0]), int(row[1])

    # --- Issues -------------------------------------------------------------------------

    def sync_issues(self, scan_id: int, issues: Iterable[Issue]) -> tuple[int, int, int]:
        """Record this scan's issues. Returns (open, new, resolved).

        Issues are identified by (check_id, subject). Ones seen before stay open with their
        original first_seen_scan; open ones not seen this scan are marked resolved.
        """
        current = {i.key: i for i in issues}  # last one wins if a check repeats a subject
        new = 0
        with self.conn:
            existing = {
                (r["check_id"], r["subject"]): r["id"]
                for r in self.conn.execute(
                    "SELECT id, check_id, subject FROM issues WHERE resolved_scan IS NULL"
                )
            }
            for key, issue in current.items():
                params = (
                    issue.severity.value,
                    issue.message,
                    json.dumps(issue.details, ensure_ascii=False, default=str),
                    issue.mbid_tagged,
                    issue.album,
                    scan_id,
                )
                if key in existing:
                    self.conn.execute(
                        "UPDATE issues SET severity=?, message=?, details_json=?, mbid_tagged=?,"
                        " album=?, last_seen_scan=? WHERE id=?",
                        (*params, existing[key]),
                    )
                else:
                    new += 1
                    self.conn.execute(
                        "INSERT INTO issues (check_id, subject, severity, message, details_json,"
                        " mbid_tagged, album, first_seen_scan, last_seen_scan)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (issue.check_id, issue.subject, *params[:5], scan_id, scan_id),
                    )
            gone = [issue_id for key, issue_id in existing.items() if key not in current]
            self.conn.executemany(
                "UPDATE issues SET resolved_scan = ? WHERE id = ?", [(scan_id, i) for i in gone]
            )
        return len(current), new, len(gone)

    def open_issues(
        self,
        filters: IssueFilter | None = None,
        *,
        limit: int | None = None,
        offset: int = 0,
        **filter_kwargs: Any,
    ) -> list[IssueRow]:
        """Open issues ordered by check and subject. Filter with an IssueFilter or its fields
        as keywords, e.g. `open_issues(check_id="tags.required")`."""
        where, params = (filters or IssueFilter(**filter_kwargs)).where()
        sql = f"SELECT * FROM issues WHERE {where} ORDER BY check_id, subject"
        if limit:
            sql += " LIMIT ? OFFSET ?"
            params += [limit, offset]
        return [_issue_row(r) for r in self.conn.execute(sql, params)]

    def open_issue_groups(
        self, filters: IssueFilter | None = None, *, limit: int | None = None, offset: int = 0
    ) -> list[IssueGroup]:
        """Open issues grouped by album folder, ordered by folder name (case-insensitive)."""
        where, params = (filters or IssueFilter()).where()
        sql = (
            f"SELECT {GROUP_KEY} AS grp, COUNT(*) AS n,"
            " MIN(CASE severity WHEN 'error' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END) AS sev,"
            " SUM(CASE WHEN mbid_tagged = 0 THEN 1 ELSE 0 END) AS untagged,"
            " group_concat(check_id, char(31)) AS checks"
            f" FROM issues WHERE {where} GROUP BY grp ORDER BY grp COLLATE NOCASE, grp"
        )
        if limit:
            sql += " LIMIT ? OFFSET ?"
            params += [limit, offset]
        groups = []
        for r in self.conn.execute(sql, params):
            checks: dict[str, int] = {}
            for check_id in sorted(r["checks"].split(chr(31))):
                checks[check_id] = checks.get(check_id, 0) + 1
            groups.append(
                IssueGroup(
                    key=r["grp"],
                    count=r["n"],
                    worst_severity=("error", "warning", "info")[r["sev"]],
                    checks=checks,
                    untagged=r["untagged"],
                )
            )
        return groups

    def count_open_issue_groups(self, filters: IssueFilter | None = None) -> int:
        where, params = (filters or IssueFilter()).where()
        return self.conn.execute(
            f"SELECT COUNT(DISTINCT {GROUP_KEY}) FROM issues WHERE {where}", params
        ).fetchone()[0]

    def rename_candidates(self, filters: IssueFilter | None = None) -> list[str]:
        """Album folders matching `filters` that have proposed renames (open
        path.track_location issues, or album.cover_file ones with a new file name), all on
        MBID-tagged files: the albums whose cards offer *Preview renames*. Ordered like the
        album cards."""
        where, params = (filters or IssueFilter()).where()
        return [
            r[0]
            for r in self.conn.execute(
                "SELECT album FROM issues WHERE resolved_scan IS NULL"
                " AND (check_id = 'path.track_location' OR (check_id = 'album.cover_file'"
                " AND json_extract(details_json, '$.expected') IS NOT NULL))"
                " AND album IS NOT NULL"
                f" AND album IN (SELECT {GROUP_KEY} FROM issues WHERE {where})"
                " GROUP BY album HAVING SUM(CASE WHEN mbid_tagged = 0 THEN 1 ELSE 0 END) = 0"
                " ORDER BY album COLLATE NOCASE, album",
                params,
            )
        ]

    def open_issues_in_groups(
        self, keys: Sequence[str], filters: IssueFilter | None = None
    ) -> dict[str, list[IssueRow]]:
        """The open issues (matching `filters`) of the given groups, by group key."""
        if not keys:
            return {}
        where, params = (filters or IssueFilter()).where()
        marks = ",".join("?" * len(keys))
        rows = self.conn.execute(
            f"SELECT * FROM issues WHERE {where} AND {GROUP_KEY} IN ({marks})"
            " ORDER BY check_id, subject",
            [*params, *keys],
        )
        out: dict[str, list[IssueRow]] = {key: [] for key in keys}
        for r in rows:
            out[r["album"] or r["subject"]].append(_issue_row(r))
        return out

    def count_open_issues(self, filters: IssueFilter | None = None, **filter_kwargs: Any) -> int:
        where, params = (filters or IssueFilter(**filter_kwargs)).where()
        return self.conn.execute(f"SELECT COUNT(*) FROM issues WHERE {where}", params).fetchone()[0]

    def open_issue_counts(self) -> dict[tuple[str, str], int]:
        """{(check_id, severity): count} for open issues."""
        return {
            (r["check_id"], r["severity"]): r["n"]
            for r in self.conn.execute(
                "SELECT check_id, severity, COUNT(*) AS n FROM issues"
                " WHERE resolved_scan IS NULL GROUP BY check_id, severity"
            )
        }

    def open_issue_artists(self, filters: IssueFilter | None = None) -> list[tuple[str, int]]:
        """(artist folder, open issue count) pairs among issues matching `filters`, by folder
        name. Library-level subjects (no '/') count as their own name, e.g. a loose file."""
        where, params = (filters or IssueFilter()).where()
        return [
            (r["artist"], r["n"])
            for r in self.conn.execute(
                "SELECT substr(subject, 1, instr(subject || '/', '/') - 1) AS artist,"
                f" COUNT(*) AS n FROM issues WHERE {where}"
                " GROUP BY artist ORDER BY artist COLLATE NOCASE",
                params,
            )
        ]

    def open_issue_checks(self, filters: IssueFilter | None = None) -> dict[str, int]:
        """{check_id: open issue count} among issues matching `filters`."""
        where, params = (filters or IssueFilter()).where()
        return {
            r["check_id"]: r["n"]
            for r in self.conn.execute(
                f"SELECT check_id, COUNT(*) AS n FROM issues WHERE {where} GROUP BY check_id",
                params,
            )
        }

    def file_count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]

    def library_file_rows(self) -> list[sqlite3.Row]:
        """Every cached file with the few tags the library list shows (first values; NULL
        when absent) and whether it was readable."""
        keys = ("albumartist", "artist", "album", "date", "musicbrainz_albumid")
        tags = ", ".join(f"json_extract(tags_json, '$.{k}[0]') AS {k}" for k in keys)
        return self.conn.execute(
            f"SELECT path, tags_json IS NULL AS unreadable, {tags} FROM files"
        ).fetchall()

    def file_tags(self, keys: Sequence[str]) -> dict[str, dict[str, tuple[str, ...]] | None]:
        """{path: {tag: values}} of every cached file, for just these tags (None = unreadable).
        Much cheaper than load_file_cache when only a few tags are needed."""
        cols = ", ".join(f"json_extract(tags_json, '$.{k}')" for k in keys)
        out: dict[str, dict[str, tuple[str, ...]] | None] = {}
        for path, unreadable, *values in self.conn.execute(
            f"SELECT path, tags_json IS NULL, {cols} FROM files"
        ):
            out[path] = (
                None
                if unreadable
                else {k: tuple(json.loads(v)) for k, v in zip(keys, values, strict=True) if v}
            )
        return out

    def open_issues_by_album(self) -> dict[str, int]:
        """{album folder: open issue count}, for issues that belong to an album."""
        return dict(
            self.conn.execute(
                "SELECT album, COUNT(*) FROM issues WHERE resolved_scan IS NULL"
                " AND album IS NOT NULL GROUP BY album"
            ).fetchall()
        )

    def open_issue_albums(self, severities: Sequence[str]) -> dict[str, int]:
        """{album folder: open issues} for albums with open issues of these severities."""
        if not severities:
            return {}
        marks = ", ".join("?" * len(severities))
        return dict(
            self.conn.execute(
                "SELECT album, COUNT(*) FROM issues WHERE resolved_scan IS NULL"
                f" AND album IS NOT NULL AND severity IN ({marks}) GROUP BY album",
                tuple(severities),
            ).fetchall()
        )

    # --- MusicBrainz release cache ------------------------------------------------------

    def library_release_ids(self) -> set[str]:
        """Release MBIDs (lower-case, valid) tagged on the library's files."""
        rows = self.conn.execute(
            "SELECT DISTINCT lower(json_extract(tags_json, '$.musicbrainz_albumid[0]'))"
            " FROM files WHERE tags_json IS NOT NULL"
        )
        return {r[0] for r in rows if r[0] and is_mbid(r[0])}

    def mb_releases_due(self, now: str) -> list[str]:
        """The library's releases to look up: never fetched first, then refreshes due by
        `now` (oldest first)."""
        cached = {
            r["mbid"]: r["refresh_after"]
            for r in self.conn.execute("SELECT mbid, refresh_after FROM mb_releases")
        }
        ids = self.library_release_ids()
        missing = sorted(ids - cached.keys())
        due = sorted((cached[m], m) for m in ids & cached.keys() if cached[m] <= now)
        return missing + [m for _, m in due]

    def save_mb_release(
        self, mbid: str, data: Mapping[str, Any] | None, refresh_after: str
    ) -> None:
        blob = zlib.compress(json.dumps(data, ensure_ascii=False).encode()) if data else None
        with self.conn:
            self.conn.execute(
                "INSERT INTO mb_releases (mbid, fetched_at, refresh_after, data)"
                " VALUES (?, ?, ?, ?) ON CONFLICT(mbid) DO UPDATE SET"
                " fetched_at=excluded.fetched_at, refresh_after=excluded.refresh_after,"
                " data=excluded.data",
                (mbid.lower(), utcnow(), refresh_after, blob),
            )

    def mb_releases(self, mbids: Iterable[str] | None = None) -> dict[str, dict | None]:
        """Cached lookups by MBID: the release JSON, or None when MusicBrainz has none.
        Releases never looked up are absent."""
        sql, params = "SELECT mbid, data FROM mb_releases", []
        if mbids is not None:
            params = sorted({m.lower() for m in mbids})
            sql += f" WHERE mbid IN ({','.join('?' * len(params))})"
        return {
            r["mbid"]: json.loads(zlib.decompress(r["data"])) if r["data"] is not None else None
            for r in self.conn.execute(sql, params)
        }

    def mb_release_fetched_at(self, mbids: Iterable[str]) -> dict[str, str]:
        """When each of these releases was last looked up (absent: never)."""
        params = sorted({m.lower() for m in mbids})
        rows = self.conn.execute(
            "SELECT mbid, fetched_at FROM mb_releases"
            f" WHERE mbid IN ({','.join('?' * len(params))})",
            params,
        )
        return {r["mbid"]: r["fetched_at"] for r in rows}

    def prune_mb_cache(self, max_fraction: float = 0.1, min_allowed: int = 20) -> int:
        """Remove cached releases no longer tagged on any file (the album was retagged to
        another release, or deleted). Returns how many were removed. Does nothing when more
        than `max_fraction` of the cache (at least `min_allowed`) would go: that looks like a
        missing or half-scanned library, and refetching it all would load MusicBrainz for
        nothing. Release group browses (6d) are kept: they're fetched only on request."""
        ids = self.library_release_ids()
        cached = [r[0] for r in self.conn.execute("SELECT mbid FROM mb_releases")]
        orphans = [m for m in cached if m not in ids]
        if not ids or not orphans or len(orphans) > max(min_allowed, max_fraction * len(cached)):
            return 0
        with self.conn:
            self.conn.executemany("DELETE FROM mb_releases WHERE mbid = ?", ((m,) for m in orphans))
        return len(orphans)

    def save_mb_release_group(self, mbid: str, data: Mapping[str, Any]) -> None:
        blob = zlib.compress(json.dumps(data, ensure_ascii=False).encode())
        with self.conn:
            self.conn.execute(
                "INSERT INTO mb_release_groups (mbid, fetched_at, data) VALUES (?, ?, ?)"
                " ON CONFLICT(mbid) DO UPDATE SET fetched_at=excluded.fetched_at,"
                " data=excluded.data",
                (mbid.lower(), utcnow(), blob),
            )

    def mb_release_group(self, mbid: str) -> tuple[dict, str] | None:
        """A cached release group browse and when it was fetched; None if never looked up."""
        row = self.conn.execute(
            "SELECT fetched_at, data FROM mb_release_groups WHERE mbid = ?", (mbid.lower(),)
        ).fetchone()
        return (json.loads(zlib.decompress(row["data"])), row["fetched_at"]) if row else None

    def mb_release_group_ids(self) -> dict[str, str]:
        """{release group MBID: fetched_at} of every cached release group browse."""
        rows = self.conn.execute("SELECT mbid, fetched_at FROM mb_release_groups")
        return {r["mbid"]: r["fetched_at"] for r in rows}

    def save_mb_lookup(self, kind: str, key: str, data: Mapping[str, Any] | None) -> None:
        """Cache a per-track lookup (kind 'recording' or 'isrc'); None = not found."""
        blob = zlib.compress(json.dumps(data, ensure_ascii=False).encode()) if data else None
        with self.conn:
            self.conn.execute(
                "INSERT INTO mb_lookups (kind, key, fetched_at, data) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(kind, key) DO UPDATE SET fetched_at=excluded.fetched_at,"
                " data=excluded.data",
                (kind, key, utcnow(), blob),
            )

    def mb_lookups(
        self, keys: Iterable[tuple[str, str]]
    ) -> dict[tuple[str, str], tuple[dict | None, str]]:
        """Cached per-track lookups by (kind, key): (data or None if not found, fetched_at).
        Keys never looked up are absent."""
        found = {}
        for kind, key in set(keys):
            row = self.conn.execute(
                "SELECT fetched_at, data FROM mb_lookups WHERE kind = ? AND key = ?", (kind, key)
            ).fetchone()
            if row:
                data = json.loads(zlib.decompress(row["data"])) if row["data"] else None
                found[kind, key] = (data, row["fetched_at"])
        return found

    def mb_cache_counts(self) -> tuple[int, int]:
        """(library releases cached, library releases) for the dashboard."""
        ids = self.library_release_ids()
        cached = {r[0] for r in self.conn.execute("SELECT mbid FROM mb_releases")}
        return len(ids & cached), len(ids)

    # --- Rename journal -----------------------------------------------------------------

    def start_rename_batch(self, album: str, origin: str | None = None) -> int:
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO rename_batches (album, created_at, status, origin)"
                " VALUES (?, ?, 'running', ?)",
                (album, utcnow(), origin),
            )
        return int(cur.lastrowid)

    def record_rename(self, batch_id: int, kind: str, src: str, dst: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO rename_moves (batch_id, kind, src, dst) VALUES (?, ?, ?, ?)",
                (batch_id, kind, src, dst),
            )

    def mark_rename_undone(self, move_id: int) -> None:
        with self.conn:
            self.conn.execute("UPDATE rename_moves SET undone = 1 WHERE id = ?", (move_id,))

    def finish_rename_batch(self, batch_id: int, status: str, error: str | None = None) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE rename_batches SET status = ?, error = ?, finished_at = ? WHERE id = ?",
                (status, error, utcnow(), batch_id),
            )

    def rename_batch(self, batch_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM rename_batches WHERE id = ?", (batch_id,)
        ).fetchone()

    def rename_batches(self, limit: int = 50) -> list[sqlite3.Row]:
        """Recent batches, newest first, with how many tracks each moved."""
        return self.conn.execute(
            "SELECT b.*, (SELECT COUNT(*) FROM rename_moves m WHERE m.batch_id = b.id"
            " AND m.kind = 'file') AS tracks, (SELECT COUNT(*) FROM rename_moves m"
            " WHERE m.batch_id = b.id AND m.kind = 'cover') AS covers"
            " FROM rename_batches b ORDER BY b.id DESC LIMIT ?",
            (limit,),
        ).fetchall()

    def rename_moves(self, batch_id: int, *, pending_only: bool = False) -> list[sqlite3.Row]:
        """A batch's moves in the order they were made."""
        sql = "SELECT * FROM rename_moves WHERE batch_id = ?"
        if pending_only:
            sql += " AND undone = 0"
        return self.conn.execute(sql + " ORDER BY id", (batch_id,)).fetchall()

    # --- Secondary library ----------------------------------------------------------------

    def secondary_exclusions(self) -> list[Exclusion]:
        return [
            Exclusion(r["kind"], r["key"], r["label"], r["id"])
            for r in self.conn.execute(
                "SELECT id, kind, key, label FROM secondary_exclusions ORDER BY kind, label, key"
            )
        ]

    def add_secondary_exclusions(self, exclusions: Iterable[Exclusion]) -> int:
        """Save rules (ones already saved are skipped); returns how many were new."""
        now = utcnow()
        with self.conn:
            cursor = self.conn.executemany(
                "INSERT OR IGNORE INTO secondary_exclusions (kind, key, label, created_at)"
                " VALUES (?, ?, ?, ?)",
                [(e.kind, e.key, e.label, now) for e in exclusions],
            )
        return cursor.rowcount

    def delete_secondary_exclusion(self, exclusion_id: int) -> bool:
        with self.conn:
            cursor = self.conn.execute(
                "DELETE FROM secondary_exclusions WHERE id = ?", (exclusion_id,)
            )
        return cursor.rowcount > 0

    def start_secondary_sync(self, trigger: str) -> int:
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO secondary_syncs (started_at, status, trigger)"
                " VALUES (?, 'running', ?)",
                (utcnow(), trigger),
            )
        return int(cur.lastrowid)

    def record_secondary_op(self, sync_id: int, kind: str, path: str, src: str = "") -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO secondary_ops (sync_id, kind, path, src) VALUES (?, ?, ?, ?)",
                (sync_id, kind, path, src),
            )

    def finish_secondary_sync(self, sync_id: int, status: str, error: str | None = None) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE secondary_syncs SET status = ?, error = ?, finished_at = ? WHERE id = ?",
                (status, error, utcnow(), sync_id),
            )

    def secondary_syncs(self, limit: int = 20) -> list[sqlite3.Row]:
        """Recent syncs, newest first, with how many changes each made (folders created
        along the way not counted)."""
        return self.conn.execute(
            "SELECT s.*, (SELECT COUNT(*) FROM secondary_ops o WHERE o.sync_id = s.id"
            " AND o.kind != 'mkdir') AS changes FROM secondary_syncs s ORDER BY s.id DESC LIMIT ?",
            (limit,),
        ).fetchall()

    def secondary_ops(self, sync_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM secondary_ops WHERE sync_id = ? ORDER BY id", (sync_id,)
        ).fetchall()
