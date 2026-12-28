"""Club handle lookup prefers an exact lowercase match, then ilike."""

from types import SimpleNamespace

from instinct.db.queries import SupabaseQueries


class RecordingQuery:
    def __init__(self, rows, log):
        self.rows = rows
        self.log = log
        self.filters = []

    def select(self, columns, **kwargs):
        self.log.append(("select", columns))
        return self

    def eq(self, column, value):
        self.log.append(("eq", column, value))
        self.filters.append(("eq", column, value))
        return self

    def ilike(self, column, pattern):
        literal = pattern.replace("\\_", "_").replace("\\%", "%")
        literal = literal.replace("\\\\", "\\")
        self.log.append(("ilike", column, literal))
        self.filters.append(("ilike", column, literal.lower()))
        return self

    def order(self, *args, **kwargs):
        return self

    def limit(self, n):
        return self

    def execute(self):
        rows = self.rows
        for kind, column, value in self.filters:
            if kind == "eq":
                rows = [r for r in rows if r.get(column) == value]
            else:
                rows = [r for r in rows if (r.get(column) or "").lower() == value]
        return SimpleNamespace(data=rows[:1], count=None)


class RecordingClient:
    def __init__(self, rows):
        self.rows = rows
        self.log = []

    def table(self, name):
        assert name == "clubs"
        return RecordingQuery(self.rows, self.log)


def _db(rows):
    db = SupabaseQueries.__new__(SupabaseQueries)
    db.supabase = RecordingClient(rows)
    return db


def test_exact_lowercase_handle_uses_eq_and_skips_ilike():
    db = _db([{"id": "1", "instagram_handle": "acm"}])

    club = db.get_club_by_instagram("@ACM")

    assert club["id"] == "1"
    assert ("eq", "instagram_handle", "acm") in db.supabase.log
    assert not any(op[0] == "ilike" for op in db.supabase.log)


def test_mixed_case_stored_handle_falls_back_to_ilike():
    db = _db([{"id": "2", "instagram_handle": "BlockchainUCI"}])

    club = db.get_club_by_instagram("blockchainuci")

    assert club["id"] == "2"
    assert ("eq", "instagram_handle", "blockchainuci") in db.supabase.log
    assert ("ilike", "instagram_handle", "blockchainuci") in db.supabase.log


def test_unknown_handle_tries_eq_then_ilike():
    db = _db([{"id": "1", "instagram_handle": "acm"}])

    assert db.get_club_by_instagram("missing") is None
    assert [op[0] for op in db.supabase.log if op[0] in ("eq", "ilike")] == [
        "eq",
        "ilike",
    ]


def test_blank_handle_does_not_query():
    db = _db([{"id": "1", "instagram_handle": "acm"}])

    assert db.get_club_by_instagram("  @  ") is None
    assert db.supabase.log == []
