"""Command line interface: `tagdrifter scan | issues | rename | refresh | releases | secondary |
triage | checks | scans | serve | hash-password`."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path

from . import __version__, library, secondary, triage
from .checks import REGISTRY
from .checks.builtin_musicbrainz import DEFAULT_TOLERANCE_SECONDS
from .config import Settings, load_settings
from .core import is_mbid
from .core.secondary import EXCLUSION_KINDS, Exclusion, normalize_extension, plan_fingerprint
from .db import IssueFilter, Store
from .musicbrainz import client_for, lookup_release_groups, refresh_releases
from .renamer import RenameError, apply_albums, library_writable, plan_albums
from .scanner import ScanProgress, run_scan
from .secondary_write import SyncError, apply_sync


class StatusLine:
    """A self-overwriting status line on a terminal; sparse plain lines when piped."""

    def __init__(self) -> None:
        self.tty = sys.stderr.isatty()
        self.interval = 0.2 if self.tty else 10.0
        self._last = 0.0
        self._width = 0

    def update(self, text: str, *, force: bool = False) -> None:
        now = time.monotonic()
        if (not force or not self.tty) and now - self._last < self.interval:
            return
        self._last = now
        if self.tty:
            try:
                columns = os.get_terminal_size(sys.stderr.fileno()).columns
            except OSError:
                columns = 120
            text = text[: max(20, columns - 1)]
            sys.stderr.write("\r" + text.ljust(self._width))
            sys.stderr.flush()
            self._width = len(text)
        else:
            print(text, file=sys.stderr, flush=True)

    def clear(self) -> None:
        if self.tty and self._width:
            sys.stderr.write("\r" + " " * self._width + "\r")
            sys.stderr.flush()
            self._width = 0


def fmt_duration(seconds: float) -> str:
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m{s:02d}s" if h else f"{m}m{s:02d}s"


def _progress_printer(status: StatusLine):
    phase_started: dict[str, float] = {}
    last_phase = [""]

    def on_progress(p: ScanProgress) -> None:
        now = time.monotonic()
        phase_started.setdefault(p.phase, now)
        changed = p.phase != last_phase[0]
        last_phase[0] = p.phase
        elapsed = now - phase_started[p.phase]
        if p.phase == "discover":
            text = f"Discovering… {p.done:,} audio files ({fmt_duration(elapsed)}) · {p.current}"
        elif p.phase == "read":
            if p.total == 0:
                text = "Reading tags… nothing changed since the last scan"
            else:
                rate = p.done / elapsed if elapsed > 0 else 0
                eta = fmt_duration((p.total - p.done) / rate) if rate else "?"
                text = (
                    f"Reading tags {p.done:,}/{p.total:,} ({p.done / p.total:.0%}) · "
                    f"{rate:.0f}/s · ETA {eta} · {p.current}"
                )
        elif p.phase == "check":
            text = f"Checking {p.done:,}/{p.total:,} artists · {p.current}"
        else:
            text = "Saving results…"
        status.update(text, force=changed or p.done == p.total)

    return on_progress


# --- Commands ---------------------------------------------------------------------------


def cmd_scan(settings: Settings, args: argparse.Namespace) -> int:
    print(
        f"Scanning {settings.library_path} "
        f"(case {'sensitive' if settings.case_sensitive else 'insensitive'}, "
        f"database {settings.database_path})",
        file=sys.stderr,
    )
    status = StatusLine()
    with Store(settings.database_path) as store:
        try:
            result = run_scan(
                settings,
                store,
                _progress_printer(status),
                full=args.full,
                reason=getattr(args, "reason", "cli"),
            )
        except KeyboardInterrupt:
            status.clear()
            print(
                "Scan cancelled. Tags read so far are saved; the next scan resumes from there.",
                file=sys.stderr,
            )
            return 130
        status.clear()
        print(
            f"Scan #{result.scan_id} finished in {fmt_duration(result.duration)}: "
            f"{result.files_total:,} audio files, {result.files_read:,} read, "
            f"{result.files_removed:,} removed since last scan."
        )
        print(
            f"Issues: {result.issues_open:,} open "
            f"({result.issues_new:,} new, {result.issues_resolved:,} resolved)."
        )
        for err in result.check_errors[:10]:
            print(f"  check error: {err}", file=sys.stderr)
        _print_counts(store)
    return 0


def _print_counts(store: Store) -> None:
    counts = store.open_issue_counts()
    if not counts:
        return
    by_check: Counter[str] = Counter()
    severity: dict[str, str] = {}
    for (check_id, sev), n in counts.items():
        by_check[check_id] += n
        severity[check_id] = sev
    width = max(len(c) for c in by_check)
    print()
    for check_id, n in sorted(by_check.items(), key=lambda kv: (-kv[1], kv[0])):
        print(f"  {check_id:<{width}}  {n:>6,}  {severity[check_id]}")


def cmd_issues(settings: Settings, args: argparse.Namespace) -> int:
    with Store(settings.database_path) as store:
        rows = store.open_issues(
            check_id=args.check,
            path_prefix=args.path,
            severity=args.severity,
            mbid_tagged=None if args.mbid is None else args.mbid == "yes",
            limit=None if args.json else args.limit,
        )
        if args.json:
            json.dump(
                [
                    {
                        "id": r.id,
                        "check": r.check_id,
                        "severity": r.severity,
                        "subject": r.subject,
                        "message": r.message,
                        "details": r.details,
                        "mbid_tagged": r.mbid_tagged,
                        "first_seen_scan": r.first_seen_scan,
                    }
                    for r in rows
                ],
                sys.stdout,
                ensure_ascii=False,
                indent=2,
            )
            print()
            return 0
        if not rows:
            print("No open issues match.")
            return 0
        current = None
        for r in rows:
            if r.check_id != current:
                current = r.check_id
                print(f"\n== {current} ==")
            untrusted = " (no MBIDs)" if r.mbid_tagged is False else ""
            print(f"[{r.severity}] {r.subject}{untrusted}\n    {r.message}")
        if args.limit and len(rows) == args.limit:
            print(
                f"\n(showing first {args.limit}; use --limit 0 for all, or filter with "
                "--check/--path/--severity/--mbid)"
            )
    return 0


def cmd_rename(settings: Settings, args: argparse.Namespace) -> int:
    """Preview, then apply, the proposed renames of many albums: the same plans as the web
    UI's bulk rename, one journal batch per album (undo them on the Renames page)."""
    with Store(settings.database_path) as store:
        albums = args.album or store.rename_candidates(
            IssueFilter(check_id=args.check, path_prefix=args.artist)
        )
        if not albums:
            print("No albums with proposed renames match.")
            return 0
        print(f"Planning {len(albums):,} album{'s' * (len(albums) != 1)}…", file=sys.stderr)
        plans = plan_albums(settings, store, albums)
        ok = [p for p in plans if p.ok]
        for plan in plans:
            if not plan.ok:
                print(f"skip  {plan.album}")
                for problem in plan.problems:
                    print(f"        {problem}")
        for plan in ok:
            folder = f" -> {plan.moves[0].dst}" if plan.moves[0].kind == "folder" else ""
            n = plan.track_count
            print(f"ok    {plan.album}{folder} ({n} track{'s' * (n != 1)})")
            if args.dry_run:
                for m in plan.moves:
                    print(f"        {m.kind:<7} {m.src}\n                -> {m.dst}")
        tracks = sum(p.track_count for p in ok)
        print(
            f"\n{len(ok):,} album{'s' * (len(ok) != 1)} to rename ({tracks:,} tracks), "
            f"{len(plans) - len(ok):,} skipped."
        )
        if args.dry_run or not ok:
            return 0
        if not settings.fix_enabled:
            print("error: renaming is off; set TAGDRIFTER_FIX=true or [fix] enabled = true.",
                  file=sys.stderr)  # fmt: skip
            return 2
        if not library_writable(settings):
            print(f"error: {settings.library_path} is read-only.", file=sys.stderr)
            return 2
        if not args.yes:
            if not sys.stdin.isatty():
                print("error: pass --yes to rename without a prompt.", file=sys.stderr)
                return 2
            if input("Rename them? [y/N] ").strip().lower() not in ("y", "yes"):
                return 1
        status = StatusLine()
        stop = threading.Event()
        previous = signal.signal(signal.SIGINT, lambda *_: stop.set())  # finish the album
        try:
            result = apply_albums(
                settings,
                store,
                [(p.album, p.fingerprint) for p in ok],
                progress=lambda done, total, album: status.update(
                    f"Renaming {min(done + 1, total)}/{total} · {album}", force=True
                ),
                stop=stop,
            )
        finally:
            signal.signal(signal.SIGINT, previous)
            status.clear()
        for album, why in result.failed:
            print(f"failed  {album}: {why}", file=sys.stderr)
        print(
            f"Renamed {len(result.applied):,} album{'s' * (len(result.applied) != 1)} "
            f"({result.moved:,} changes); {len(result.failed):,} failed, "
            f"{len(result.skipped):,} not attempted."
        )
    if result.applied and not args.no_scan:
        rescan = argparse.Namespace(full=False, reason="rename")
        return cmd_scan(settings, rescan) or (1 if result.failed else 0)
    return 1 if result.failed else 0


