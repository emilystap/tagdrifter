"""Keeps the MusicBrainz release cache filled, without creating peak times at MusicBrainz.

MusicBrainz asks background jobs not to wake at a set time of day (every install's 04:00
would be an artificial peak somewhere) but to "make calls at random intervals throughout
the day" (https://musicbrainz.org/doc/MusicBrainz_API/Rate_Limiting). So lookups happen two
ways (both via musicbrainz.sync_releases, at most 1 request/s):

- **Background trickle.** While the app runs, a worker wakes at random intervals
  (`TRICKLE_INTERVAL`, 30-150 min, drawn afresh each time) and looks up a few due releases
  (`TRICKLE_BATCH`): new ones first, then refreshes. This is the only way lookups follow an
  *automatic* scan (scheduled, or the rescan after lookups), so the scan schedule never
  shapes the traffic.
- **After a scan someone started** ("Scan now", a rename's rescan): everything due is looked
  up at once, because a person is waiting for the result.

A run that stopped on an error (MusicBrainz overloaded or unreachable) pauses all lookups
for an hour, or longer if MusicBrainz asked (Retry-After). Only one run happens at a time.

More requests come from clicks on the release page, through the same rate limiter and
pause: *Refresh from MusicBrainz* (`refresh`, one request per release of the album, skipped
for releases fetched in the last few minutes), *Compare with other releases*
(`lookup_release_group`, 1-3 requests, never repeated within `GROUP_REFETCH_AFTER`) and
*Look up these tracks* (`lookup_tracks`, a recording and an ISRC lookup per file that fits
no release in its release group, at most `MAX_TRACK_LOOKUPS` requests a click). *Look up
release groups* on the release suggestions page (`start_group_lookups`) browses, in a
background thread, the release groups of albums tagged with a release comment that were
never looked up (at most `MAX_GROUP_LOOKUPS` a click, one at a time, never refetched).
When anything was fetched, a rescan applies it to the mb.* checks (cheap: tags come from the
cache).
"""

from __future__ import annotations

import logging
import random
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from ..config import Settings
from ..db import Store
from ..musicbrainz import (
    MAX_GROUP_LOOKUPS,
    MusicBrainzClient,
    MusicBrainzError,
    SyncResult,
    client_for,
    lookup_release_groups,
    lookup_tracks,
    refresh_releases,
    sync_releases,
)
from .format import parse_ts

log = logging.getLogger(__name__)

TRICKLE_INTERVAL = (1800.0, 9000.0)  # seconds between background wake-ups, drawn each time
TRICKLE_BATCH = 5  # releases looked up per wake-up (~50-80 a day; a library needs ~20)
ERROR_COOLDOWN = 3600.0  # seconds without lookups after a run stopped on an error
GROUP_REFETCH_AFTER = 600.0  # seconds before a release group can be looked up again


class LookupRefused(Exception):
    """A requested lookup didn't happen; the message says why."""


@dataclass(frozen=True)
class MbSyncStatus:
    running: bool
    background: bool = False  # the running lookups are a background batch
    done: int = 0
    total: int = 0
    last: SyncResult | None = None  # the last finished run
    finished_at: float | None = None  # time.time()
    paused_until: float | None = None  # time.time(); no lookups before this after an error
    next_background: float | None = None  # time.time() of the next background wake-up

    @property
    def paused_until_time(self) -> datetime | None:
        return _time(self.paused_until)

    @property
    def next_background_time(self) -> datetime | None:
        return _time(self.next_background)


@dataclass(frozen=True)
class GroupLookupStatus:
    """The bulk release group lookups (*Look up release groups*)."""

    running: bool
    done: int = 0
    total: int = 0
    last: SyncResult | None = None  # the last finished run
    finished_at: float | None = None  # time.time()


