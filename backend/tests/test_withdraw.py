"""`python -m app.registry withdraw`: an edition pulled for good (A2.5, rule item 5).

Two editions of one document, each with a chunk that matches the query and its own version of
a course, as in test_activate.py. A withdrawn edition never surfaces again: not in vector or
keyword search, not in a course lookup, not in GET /editions, and not behind a source link.
The change is one transaction that records who and when, and every refusal changes nothing.

Needs the Postgres container; skipped when it isn't reachable. Everything runs as the owner in
a transaction that is always rolled back, lent to the code under test as in test_activate.py.
"""

import pytest
from edition_rows import Lent, add_edition
from fastapi.testclient import TestClient

from app import main, registry, sources
from app.agent import tools
from app.agent.citations import reset_citation_counter
from app.config import EMBEDDING_DIM
from app.db.connection import database_reachable, get_owner_connection, init_schema
from app.registry import IN_FORCE_FOR_DOCUMENT_SQL, RegistryError, activate, withdraw
from app.retrieval import keyword_search, vector_search

pytestmark = pytest.mark.skipif(not database_reachable(), reason="Postgres not reachable")

WORD = "zyxquorbal"
VECTOR = [1.0] + [0.0] * (EMBEDDING_DIM - 1)
TEST_EDITIONS = {"test_old", "test_new"}
client = TestClient(main.app)


def _chunk(conn, source: str) -> None:
    conn.execute(
        "INSERT INTO document_chunks (source, chunk_index, text, language, model_name, embedding) "
        "VALUES (%s, 0, %s, 'en', 'test-model', %s::vector)",
        (source, f"Section: test\n{WORD} rules of {source}", str(VECTOR)),
    )


def _course(conn, title: str, source: str) -> None:
    conn.execute(
        "INSERT INTO courses (code, department, title, credits, source) "
        "VALUES ('ZZZ 1001', 'ZZZ', %s, 3, %s)",
        (title, source),
    )


class _Borrowed(Lent):
    """The test's connection lent to code that also opens its own transaction (the CLI)."""

    def transaction(self):
        return self._conn.transaction()


@pytest.fixture
def conn(monkeypatch):
    connection = get_owner_connection(register_vector_type=True)
    with connection.transaction(force_rollback=True):
        init_schema(connection)
        add_edition(connection, "test_old", document_id="test_catalog", status="superseded")
        add_edition(connection, "test_new", document_id="test_catalog", status="active")
        for source, title in (("test_old", "Old title"), ("test_new", "New title")):
            _chunk(connection, source)
            _course(connection, title, source)
        lent = _Borrowed(connection)
        for module in (vector_search, keyword_search, tools, main, sources):
            monkeypatch.setattr(module, "get_connection", lambda **_: lent)
        monkeypatch.setattr(registry, "get_owner_connection", lambda **_: lent)
        monkeypatch.setattr(vector_search, "embed_query", lambda _query: VECTOR)
        yield connection
    connection.close()


def _surfaces(conn) -> dict[str, set[str]]:
    """Where each test edition can still reach a student: every path the request takes."""
    vector = {r.source for r in vector_search.search_vector("x", 10)} & TEST_EDITIONS
    keyword = {r.source for r in keyword_search.search_keyword(WORD, 10)} & TEST_EDITIONS
    reset_citation_counter()
    _, _, lookup = tools._look_up_course("ZZZ 1001", False)
    titles = {"Old title": "test_old", "New title": "test_new"}
    served = {e["id"] for e in client.get("/editions").json()["editions"]} & TEST_EDITIONS
    linked = {e for e in sorted(TEST_EDITIONS)
              if client.get(f"/sources/{e}", follow_redirects=False).status_code == 302}  # fmt: skip
    return {
        "vector": vector,
        "keyword": keyword,
        "course": {titles[lookup["title"]]} if lookup.get("title") else set(),
        "editions": served,
        "link": linked,
    }


def _rows(conn) -> dict[str, tuple]:
    rows = conn.execute(
        "SELECT id, status, withdrawn_by, withdrawn_at FROM document_editions "
        "WHERE document_id = 'test_catalog' ORDER BY id"
    ).fetchall()
    return {row[0]: row[1:] for row in rows}


def test_before_any_withdrawal_the_active_edition_surfaces_everywhere(conn):
    # The superseded edition keeps its link only: an answer already citing it stays usable.
    surfaces = _surfaces(conn)
    assert surfaces == {"vector": {"test_new"}, "keyword": {"test_new"}, "course": {"test_new"},
                        "editions": {"test_new"}, "link": {"test_old", "test_new"}}  # fmt: skip


def test_a_withdrawn_active_edition_never_surfaces_again(conn):
    result = withdraw(conn, "test_new", withdrawn_by="test-maintainer")

    assert (result.was, result.in_force) == ("active", None)
    surfaces = _surfaces(conn)
    assert "test_new" not in set().union(*surfaces.values())
    # The superseded edition isn't brought back: nobody asked for that activation.
    assert surfaces == {"vector": set(), "keyword": set(), "course": set(), "editions": set(),
                        "link": {"test_old"}}  # fmt: skip
    assert _rows(conn)["test_old"][0] == "superseded"


def test_a_withdrawn_superseded_edition_loses_its_link_and_nothing_else_changes(conn):
    result = withdraw(conn, "test_old", withdrawn_by="test-maintainer")

    assert (result.was, result.in_force) == ("superseded", "test_new")
    assert _surfaces(conn) == {"vector": {"test_new"}, "keyword": {"test_new"},
                               "course": {"test_new"}, "editions": {"test_new"},
                               "link": {"test_new"}}  # fmt: skip