def cmd_refresh(settings: Settings, args: argparse.Namespace) -> int:
    """Look albums' releases up on MusicBrainz again now (after editing them there), then
    rescan. One request per release; releases fetched minutes ago are skipped."""
    if not settings.musicbrainz_enabled:
        print("error: MusicBrainz lookups are off; set [musicbrainz] enabled = true.",
              file=sys.stderr)  # fmt: skip
        return 2
    ids: list[str] = []
    with Store(settings.database_path) as store:
        for target in args.target:
            if is_mbid(target):
                ids.append(target.lower())
                continue
            album = library.album_detail(store, target)
            if album is None or not album.releases:
                print(f"error: {target}: not an album folder with a release MBID (as of the "
                      "last scan), nor a release MBID.", file=sys.stderr)  # fmt: skip
                return 2
            ids += [r.id for r in album.releases]
        result = refresh_releases(store, client_for(settings), ids)
    print(
        f"{result.fetched} looked up, {result.not_found} not found on MusicBrainz, "
        f"{result.skipped} skipped (looked up minutes ago)."
    )
    if result.error:
        print(f"error: {result.error}", file=sys.stderr)
    if result.changed and not args.no_scan:
        rescan = argparse.Namespace(full=False, reason="musicbrainz")
        return cmd_scan(settings, rescan) or (1 if result.error else 0)
    return 1 if result.error else 0