class MusicBrainzSync:
    def __init__(
        self,
        settings: Settings,
        client: MusicBrainzClient | None = None,
        *,
        trickle_interval: tuple[float, float] = TRICKLE_INTERVAL,
        trickle_batch: int = TRICKLE_BATCH,
        error_cooldown: float = ERROR_COOLDOWN,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.client = client or client_for(settings)
        self.trickle_interval = trickle_interval
        self.trickle_batch = trickle_batch
        self.error_cooldown = error_cooldown
        self.rescan: Callable[[], object] | None = None  # set by ScanRunner
        self._clock = clock
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._busy = False  # a run (either kind) is in progress
        self._background = False
        self._thread: threading.Thread | None = None  # the last run after a scan
        self._trickle: threading.Thread | None = None
        self._next_background: float | None = None
        self._click_lock = threading.Lock()  # one release group / track lookup at a time
        self._paused_until: float | None = None
        self._done = 0
        self._total = 0
        self._last: SyncResult | None = None
        self._finished_at: float | None = None
        self._groups: threading.Thread | None = None  # bulk release group lookups
        self._groups_stop = threading.Event()
        self._groups_done = self._groups_total = 0
        self._groups_last: SyncResult | None = None
        self._groups_finished_at: float | None = None

    @property
    def enabled(self) -> bool:
        return self.settings.musicbrainz_enabled

    # --- Triggers -----------------------------------------------------------------------

    def start(self) -> None:
        """Start the background trickle (with the app). Does nothing when lookups are off."""
        if not self.enabled or self._trickle is not None:
            return
        self._stop.clear()
        self._trickle = threading.Thread(
            target=self._trickle_loop, name="tagdrifter-musicbrainz-trickle", daemon=True
        )
        self._trickle.start()

    def shutdown(self) -> None:
        self._stop.set()
        self._groups_stop.set()

    def after_scan(self, *, automatic: bool = False) -> bool:
        """After a scan someone started, look up everything due now. Automatic scans
        (scheduled, or a rescan after lookups) leave it to the background trickle. Returns
        whether lookups were started."""
        if not self.enabled or automatic:
            return False
        due = self._due_count()
        if not due or not self._claim(background=False, total=due):
            return False
        self._thread = threading.Thread(
            target=self._run, args=(None,), name="tagdrifter-musicbrainz", daemon=True
        )
        self._thread.start()
        return True

    def trickle_once(self) -> bool:
        """One background wake-up: look up a few due releases, unless paused, busy or
        nothing is due. Returns whether lookups ran."""
        if not self.enabled:
            return False
        due = self._due_count()
        if not due or not self._claim(background=True, total=min(due, self.trickle_batch)):
            return False
        self._run(self.trickle_batch)
        return True

    def lookup_release_group(self, mbid: str) -> bool:
        """Look up a release group's releases now, because someone asked, into the cache.
        Returns False when it was looked up less than `GROUP_REFETCH_AFTER` ago (nothing
        sent). Raises LookupRefused when lookups are off or paused, another lookup of a
        release group is running, or MusicBrainz failed (which pauses lookups, as a failed
        run does)."""
        self._check_allowed()
        if not self._click_lock.acquire(blocking=False):
            raise LookupRefused("Another lookup is running; try again shortly.")
        try:
            with Store(self.settings.database_path) as store:
                cached = store.mb_release_group(mbid)
            fetched = parse_ts(cached[1]) if cached else None
            if fetched and (datetime.now(UTC) - fetched).total_seconds() < GROUP_REFETCH_AFTER:
                return False
            try:
                data = self.client.release_group_releases(mbid)
            except MusicBrainzError as exc:
                with self._lock:
                    self._pause(exc.retry_after)
                raise LookupRefused(f"{exc}. Lookups are paused for a while.") from exc
            with Store(self.settings.database_path) as store:
                store.save_mb_release_group(mbid, data)
            log.info(
                "MusicBrainz: looked up release group %s (%d releases)",
                mbid,
                len(data["releases"]),
            )
            return True
        finally:
            self._click_lock.release()

    def lookup_tracks(self, keys: Iterable[tuple[str, str]]) -> SyncResult:
        """Per-track lookups ("recording", MBID) / ("isrc", ISRC) someone asked for, into
        the cache (musicbrainz.lookup_tracks: ones never looked up first, at most
        `MAX_TRACK_LOOKUPS` requests, nothing repeated within `GROUP_REFETCH_AFTER`). Raises
        LookupRefused when lookups are off or paused, or another lookup is running. A failure
        pauses lookups, as a failed run does, and is in `result.error`."""
        self._check_allowed()
        if not self._click_lock.acquire(blocking=False):
            raise LookupRefused("Another lookup is running; try again shortly.")
        try:
            with Store(self.settings.database_path) as store:
                result = lookup_tracks(store, self.client, keys, min_age=GROUP_REFETCH_AFTER)
        finally:
            self._click_lock.release()
        log.info(
            "MusicBrainz track lookups: %d looked up, %d not found%s",
            result.fetched,
            result.not_found,
            f"; stopped: {result.error}" if result.error else "",
        )
        if result.error:
            with self._lock:
                self._pause(result.retry_after)
        return result

    def start_group_lookups(self, mbids: Iterable[str]) -> int:
        """Browse these release groups (those never looked up, at most `MAX_GROUP_LOOKUPS`)
        in a background thread, because someone asked. Returns how many will be looked up.
        Raises LookupRefused when lookups are off or paused, or another lookup is running.
        A failure pauses lookups, as a failed run does."""
        self._check_allowed()
        with Store(self.settings.database_path) as store:
            cached = store.mb_release_group_ids()
        todo = [m for m in dict.fromkeys(m.lower() for m in mbids) if m not in cached]
        if not todo:
            return 0
        if not self._click_lock.acquire(blocking=False):
            raise LookupRefused("Another lookup is running; try again shortly.")
        with self._lock:
            self._groups_done, self._groups_total = 0, min(len(todo), MAX_GROUP_LOOKUPS)
        self._groups_stop.clear()
        self._groups = threading.Thread(
            target=self._run_groups, args=(todo,), name="tagdrifter-mb-groups", daemon=True
        )
        self._groups.start()
        return self._groups_total

    def stop_group_lookups(self) -> None:
        """Stop the bulk release group lookups after the current one."""
        self._groups_stop.set()

    def group_status(self) -> GroupLookupStatus:
        with self._lock:
            return GroupLookupStatus(
                running=self._groups is not None and self._groups.is_alive(),
                done=self._groups_done,
                total=self._groups_total,
                last=self._groups_last,
                finished_at=self._groups_finished_at,
            )

    def wait_groups(self, timeout: float | None = None) -> None:
        """Wait for the bulk release group lookups (for tests)."""
        thread = self._groups
        if thread is not None:
            thread.join(timeout)

    def _run_groups(self, mbids: list[str]) -> None:
        def progress(done: int, total: int) -> None:
            with self._lock:
                self._groups_done, self._groups_total = done, total

        try:
            with Store(self.settings.database_path) as store:
                result = lookup_release_groups(
                    store, self.client, mbids, stop=self._groups_stop, progress=progress
                )
        except Exception as exc:  # never let a bug here take down the app
            log.exception("MusicBrainz release group lookups failed")
            result = SyncResult(error=f"{type(exc).__name__}: {exc}")
        finally:
            self._click_lock.release()
        log.info(
            "MusicBrainz release groups: %d looked up, %d not found%s",
            result.fetched,
            result.not_found,
            f"; stopped: {result.error}" if result.error else "",
        )
        with self._lock:
            self._groups_last = result
            self._groups_finished_at = self._clock()
            if result.error:
                self._pause(result.retry_after)

    def refresh(self, mbids: Iterable[str]) -> SyncResult:
        """Look up these releases again now, because someone asked (refresh_releases skips
        any fetched in the last few minutes). Raises LookupRefused when lookups are off,
        paused or already running. A failure pauses lookups, as a failed run does. Doesn't
        rescan: the caller does when `result.changed`."""
        ids = list(mbids)
        self._check_allowed()
        if not self._claim(background=False, total=len(ids)):
            raise LookupRefused("MusicBrainz lookups are running; try again when they finish.")
        try:
            with Store(self.settings.database_path) as store:
                result = refresh_releases(store, self.client, ids)
        except Exception as exc:  # never let a bug here take down the app
            log.exception("MusicBrainz refresh failed")
            result = SyncResult(error=f"{type(exc).__name__}: {exc}")
        log.info(
            "MusicBrainz refresh: %d looked up, %d not found, %d fetched minutes ago%s",
            result.fetched,
            result.not_found,
            result.skipped,
            f"; stopped: {result.error}" if result.error else "",
        )
        with self._lock:
            self._busy = False
            self._last = result
            self._finished_at = self._clock()
            if result.error:
                self._pause(result.retry_after)
        return result

    # --- Status -------------------------------------------------------------------------

    def status(self) -> MbSyncStatus:
        with self._lock:
            paused = self._paused_until
            if paused is not None and self._clock() >= paused:
                paused = None
            return MbSyncStatus(
                running=self._busy,
                background=self._background,
                done=self._done,
                total=self._total,
                last=self._last,
                finished_at=self._finished_at,
                paused_until=paused,
                next_background=self._next_background,
            )

    def wait(self, timeout: float | None = None) -> None:
        """Wait for the last run started after a scan (for tests)."""
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    # --- Internals ----------------------------------------------------------------------

    def _check_allowed(self) -> None:
        if not self.enabled:
            raise LookupRefused("MusicBrainz lookups are off.")
        paused = self.status().paused_until_time
        if paused is not None:
            raise LookupRefused(
                f"MusicBrainz lookups are paused after an error, until {paused:%H:%M} UTC."
            )

    def _pause(self, retry_after: float | None) -> None:
        """No lookups for a while after an error (call with the lock held)."""
        wait = max(self.error_cooldown, retry_after or 0)
        self._paused_until = self._clock() + wait
        log.info("MusicBrainz lookups paused for %.0f min", wait / 60)

    def _due_count(self) -> int:
        if self._paused_until is not None and self._clock() < self._paused_until:
            log.debug("MusicBrainz lookups paused after an error")
            return 0
        with Store(self.settings.database_path) as store:
            return len(store.mb_releases_due(_now()))

    def _claim(self, *, background: bool, total: int) -> bool:
        with self._lock:
            if self._busy:
                return False
            self._busy, self._background = True, background
            self._done, self._total = 0, total
            return True

    def _trickle_loop(self) -> None:
        while True:
            delay = random.uniform(*self.trickle_interval)
            with self._lock:
                self._next_background = self._clock() + delay
            if self._stop.wait(delay):
                return
            try:
                self.trickle_once()
            except Exception:  # keep the trickle alive whatever happens
                log.exception("Background MusicBrainz lookups failed")

    def _progress(self, done: int, total: int) -> None:
        with self._lock:
            self._done, self._total = done, total

    def _run(self, limit: int | None) -> None:
        try:
            with Store(self.settings.database_path) as store:
                result = sync_releases(
                    store, self.client, limit=limit, stop=self._stop, progress=self._progress
                )
        except Exception as exc:  # never let a bug here take down the app
            log.exception("MusicBrainz sync failed")
            result = SyncResult(error=f"{type(exc).__name__}: {exc}")
        log.info(
            "MusicBrainz%s: %d looked up, %d not found%s",
            " (background)" if limit else "",
            result.fetched,
            result.not_found,
            f"; stopped: {result.error}" if result.error else "",
        )
        with self._lock:
            self._busy = False
            self._last = result
            self._finished_at = self._clock()
            if result.error:
                self._pause(result.retry_after)
        if result.changed and self.rescan is not None:
            self.rescan()


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _time(epoch: float | None) -> datetime | None:
    return datetime.fromtimestamp(epoch, UTC) if epoch else None
