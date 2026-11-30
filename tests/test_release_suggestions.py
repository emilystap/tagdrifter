"""Release suggestions: albums tagged with a release that has a release comment, and a
release of the same group without one that fits the files as well."""

from __future__ import annotations

import argparse
import json

from fastapi.testclient import TestClient

from tagdrifter.cli import cmd_releases
from tagdrifter.core.mbrelease import MbRelease
from tagdrifter.db import Store
from tagdrifter.library import release_suggestions
from tagdrifter.musicbrainz import lookup_release_groups
from tagdrifter.web import create_app
from tagdrifter.web.mbsync import MusicBrainzSync
from tagdrifter.web.runner import ScanRunner

from .conftest import build_flac, scan, settings_for
from .test_library import CAKE_1998, CAKE_2023, CAKE_GROUP, text
from .test_musicbrainz import client_with, fixture

CAKE_CLEAN = "8312c0bf-27be-415d-a268-c3f2da42557e"  # US CD, "clean version", 13 tracks
CAKE_JP = "a1b7265b-7fad-4e10-9077-cb2fe177b476"  # JP CD, 17 tracks
FOLDER = "CAKE/Prolonging the Magic"


def group_release(mbid: str) -> dict:
    """A release from the group browse, as the release cache holds it (with its group)."""
    data = next(r for r in fixture("prolonging_the_magic_group")["releases"] if r["id"] == mbid)
    return data | {"release-group": {"id": CAKE_GROUP, "title": "Prolonging the Magic"}}


def album(tmp_path, tagged: str, lengths_from: str, *, cached=True, **settings_kw):
    """Every track of `tagged` as files, with the lengths of the same positions on
    `lengths_from` (the release they really are)."""
    release = MbRelease.from_json(group_release(tagged))
    lengths = MbRelease.from_json(group_release(lengths_from))
    lib = tmp_path / "music"
    for t in release.tracks:
        real = lengths.track_at(t.disc, t.position)
        tags = {
            "musicbrainz_albumid": tagged,
            "musicbrainz_releasegroupid": CAKE_GROUP,
            "musicbrainz_releasetrackid": t.id,
            "musicbrainz_trackid": t.recording_id,
            "tracknumber": str(t.position),
            "discnumber": str(t.disc),
            "title": t.title,
            "album": "Prolonging the Magic",
            "artist": "CAKE",
            "albumartist": "CAKE",
        }
        build_flac(
            lib / FOLDER / f"{t.position:02d}.flac",
            tags,
            length_ms=(real or t).length_ms,
        )
    settings = settings_for(lib, tmp_path, **settings_kw)
    scan(settings)
    if cached:
        with Store(settings.database_path) as store:
            store.save_mb_release(tagged, group_release(tagged), "2099-01-01")
    return settings


def test_suggests_the_release_without_a_comment(tmp_path) -> None:
    settings = album(tmp_path, CAKE_CLEAN, CAKE_1998)
    with Store(settings.database_path) as store:
        (pending,) = release_suggestions(store, 3000)
        assert pending.status == "pending" and pending.comment == "clean version"
        assert pending.group_id == CAKE_GROUP
        store.save_mb_release_group(CAKE_GROUP, fixture("prolonging_the_magic_group"))
        (s,) = release_suggestions(store, 3000)

    assert s.status == "suggested" and s.tagged is not None
    assert s.suggested.release.id == CAKE_1998
    # The JP CD has 4 tracks without a file, the Deluxe Edition 2 and a comment.
    assert CAKE_JP not in {f.release.id for f in s.others}
    assert CAKE_2023 not in {f.release.id for f in s.others}
    assert s.suggested.fits == s.comparison.files == 13
    assert s.tagged.fits == 9  # the files are the US CD; 4 clean edits are shorter
    # The clean edits are recordings of their own: retagging changes 6 recording MBIDs.
    assert s.recordings_differ == 6 == s.comparison.files - s.suggested.same_recordings