def cmd_releases(settings: Settings, args: argparse.Namespace) -> int:
    """Albums tagged with a release that has a release comment, and the release of the same
    release group without one that fits the files as well (library.release_suggestions).
    `--lookup` first browses the release groups never looked up."""
    options = settings.options_for("mb.duration")
    tolerance = round(1000 * float(options.get("tolerance_seconds", DEFAULT_TOLERANCE_SECONDS)))
    error = None
    with Store(settings.database_path) as store:
        found = library.release_suggestions(store, tolerance)
        pending = sorted({s.group_id for s in found if s.status == "pending"})
        if args.lookup and pending:
            if not settings.musicbrainz_enabled:
                print("error: MusicBrainz lookups are off; set [musicbrainz] enabled = true.",
                      file=sys.stderr)  # fmt: skip
                return 2
            print(f"Looking up {len(pending)} release groups…", file=sys.stderr)
            stop = threading.Event()
            try:
                result = lookup_release_groups(store, client_for(settings), pending, stop=stop)
            except KeyboardInterrupt:
                stop.set()
                return 130
            error = result.error
            found = library.release_suggestions(store, tolerance)
    shown = [s for s in found if not args.show or s.status == args.show]
    if args.json:
        print(json.dumps([_suggestion_json(s) for s in shown], ensure_ascii=False, indent=2))
    else:
        for s in shown:
            print(s.folder)
            print(f"  tagged:    {s.current.id}  ({s.comment})")
            if s.suggested:
                print(f"  suggested: {s.suggested.release.id}  {s.suggested.label}")
                if s.recordings_differ:
                    print(f"             {s.recordings_differ} file(s) would get another "
                          "recording MBID")  # fmt: skip
            elif s.status == "keep":
                print("  keep:      no release without a comment fits as well")
            else:
                print("  release group not looked up yet (--lookup)")
        counts = Counter(s.status for s in found)
        print(
            f"{counts['suggested']} suggested, {counts['keep']} keep, "
            f"{counts['pending']} not looked up, of {len(found)} albums with a release comment.",
            file=sys.stderr,
        )
    if error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


