"""Public club reads send Cache-Control and reuse a short in-process cache."""

from types import SimpleNamespace

from fastapi.testclient import TestClient

from instinct import server

CLUB = {
    "id": "c1",
    "name": "ACM",
    "instagram_handle": "acm",
    "profile_image_path": None,
}
CACHE = f"public, max-age={server.PUBLIC_READ_TTL_S}"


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

    # Club detail is also loaded by the posts and events routes, so those
    # two hits are extra; the cached second request must not add more.
    assert calls == {"list": 1, "club": 3, "posts": 1, "events": 1}


def test_missing_club_and_health_are_not_cached(monkeypatch):
    client = fake_db(monkeypatch, get_club_by_instagram=lambda handle: None)

    missing = client.get("/club/nope")
    health = client.get("/health")

    assert missing.status_code == 404
    assert "cache-control" not in missing.headers
    assert health.status_code == 200
    assert "cache-control" not in health.headers


def test_cache_expires_after_ttl(monkeypatch):
    hits = {"n": 0}

    def get_club_by_instagram(handle):
        hits["n"] += 1
        return dict(CLUB)

    client = fake_db(monkeypatch, get_club_by_instagram=get_club_by_instagram)
    clock = {"now": 1000.0}
    monkeypatch.setattr(server.time, "monotonic", lambda: clock["now"])

    assert client.get("/club/acm").status_code == 200
    clock["now"] += server.PUBLIC_READ_TTL_S - 1
    assert client.get("/club/acm").status_code == 200
    assert hits["n"] == 1

    clock["now"] += 2
    assert client.get("/club/acm").status_code == 200
    assert hits["n"] == 2


def test_cached_club_payload_is_isolated_from_caller_mutation(monkeypatch):
    client = fake_db(monkeypatch, get_club_by_instagram=lambda handle: dict(CLUB))

    first = client.get("/club/acm").json()
    first["name"] = "mutated"
    second = client.get("/club/acm").json()

    assert second["name"] == "ACM"