def test_it_records_who_withdrew_it_and_when_and_keeps_the_rows(conn):
    withdraw(conn, "test_new", withdrawn_by="  test-maintainer ")

    status, by, at = _rows(conn)["test_new"]
    assert (status, by) == ("withdrawn", "test-maintainer")
    assert at is not None
    # The activation's record stays: when it was in force is part of its history.
    kept = conn.execute(
        "SELECT (SELECT count(*) FROM document_chunks WHERE source = 'test_new'), "
        "(SELECT count(*) FROM courses WHERE source = 'test_new')"
    ).fetchone()
    assert kept == (1, 1)


def test_a_withdrawn_edition_cannot_be_activated_again(conn):
    withdraw(conn, "test_new", withdrawn_by="test-maintainer")
    with pytest.raises(RegistryError, match="withdrawn and stays so"):
        activate(conn, "test_new", activated_by="test-maintainer")


class _FailsOn:
    """The connection, except that one statement raises: a crash after the update."""

    def __init__(self, conn, statement: str):
        self._conn = conn
        self._statement = statement

    def transaction(self):
        return self._conn.transaction()

    def execute(self, query, *args, **kwargs):
        if query == self._statement:
            raise RuntimeError("simulated failure")
        return self._conn.execute(query, *args, **kwargs)


def test_a_failure_after_the_update_changes_nothing(conn):
    before = _rows(conn)
    with pytest.raises(RuntimeError, match="simulated failure"):
        withdraw(_FailsOn(conn, IN_FORCE_FOR_DOCUMENT_SQL), "test_new", withdrawn_by="test-x")

    # The update ran, and was undone with the transaction.
    assert _rows(conn) == before
    assert _surfaces(conn)["vector"] == {"test_new"}


@pytest.mark.parametrize(
    ("edition", "by", "message"),
    [
        ("test_missing", "test-maintainer", "no edition"),
        ("test_draft", "test-maintainer", "is a draft"),
        ("test_gone", "test-maintainer", "already withdrawn"),
        ("test_new", "   ", "--by is empty"),
        ("test_courses", "test-maintainer", "holding the course tables"),
    ],
)
def test_it_refuses_and_changes_nothing(conn, edition, by, message):
    add_edition(conn, "test_draft", document_id="test_catalog", status="draft")
    add_edition(conn, "test_gone", document_id="test_catalog", status="withdrawn")
    add_edition(conn, "test_courses", document_id="test_course_catalog", status="active",
                course_tables=True)  # fmt: skip
    statuses = "SELECT id, status, withdrawn_by, withdrawn_at FROM document_editions ORDER BY id"
    before = conn.execute(statuses).fetchall()

    with pytest.raises(RegistryError, match=message):
        withdraw(conn, edition, withdrawn_by=by)

    assert conn.execute(statuses).fetchall() == before


def test_past_the_checks_the_update_itself_still_refuses_a_draft(conn, monkeypatch):
    # The backstop: the UPDATE is guarded by status, and anything but one row changed raises.
    add_edition(conn, "test_draft", document_id="test_catalog", status="draft")
    monkeypatch.setattr(registry, "_check_can_withdraw", lambda *_args: "active")
    before = _rows(conn)

    with pytest.raises(RegistryError, match="changed 0 rows"):
        withdraw(conn, "test_draft", withdrawn_by="test-maintainer")

    assert _rows(conn) == before


def test_the_cli_fails_when_the_table_does_not_show_the_withdrawal(conn, monkeypatch, capsys):
    # A clean return proves nothing (CLAUDE.md): the CLI trusts only what it reads back.
    fake = registry.Withdrawal("test_new", "active", None)
    monkeypatch.setattr(registry, "withdraw", lambda *_args, **_kwargs: fake)

    assert registry.main(["withdraw", "test_new", "--by", "test-maintainer"]) == 1
    assert "FAILED: the edition isn't withdrawn after the update" in capsys.readouterr().out


def test_a_superseded_course_tables_edition_can_be_withdrawn(conn):
    # Only the active one is needed by query_courses; an old catalog can go.
    add_edition(conn, "test_old_courses", document_id="test_catalog", status="superseded",
                course_tables=True)  # fmt: skip
    assert withdraw(conn, "test_old_courses", withdrawn_by="test-maintainer").was == "superseded"


def test_the_cli_says_loudly_when_a_document_has_no_edition_in_force(conn, capsys):
    assert registry.main(["withdraw", "test_new", "--by", "test-maintainer"]) == 0
    out = capsys.readouterr().out
    assert "withdrew test_new (was active)" in out
    assert "test_new: withdrawn, activated by None at None, withdrawn by test-maintainer" in out
    assert "WARNING: its document has NO edition in force" in out


def test_the_cli_names_the_edition_still_in_force(conn, capsys):
    assert registry.main(["withdraw", "test_old", "--by", "test-maintainer"]) == 0
    out = capsys.readouterr().out
    assert "its document's edition in force: test_new" in out
    assert "WARNING" not in out


def test_the_cli_refuses_and_says_why(conn, capsys):
    assert registry.main(["withdraw", "test_missing", "--by", "test-maintainer"]) == 1
    assert "refused: no edition 'test_missing' in document_editions. Nothing changed." in (
        capsys.readouterr().out
    )