def _suggestion_json(s: library.ReleaseSuggestion) -> dict:
    return {
        "folder": s.folder,
        "status": s.status,
        "tagged": {"id": s.current.id, "comment": s.comment},
        "suggested": (
            {
                "id": s.suggested.release.id,
                "label": s.suggested.label,
                "url": s.suggested.url,
                "recordings_differ": s.recordings_differ,
            }
            if s.suggested
            else None
        ),
    }


def cmd_triage(settings: Settings, args: argparse.Namespace) -> int:
    """Show what triage would do with the triage folder; with --apply, move the albums that
    are ready (and those named with --confirm). Releases it waits for are looked up first
    when MusicBrainz lookups are on."""
    if settings.triage_path is None:
        print("error: no triage folder is set; set [triage] path or TAGDRIFTER_TRIAGE.",
              file=sys.stderr)  # fmt: skip
        return 2
    try:
        triage.validate_settings(settings)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    with Store(settings.database_path) as store:
        plan = triage.plan_triage(settings, store)
        lookups = [a.release_mbid for a in plan.albums if a.needs_lookup]
        if lookups:
            print(f"Looking up {len(lookups)} release{'s' * (len(lookups) != 1)} on MusicBrainz…",
                  file=sys.stderr)  # fmt: skip
            result = refresh_releases(store, client_for(settings), lookups)
            if result.error:
                print(f"error: {result.error}", file=sys.stderr)
            plan = triage.plan_triage(settings, store)
        for problem in plan.status.problems:
            print(f"error: {problem}", file=sys.stderr)
        if not plan.status.ok:
            return 2
        for warning in plan.status.warnings:
            print(f"note: {warning}", file=sys.stderr)
        confirmed = {k.lower() for k in args.confirm or ()}
        for album in plan.albums:
            target = f" -> {album.target}" if album.target else ""
            print(f"{album.status:<8} {album.label}{target}  [{album.key}]")
            for line in album.problems + album.waiting + album.reasons:
                print(f"           {line}")
            for f in album.issues:
                print(f"           {f.severity}: {f.where}: {f.message} ({f.check_id})")
            for line in album.remarks:
                print(f"           {line}")
        movable = [
            a
            for a in plan.albums
            if a.status == triage.READY or (a.status == triage.CONFIRM and a.key in confirmed)
        ]
        if not plan.albums:
            print("The triage folder has no audio files.")
        if not args.apply or not movable:
            return 0
        if plan.status.warnings:
            print("error: nothing can be moved (see the notes above).", file=sys.stderr)
            return 2
        moved = failed = 0
        for album in movable:
            try:
                result = triage.move_album(settings, store, album)
            except RenameError as exc:
                print(f"failed  {album.label}: {exc}", file=sys.stderr)
                failed += 1
                if exc.partial:
                    break
                continue
            print(f"moved   {album.label} -> {result.target}")
            moved += 1
        print(f"Moved {moved:,} album{'s' * (moved != 1)}; {failed:,} failed.")
    if moved and not args.no_scan:
        rescan = argparse.Namespace(full=False, reason="triage")
        return cmd_scan(settings, rescan) or (1 if failed else 0)
    return 1 if failed else 0