def test_keep_when_nothing_without_a_comment_fits_as_well(tmp_path) -> None:
    # Tagged with the Deluxe Edition, and really it: its two live bonus tracks are on no
    # other release of the group.
    settings = album(tmp_path, CAKE_2023, CAKE_2023)
    with Store(settings.database_path) as store:
        store.save_mb_release_group(CAKE_GROUP, fixture("prolonging_the_magic_group"))
        (s,) = release_suggestions(store, 3000)
    assert s.status == "keep" and s.suggested is None
    assert s.comment == "Deluxe Edition"


def test_albums_without_a_comment_are_left_out(tmp_path) -> None:
    settings = album(tmp_path, CAKE_1998, CAKE_1998)
    with Store(settings.database_path) as store:
        assert release_suggestions(store, 3000) == []
    # Nor ones whose release isn't cached yet.
    settings = album(tmp_path / "b", CAKE_CLEAN, CAKE_1998, cached=False)
    with Store(settings.database_path) as store:
        assert release_suggestions(store, 3000) == []


def test_bulk_lookups_skip_cached_groups_and_stop_on_errors(tmp_path) -> None:
    settings = album(tmp_path, CAKE_CLEAN, CAKE_1998)
    other = "11111111-2222-3333-4444-555555555555"
    client, opener = client_with((200, fixture("prolonging_the_magic_group")), (500, None))
    with Store(settings.database_path) as store:
        result = lookup_release_groups(store, client, [CAKE_GROUP, other, "not an mbid"])
        assert (result.due, result.fetched) == (2, 1) and "500" in result.error
        assert set(store.mb_release_group_ids()) == {CAKE_GROUP}
        # Cached groups are never looked up again by a bulk run.
        client, opener = client_with()
        result = lookup_release_groups(store, client, [CAKE_GROUP])
        assert (result.due, result.skipped) == (0, 1) and not opener.requests


def test_suggestions_page_and_lookups(tmp_path) -> None:
    settings = album(tmp_path, CAKE_CLEAN, CAKE_1998, musicbrainz_enabled=True)
    client, opener = client_with((200, fixture("prolonging_the_magic_group")))
    sync = MusicBrainzSync(settings, client)
    with TestClient(create_app(settings, ScanRunner(settings, mb_sync=sync))) as c:
        assert "/library/releases" in text(c.get("/library"))
        page = text(c.get("/library/releases"))
        assert "not looked up</span>" in page and "Look up 1 release group" in page
        assert not opener.requests  # nothing is looked up until someone asks

        status = text(c.post("/library/releases/lookup"))
        assert 'id="group-lookups"' in status
        sync.wait_groups(5)
        (request,) = opener.requests
        assert f"release-group={CAKE_GROUP}" in request.full_url
        done = c.get("/library/releases/status?watching=1")
        assert done.status_code == 204 and done.headers["HX-Refresh"] == "true"

        page = text(c.get("/library/releases"))
        assert "suggested</span>" in page and CAKE_1998 in page
        assert "Look up 1 release group" not in page
        assert "Every release group is looked up already" in text(
            c.post("/library/releases/lookup")
        )
        assert CAKE_1998 not in text(c.get("/library/releases?show=keep"))
        assert len(opener.requests) == 1


def test_lookups_refused_when_off(tmp_path) -> None:
    settings = album(tmp_path, CAKE_CLEAN, CAKE_1998)
    with TestClient(create_app(settings)) as c:
        page = text(c.get("/library/releases"))
        assert "lookups are off" in page and "Look up 1" not in page
        assert "MusicBrainz lookups are off." in text(c.post("/library/releases/lookup"))


def test_cli_lists_suggestions(tmp_path, capsys) -> None:
    settings = album(tmp_path, CAKE_CLEAN, CAKE_1998)
    with Store(settings.database_path) as store:
        store.save_mb_release_group(CAKE_GROUP, fixture("prolonging_the_magic_group"))
    args = argparse.Namespace(lookup=False, show=None, json=True)
    assert cmd_releases(settings, args) == 0
    (row,) = json.loads(capsys.readouterr().out)
    assert row["status"] == "suggested" and row["suggested"]["id"] == CAKE_1998
    assert row["tagged"] == {"id": CAKE_CLEAN, "comment": "clean version"}
