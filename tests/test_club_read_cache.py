"""Public club reads send Cache-Control; the API itself does not cache."""

from types import SimpleNamespace

from fastapi.testclient import TestClient

from instinct import server

CLUB = {
    "id": "c1",
    "name": "ACM",
    "instagram_handle": "acm",
    "profile_image_path": None,
}
CACHE = f"public, max-age={server.PUBLIC_READ_MAX_AGE_S}"


def fake_db(monkeypatch, **methods):
    monkeypatch.setattr(server, "get_db", lambda: SimpleNamespace(**methods))
    return TestClient(server.app)


def test_public_club_reads_send_cache_control(monkeypatch):
    calls = {"list": 0, "club": 0, "posts": 0, "events": 0}

    def get_clubs_paginated(offset, limit, category):
        calls["list"] += 1
        return {"total": 1, "clubs": [CLUB]}

    def get_club_by_instagram(handle):
        calls["club"] += 1
        return dict(CLUB)

    def get_posts_by_club_id(club_id, limit, offset):
        calls["posts"] += 1
        return {"posts": [{"id": "p1", "image_path": None}], "total": 1}

    def get_events_for_club(club_id):
        calls["events"] += 1
        return [{"id": "e1", "date": "2026-10-01T12:00:00"}]

    client = fake_db(
        monkeypatch,
        get_clubs_paginated=get_clubs_paginated,
        get_club_by_instagram=get_club_by_instagram,
        get_posts_by_club_id=get_posts_by_club_id,
        get_events_for_club=get_events_for_club,
    )

    for path in ("/club", "/club/acm", "/club/acm/posts", "/club/acm/events"):
        first = client.get(path)
        second = client.get(path)
        assert first.status_code == 200
        assert first.headers["cache-control"] == CACHE
        assert second.headers["cache-control"] == CACHE
        assert second.json() == first.json()

    # Each request still hits the database: Cache-Control is for clients,
    # not an in-process store. Posts and events also load the club row.
    assert calls == {"list": 2, "club": 6, "posts": 2, "events": 2}


def test_missing_club_and_health_are_not_cached(monkeypatch):
    client = fake_db(monkeypatch, get_club_by_instagram=lambda handle: None)

    missing = client.get("/club/nope")
    health = client.get("/health")

    assert missing.status_code == 404
    assert "cache-control" not in missing.headers
    assert health.status_code == 200
    assert "cache-control" not in health.headers