def cmd_checks(settings: Settings, args: argparse.Namespace) -> int:
    width = max(len(c) for c in REGISTRY)
    for check_id, cls in sorted(REGISTRY.items()):
        state = "disabled" if check_id in settings.disabled_checks else "enabled "
        print(
            f"{check_id:<{width}}  {state}  {cls.scope.value:<7}  {cls.severity.value:<7}  "
            f"{cls.description}"
        )
    return 0


def cmd_serve(settings: Settings, args: argparse.Namespace) -> int:
    import uvicorn  # imported lazily: only the web UI needs it

    from .web import create_app

    try:
        app = create_app(settings)
    except ValueError as exc:  # e.g. an invalid scan schedule
        print(f"error: {exc}", file=sys.stderr)
        return 2
    # Show the app's own log lines (scheduled scans, scan results) next to uvicorn's.
    logging.basicConfig(
        level=args.log_level.upper(), format="%(levelname)-9s %(name)s: %(message)s"
    )
    if args.log_level != "debug":
        logging.getLogger("apscheduler").setLevel(logging.WARNING)  # job bookkeeping noise
    print(
        f"Tag Drifter UI on http://{args.host}:{args.port} "
        f"(library {settings.library_path}, database {settings.database_path})",
        file=sys.stderr,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)
    return 0


def cmd_hash_password(settings: Settings, args: argparse.Namespace) -> int:
    import getpass

    from .web.auth import hash_password

    if args.stdin:  # e.g. `echo -n secret | tagdrifter hash-password --stdin`
        # Windows PowerShell 5.1 prefixes piped text with a byte-order mark.
        password = sys.stdin.readline().rstrip("\r\n").removeprefix("﻿")
    else:
        password = getpass.getpass("Password: ")
        if password != getpass.getpass("Again: "):
            print("error: the passwords don't match", file=sys.stderr)
            return 1
    if len(password) < 8:
        print("error: use at least 8 characters", file=sys.stderr)
        return 1
    print(hash_password(password))
    print(
        "Set this as TAGDRIFTER_PASSWORD_HASH (or [web] password_hash in config.toml).",
        file=sys.stderr,
    )
    return 0


def cmd_scans(settings: Settings, args: argparse.Namespace) -> int:
    with Store(settings.database_path) as store:
        rows = store.recent_scans(args.limit)
    if not rows:
        print("No scans yet.")
    for r in rows:
        print(
            f"#{r['id']:<4} {r['started_at']}  {r['status']:<9}  files {r['files_total']:>6,}  "
            f"read {r['files_read']:>6,}  issues {r['issues_open']:>5,} "
            f"(+{r['issues_new']}, -{r['issues_resolved']})"
        )
    return 0


def cmd_secondary(settings: Settings, args: argparse.Namespace) -> int:
    """What keeping the secondary library in step would change, and its exclusions; with
    --apply, make those changes (needs [secondary] sync). Otherwise it only reads, except
    --save and --exclude-type, which save exclusions (to the database)."""
    if settings.secondary_path is None:
        print("error: no secondary library is set; set [secondary] path or "
              "TAGDRIFTER_SECONDARY.", file=sys.stderr)  # fmt: skip
        return 2
    secondary.validate_settings(settings)
    with Store(settings.database_path) as store:
        if args.exclude_type:
            try:
                exts = [normalize_extension(e) for e in args.exclude_type]
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
            added = store.add_secondary_exclusions(Exclusion("extension", e, e) for e in exts)
            print(f"Saved {added:,} exclusion{'s' * (added != 1)} ({', '.join(exts)}).")
            return 0
        result = secondary.analyze(settings, store)
        print(f"Secondary library: {settings.secondary_path}")
        for problem in result.status.problems:
            print(f"error: {problem}", file=sys.stderr)
        if not result.status.ok:
            return 2
        for warning in result.status.warnings:
            print(f"note: {warning}")

        def listing(title: str, rows: list[str]) -> None:
            if not rows:
                return
            print(f"\n{title} ({len(rows):,}):")
            for row in rows[: args.limit]:
                print(f"  {row}")
            if args.limit and len(rows) > args.limit:
                print(f"  … {len(rows) - args.limit:,} more (--limit 0 lists all)")

        def rule_row(rule: Exclusion, files: int, folder: str) -> str:
            where = f", {folder}" if folder else ", anywhere" if rule.kind == "extension" else ""
            kind = EXCLUSION_KINDS[rule.kind]
            return f"{kind:<13} {rule.label}  ({files:,} files{where})  [{rule.key}]"

        if args.propose:
            proposals = result.proposals
            listing(
                "Exclusions that describe what the secondary leaves out now",
                [rule_row(p.exclusion, p.files, p.folder) for p in proposals],
            )
            if not proposals:
                print("Every library audio file is linked or excluded; nothing to propose.")
                return 0
            if not args.save:
                print("\nSave them with --save.")
                return 0
            if not args.yes:
                if not sys.stdin.isatty():
                    print("error: pass --yes to save without a prompt.", file=sys.stderr)
                    return 2
                if input("Save these exclusions? [y/N] ").strip().lower() not in ("y", "yes"):
                    return 1
            added = store.add_secondary_exclusions(p.exclusion for p in proposals)
            print(f"Saved {added:,} exclusion{'s' * (added != 1)}.")
            return 0

    plan = result.plan
    assert plan is not None
    listing(
        "Exclusions",
        [rule_row(v.rule, v.files, v.folder) for v in result.rules],
    )
    if settings.secondary_exclude_issues in secondary.ISSUE_SEVERITIES:
        listing(
            "Albums left out for open issues",
            [f"{a.folder}  ({a.issues:,} issues, {a.files:,} files)" for a in result.issue_albums],
        )
    print(
        f"\nLibrary: {result.main_files:,} files, {result.excluded:,} excluded; "
        f"{plan.unchanged:,} linked in place."
    )
    if result.unscanned:
        print(f"note: {result.unscanned:,} audio files changed since the last scan, so only "
              "path exclusions apply to them; scan first.")  # fmt: skip
    listing("Link", plan.links)
    listing("Move (renamed in the library)", [f"{m.src}\n    -> {m.dst}" for m in plan.moves])
    listing("Unlink", [f"{path}  ({why})" for path, why in plan.unlinks])
    listing(
        "Replace (a different file is in the way)",
        [f"{s.path}{'  (only copy)' if s.only_copy else ''}" for s in plan.replaces],
    )
    listing("Remove empty folder", plan.rmdirs)
    listing("Blocked", [f"{path}: {why}" for path, why in plan.blocked])
    listing(
        "Left alone: not links to library files",
        [f"{s.path}{'  (only copy)' if s.only_copy else ''}" for s in plan.strays],
    )
    listing("Left alone: symlinks and other special files", plan.other)
    if result.proposals:
        n = sum(p.files for p in result.proposals)
        print(f"\n{n:,} of the files to link aren't in the secondary today; "
              "`tagdrifter secondary --propose` suggests exclusions for them.")  # fmt: skip
    n = plan.changes
    if not args.apply or not n:
        note = "run with --apply to make them" if n else "the secondary is in step"
        print(f"\n{n:,} change{'s' * (n != 1)} ({note}).")
        return 0
    if not settings.secondary_sync:
        print("error: syncing is off; set TAGDRIFTER_SECONDARY_SYNC=true or [secondary] "
              "sync = true.", file=sys.stderr)  # fmt: skip
        return 2
    only_copies = sum(s.only_copy for s in plan.replaces)
    if only_copies and not args.replace_only_copies:
        print(f"note: {only_copies:,} only copies won't be replaced (--replace-only-copies).")
    if not args.yes:
        if not sys.stdin.isatty():
            print("error: pass --yes to sync without a prompt.", file=sys.stderr)
            return 2
        if input(f"Make these {n:,} changes? [y/N] ").strip().lower() not in ("y", "yes"):
            return 1
    status = StatusLine()
    with Store(settings.database_path) as store:
        try:
            synced = apply_sync(
                settings,
                store,
                plan_fingerprint(plan),
                replace_only_copies=args.replace_only_copies,
                trigger="cli",
                progress=lambda done, total: status.update(f"Syncing {done:,}/{total:,}"),
            )
        except SyncError as exc:
            status.clear()
            print(f"error: {exc}", file=sys.stderr)
            return 2
    status.clear()
    made = ", ".join(f"{v:,} {k}" for k, v in synced.applied.items() if k != "mkdir")
    print(f"Sync #{synced.sync_id}: {made or 'no changes'}.")
    for why in synced.skipped:
        print(f"skipped  {why}")
    if synced.error:
        print(f"error: stopped at {synced.error}; syncing again picks up from here.",
              file=sys.stderr)  # fmt: skip
        return 1
    return 0


# --- Entry point ------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tagdrifter", description="Music library drift monitor.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-c", "--config", type=Path, help="config.toml (default: ./config.toml)")
    parser.add_argument("--library", type=Path, help="library root (overrides config)")
    parser.add_argument("--db", type=Path, help="SQLite database path (overrides config)")
    sub = parser.add_subparsers(dest="command", required=True)

    scan = sub.add_parser("scan", help="scan the library and record issues")
    scan.add_argument("--full", action="store_true", help="re-read every file, ignoring the cache")
    scan.add_argument("--workers", type=int, help="parallel file reads")
    case = scan.add_mutually_exclusive_group()
    case.add_argument("--case-sensitive", dest="case_sensitive", action="store_true", default=None)
    case.add_argument("--case-insensitive", dest="case_sensitive", action="store_false")
    scan.set_defaults(func=cmd_scan)

    issues = sub.add_parser("issues", help="list open issues from the last scan")
    issues.add_argument("--check", help="only this check id (see `tagdrifter checks`)")
    issues.add_argument("--path", help="only subjects under this library-relative path")
    issues.add_argument("--severity", choices=["error", "warning", "info"])
    issues.add_argument(
        "--mbid",
        choices=["yes", "no"],
        help="only issues whose track/album has (yes) or lacks (no) release and recording MBIDs",
    )
    issues.add_argument("--limit", type=int, default=100, help="max rows (0 = all)")
    issues.add_argument("--json", action="store_true", help="machine-readable output")
    issues.set_defaults(func=cmd_issues)

    rename = sub.add_parser(
        "rename",
        help="rename albums to their expected paths (bulk; needs [fix] enabled)",
        description=(
            "Rename albums with proposed renames (path.track_location) to their expected "
            "paths, after showing the plan. Each album is planned and applied on its own and "
            "journaled for undo in the web UI. Don't run it while the web UI is scanning."
        ),
    )
    rename.add_argument("--artist", help="only albums under this artist folder")
    rename.add_argument("--check", help="only albums with open issues of this check")
    rename.add_argument(
        "--album", action="append", help="this album folder (repeatable; overrides filters)"
    )
    rename.add_argument("--dry-run", action="store_true", help="show every move, change nothing")
    rename.add_argument("--yes", "-y", action="store_true", help="don't ask for confirmation")
    rename.add_argument("--no-scan", action="store_true", help="don't rescan afterwards")
    rename.set_defaults(func=cmd_rename)

    refresh = sub.add_parser(
        "refresh",
        help="look albums' releases up on MusicBrainz again now, then rescan",
        description=(
            "Fetch the releases of these albums from MusicBrainz again (after editing them "
            "there), then rescan so the checks use them. One request per release; releases "
            "fetched in the last few minutes are skipped. Needs [musicbrainz] enabled."
        ),
    )
    refresh.add_argument(
        "target", nargs="+", help="album folder (e.g. 'CAKE/Prolonging the Magic') or release MBID"
    )
    refresh.add_argument("--no-scan", action="store_true", help="don't rescan afterwards")
    refresh.set_defaults(func=cmd_refresh)

    rel = sub.add_parser(
        "releases",
        help="suggest releases without a release comment for albums tagged with one",
        description=(
            "List albums tagged with a release that has a release comment (disambiguation), "
            "each with the release of the same release group without one whose track "
            "lengths fit the files as well. From the cache; --lookup first browses release "
            "groups never looked up (one to three requests each). Doesn't retag."
        ),
    )
    rel.add_argument("--lookup", action="store_true", help="look up missing release groups")
    rel.add_argument("--show", choices=("suggested", "keep", "pending"), help="only these")
    rel.add_argument("--json", action="store_true", help="print JSON")
    rel.set_defaults(func=cmd_releases)

    second = sub.add_parser(
        "secondary",
        help="show what keeping the secondary library in step would change (reads only)",
    )
    second.add_argument("--limit", type=int, default=20, help="rows per list (0 = all)")
    second.add_argument(
        "--propose",
        action="store_true",
        help="list exclusions that describe what the secondary leaves out now",
    )
    second.add_argument("--save", action="store_true", help="with --propose: save them")
    second.add_argument(
        "--exclude-type",
        action="append",
        metavar="EXT",
        help="leave every file with this extension out of the secondary, e.g. .lrc (repeatable)",
    )
    second.add_argument(
        "--apply", action="store_true", help="make the changes (needs [secondary] sync)"
    )
    second.add_argument(
        "--replace-only-copies",
        action="store_true",
        help="with --apply: also replace files in the way that are the only copy of their data",
    )
    second.add_argument("--yes", "-y", action="store_true", help="don't ask for confirmation")
    second.set_defaults(func=cmd_secondary)

    tri = sub.add_parser(
        "triage",
        help="show what triage would do with the triage folder; --apply moves what's ready",
        description=(
            "Plan the albums in the triage folder: ready ones move on their own, others need "
            "confirmation (issues of warning severity or worse) or can't move. Moves are "
            "journaled on the web UI's Renames page, where they can be undone."
        ),
    )
    tri.add_argument("--apply", action="store_true", help="move the albums that are ready")
    tri.add_argument(
        "--confirm",
        action="append",
        metavar="KEY",
        help="with --apply: also move this album that needs confirmation (the key in brackets,"
        " usually its release MBID; repeatable)",
    )
    tri.add_argument("--no-scan", action="store_true", help="don't rescan afterwards")
    tri.set_defaults(func=cmd_triage)

    checks = sub.add_parser("checks", help="list available checks")
    checks.set_defaults(func=cmd_checks)

    scans = sub.add_parser("scans", help="show recent scan history")
    scans.add_argument("--limit", type=int, default=20)
    scans.set_defaults(func=cmd_scans)

    serve = sub.add_parser("serve", help="run the web UI")
    serve.add_argument("--host", default="127.0.0.1", help="bind address (0.0.0.0 in Docker)")
    serve.add_argument("--port", type=int, default=8080)
    serve.add_argument(
        "--log-level", default="info", choices=["critical", "error", "warning", "info", "debug"]
    )
    serve.set_defaults(func=cmd_serve)

    hashpw = sub.add_parser("hash-password", help="print a password hash for the web UI login")
    hashpw.add_argument("--stdin", action="store_true", help="read the password from stdin")
    hashpw.set_defaults(func=cmd_hash_password)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        settings = load_settings(args.config, library_path=args.library, database_path=args.db)
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "workers", None):
        settings = replace(settings, workers=args.workers)
    if getattr(args, "case_sensitive", None) is not None:
        settings = replace(settings, case_sensitive=args.case_sensitive)
    if getattr(args, "limit", None) == 0:
        args.limit = None
    try:
        return args.func(settings, args)
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
