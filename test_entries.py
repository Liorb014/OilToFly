"""entries.py: the history of entries to the owner's four games, and how the other games send theirs."""
import json
import os
import secrets
import tempfile
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("OILTOFLY_DB", os.path.join(tempfile.mkdtemp(), "test.db"))
os.environ["CLEANUP_EVERY_MINUTES"] = "0"
os.environ["STATS_LOG_SECONDS"] = "0"
os.environ["RATE_PER_SECOND"] = os.environ["RATE_BURST"] = os.environ["SIGNUPS_PER_HOUR"] = "100000"

import pytest
from fastapi.testclient import TestClient

import db
import entries
import server

client = TestClient(server.app)
OWNER = {"Authorization": "Bearer test-owner-key"}


class Clock:
    """The server's clock, moved by hand."""
    def __init__(self):
        self.at = datetime(2027, 3, 1, 12, tzinfo=timezone.utc)

    def __call__(self):
        return self.at

    def on(self, seconds):
        self.at += timedelta(seconds=seconds)
        entries.marked.clear()  # as if MARK_EVERY had passed


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(server, "moment", c)
    monkeypatch.setenv("STATS_KEY", "test-owner-key")
    with db.transaction(write=True) as con:
        for table in ("entries", "visitors"):
            con.execute(f"DELETE FROM {table}")
        con.execute("UPDATE players SET entry = NULL")
    entries.marked.clear()
    return c


def player(name):
    r = client.post("/players", json={"username": f"{name}_{secrets.token_hex(3)}"})
    assert r.status_code == 201, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def history(kind="player", **extra):
    r = client.get("/entries", params={"kind": kind, **extra}, headers=OWNER)
    assert r.status_code == 200, r.text
    return r.json()["entries"]


def lengths(rows):
    return [round((datetime.fromisoformat(r["end"]) - datetime.fromisoformat(r["start"])).total_seconds()) for r in rows]


def game_with_bot(host):
    gid = client.post("/games", json={"name": "Secret plan"}, headers=host).json()["id"]
    assert client.post(f"/games/{gid}/bots", json={"level": "easy"}, headers=host).status_code == 200
    return gid


def ms(at):
    return int(at.timestamp() * 1000)


def send(*rows, headers=OWNER):
    return client.post("/entries", json={"entries": list(rows)}, headers=headers).status_code


def test_only_the_owner_reads_or_writes_the_history(clock, monkeypatch):
    for headers in ({}, {"Authorization": "Bearer wrong"}, player("hist_x")):
        assert client.get("/entries", headers=headers).status_code == 401
        assert send(headers=headers) == 401
    monkeypatch.delenv("STATS_KEY")
    assert client.get("/entries", headers=OWNER).status_code == 404
    assert send() == 404


def test_a_player_is_one_entry_from_the_waiting_room_to_the_end(clock):
    a = player("hist_a")
    gid = game_with_bot(a)
    stamp = lambda: client.get(f"/games/{gid}/stamp", headers=a)
    assert stamp().status_code == 200
    assert [(r["game"], r["now"], r["exact"], r["people"]) for r in history()] == [("oiltofly", True, True, 1)]
    clock.on(60)
    stamp()
    client.post(f"/games/{gid}/start", headers=a)
    clock.on(100)  # dropped out for a moment
    stamp()
    assert lengths(history()) == [160]
    clock.on(20)
    client.post(f"/games/{gid}/leave", json={}, headers=a)
    assert (lengths(history()), history()[0]["now"]) == ([180], False)
    clock.on(119)  # back within two minutes: still the same entry
    stamp()
    assert (lengths(history()), history()[0]["now"]) == ([299], True)
    clock.on(121)  # later than that: a new one
    stamp()
    clock.on(31)  # and gone without a word
    assert [r["now"] for r in history()] == [False, False]
    assert lengths(history()) == [0, 299]


def test_a_finished_game_someone_looks_back_at_is_no_entry(clock):
    a = player("hist_b")
    gid = game_with_bot(a)
    db.run("UPDATE games SET status = 'finished' WHERE id = ?", (gid,))
    client.get(f"/games/{gid}/stamp", headers=a)
    assert history() == []


def test_many_requests_at_once_start_one_entry(clock):
    a = player("hist_c")
    gid = game_with_bot(a)

    def ask(_):
        entries.marked.clear()
        return client.get(f"/games/{gid}/stamp", headers=a).status_code
    with ThreadPoolExecutor(8) as pool:
        assert set(pool.map(ask, range(24))) == {200}
    assert len(history()) == 1


def test_a_trouble_with_the_history_never_stops_a_game(clock, monkeypatch):
    a = player("hist_d")
    gid = game_with_bot(a)
    monkeypatch.setattr(entries, "stamp", lambda at: 1 / 0)
    assert client.get(f"/games/{gid}/stamp", headers=a).status_code == 200
    assert client.post(f"/games/{gid}/leave", json={}, headers=a).status_code == 200


def test_a_visitor_is_a_tab_that_never_went_into_a_game(clock):
    def tab(tab_id, **more):
        assert client.post("/here", json={"id": tab_id, **more}).status_code == 204
    tab("tab-only-looking")
    tab("tab-then-plays")
    assert [r["now"] for r in history("visitor")] == [True, True]
    clock.on(30)
    tab("tab-only-looking", playing=False)
    tab("tab-then-plays", playing=True)
    assert lengths(history("visitor")) == [30]
    clock.on(30)
    tab("tab-then-plays")  # back on the first page after a game: still not a visitor
    assert lengths(history("visitor")) == [30]
    clock.on(200)
    tab("tab-only-looking")  # on screen again after a while: a new visit
    assert [(r["now"], n) for r, n in zip(history("visitor"), lengths(history("visitor")))] == [(True, 0), (False, 30)]
    assert history("player") == []


def test_the_other_games_send_their_entries(clock):
    t = clock.at
    one = {"id": "entry-0001", "game": "colonist", "kind": "player", "start": ms(t), "end": ms(t), "inside": True}
    assert send(one) == 204
    clock.on(300)
    assert send({**one, "end": ms(clock.at)}, {**one, "id": "entry-0002", "game": "fingler", "kind": "visitor"}) == 204
    assert [(r["game"], r["now"]) for r in history()] == [("colonist", True)]
    assert lengths(history()) == [300]
    clock.on(60)
    assert send({**one, "end": ms(clock.at), "inside": False}) == 204
    assert send({**one, "end": ms(t) + 1000, "inside": True}) == 204  # an older note that arrived late changes nothing
    assert (lengths(history()), history()[0]["now"]) == ([360], False)
    assert send({"id": "entry-0002", "game": "fingler", "drop": True}, {"id": "entry-0001", "game": "colonist", "drop": True}) == 204
    assert history("visitor") == [] and len(history()) == 1  # only visitors can be dropped


def test_a_game_without_the_key_proves_its_entries_are_its_own(clock, monkeypatch):
    class Casino(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            self.send_response(204 if self.path == "/api/entry-proof?proof=" + "p" * 40 else 404)
            self.end_headers()

        def log_message(self, *_):
            pass
    asked, casino = [], ThreadingHTTPServer(("127.0.0.1", 0), Casino)
    threading.Thread(target=casino.serve_forever, daemon=True).start()
    monkeypatch.setitem(entries.PROVES_AT, "casino", f"http://127.0.0.1:{casino.server_port}/api/entry-proof")
    row = {"id": "entry-0009", "game": "casino", "kind": "player", "start": ms(clock.at), "end": ms(clock.at)}
    other = {**row, "id": "entry-0010", "game": "colonist"}
    try:
        for rows, proof in (([row], "q" * 40), ([row], "p"), ([row], "p" * 40 + "/../x"), ([other], "p" * 40),
                            ([row, other], "p" * 40), ([], "p" * 40)):
            assert send(*rows, headers={"X-Entry-Proof": proof}) == 401, (rows, proof)
        assert len(asked) == 1 and history() == []  # only a proof that could be one is worth asking about
        assert send(row, headers={"X-Entry-Proof": "p" * 40}) == 204
        assert [r["game"] for r in history()] == ["casino"]
    finally:
        casino.shutdown()
        casino.server_close()
    assert send(row, headers={"X-Entry-Proof": "p" * 40}) == 401  # the game doesn't answer


def test_a_server_whose_history_is_kept_elsewhere_hands_it_on(clock, monkeypatch, caplog):
    class Keeper(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append((self.path, self.headers["Authorization"], self.headers["X-History-Asked"]))
            status, body = answers.pop(0)
            self.send_response(status)
            if status == 302:
                self.send_header("Location", f"http://127.0.0.1:{keeper.server_port}/somewhere-else")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *_):
            pass
    there = {"game": "casino", "start": "2027-03-01T10:00:00.000+00:00", "end": "2027-03-01T10:05:00.000+00:00",
             "people": 1, "now": False, "exact": True}
    asked, keeper = [], ThreadingHTTPServer(("127.0.0.1", 0), Keeper)
    threading.Thread(target=keeper.serve_forever, daemon=True).start()
    assert send({"id": "entry-0011", "game": "fingler", "kind": "player", "start": ms(clock.at), "end": ms(clock.at)}) == 204
    monkeypatch.setenv("HISTORY_AT", f" http://127.0.0.1:{keeper.server_port}/ ")

    def ask(query="", **headers):
        r = client.get(f"/entries{query}", headers={**OWNER, **headers})
        return r.status_code, r.json()
    try:
        answers = [(200, json.dumps({"entries": [there], "more": True}))]
        assert ask("?kind=player&game=casino&before=2027-03-01T11:00:00.000%2B00:00") == (200, {"entries": [there], "more": True})
        assert asked == [("/entries?kind=player&game=casino&before=2027-03-01T11:00:00.000%2B00:00", OWNER["Authorization"], "1")]
        # Only the owner, and only questions that make sense, get as far as the other server.
        assert client.get("/entries", headers={"Authorization": "Bearer guess"}).status_code == 401
        assert ask("?kind=names")[0] == 422 and len(asked) == 1
        # Two servers that point at each other: the one that is asked answers from its own database.
        assert [r["game"] for r in ask(**{"X-History-Asked": "1"})[1]["entries"]] == ["fingler"] and len(asked) == 1
        # A trouble there is an error here: never an empty list, never "wrong key", and the key follows no redirect.
        for bad in ((401, "{}"), (500, "oops"), (302, ""), (200, "<html>waking up</html>"), (200, "[]"), (200, '{"entries": 1, "more": 0}'),
                    (200, '{"entries": [{"game": "casino"}], "more": false}')):
            answers = [bad]
            assert ask()[0] == 502, bad
        assert len(asked) == 8 and "/somewhere-else" not in [a[0] for a in asked]
        assert "its STATS_KEY is another one" in caplog.text and "test-owner-key" not in caplog.text
    finally:
        keeper.shutdown()
        keeper.server_close()
    assert ask()[0] == 502  # it doesn't answer at all


def test_the_second_server_adds_the_oiltofly_games_played_on_it(clock, monkeypatch):
    def row(minutes_ago, game, kind="player"):
        at = entries.stamp(clock.at - timedelta(minutes=minutes_ago))
        return {"game": game, "start": at, "end": at, "people": 1, "now": False, "exact": True}

    def page_there(address, query, key):
        """What the server that keeps the history would answer to the same question."""
        q = dict(urllib.parse.parse_qsl(query))
        rows = [r for r in there if q.get("game") in (None, r["game"]) and r["start"] < q.get("before", "3")]
        limit = int(q["limit"])
        return {"entries": rows[:limit], "more": len(rows) > limit}

    def pages(**query):
        """All the pages one after the other, as the activity page's "more" button asks for them."""
        got, more = [], True
        while more:
            older = {"before": got[-1][-1]["start"]} if got else {}
            page = client.get("/entries", params={**query, **older}, headers=OWNER).json()
            got.append(page["entries"])
            more = page["more"]
        return got

    def ago(rows):
        return [round((clock.at - datetime.fromisoformat(r["start"])).total_seconds() / 60) for r in rows]

    # Here: two players and a visitor of OilToFly, and a row another game sent before it was pointed elsewhere.
    with db.transaction(write=True) as con:
        for minutes, game, kind in ((3, "oiltofly", "player"), (6, "oiltofly", "player"), (4, "oiltofly", "visitor"),
                                    (5, "casino", "player")):
            entries.begin(con, game, kind, clock.at - timedelta(minutes=minutes))
    there = [row(m, g) for m, g in ((1, "casino"), (2, "oiltofly"), (5, "casino"), (7, "colonist"), (8, "oiltofly"))]
    monkeypatch.setenv("HISTORY_AT", "http://127.0.0.1:9")
    monkeypatch.setattr(entries, "page_from", page_there)
    whole = [1, 2, 3, 5, 6, 7, 8]
    assert [ago(p) for p in pages(kind="player", limit=100)] == [whole]
    for limit in range(1, 8):  # whatever the size of a page, nothing is missing and nothing comes twice
        got = pages(kind="player", limit=limit)
        assert [m for p in got for m in ago(p)] == whole and all(len(p) == limit for p in got[:-1]), limit
    assert ago(pages(kind="player", game="oiltofly", limit=2)[0]) == [2, 3]
    assert ago(pages(kind="player", game="casino", limit=9)[0]) == [1, 5]  # the row that is kept there, not the one here
    there.clear()
    assert [r["game"] for r in pages(kind="visitor", limit=9)[0]] == ["oiltofly"]
    # The server that keeps the history gets only what is here, without asking back.
    monkeypatch.setattr(entries, "page_from", None)
    r = client.get("/entries", headers={**OWNER, "X-History-Asked": "1"})
    assert ago(r.json()["entries"]) == [3, 5, 6]


def test_an_entry_whose_game_went_silent_is_no_longer_now(clock):
    assert send({"id": "entry-0003", "game": "casino", "kind": "player", "start": ms(clock.at), "end": ms(clock.at), "inside": True}) == 204
    clock.on(11 * 60)
    assert history()[0]["now"] is True
    clock.on(2 * 60)
    assert history()[0]["now"] is False


def test_what_the_other_games_may_not_send(clock):
    good = {"id": "entry-0004", "game": "colonist", "kind": "player", "start": 1, "end": 2}
    for bad in ({"id": "x"}, {"id": "a b c d e f"}, {"game": "oiltofly"}, {"game": "chess"}, {"kind": "bot"}, {"start": -1}, {"end": "soon"}):
        assert send({**good, **bad}) == 422, bad
    assert send(*[{**good, "id": f"entry-{i:05}"} for i in range(201)]) == 422
    assert history() == []
    ahead = ms(clock.at + timedelta(days=1))
    assert send({**good, "start": ahead, "end": ahead}) == 204  # a game whose clock is wrong
    assert history()[0]["end"] == entries.stamp(clock.at)


def test_made_up_visitors_cannot_fill_the_database(clock, monkeypatch):
    monkeypatch.setattr(entries, "VISITORS_A_DAY", 3)
    for i in range(5):
        client.post("/here", json={"id": f"made-up-{i}"})
    row = {"game": "colonist", "kind": "visitor", "start": ms(clock.at), "end": ms(clock.at)}
    assert send(*[{**row, "id": f"sent-up-{i}"} for i in range(5)], {**row, "id": "a-player-1", "kind": "player"}) == 204
    assert (len(history("visitor")), len(history())) == (3, 1)


def test_older_entries_come_page_by_page_and_by_game(clock):
    for i in range(5):
        at = ms(clock.at - timedelta(hours=i))
        send({"id": f"page-{i:05}", "game": ("colonist", "fingler")[i % 2], "kind": "player", "start": at, "end": at + 1000 * i})
    first = client.get("/entries", params={"limit": 2}, headers=OWNER).json()
    assert (lengths(first["entries"]), first["more"]) == ([0, 1], True)
    rest = client.get("/entries", params={"limit": 3, "before": first["entries"][-1]["start"]}, headers=OWNER).json()
    assert (lengths(rest["entries"]), rest["more"]) == ([2, 3, 4], False)
    assert lengths(history(game="fingler")) == [1, 3]
    assert client.get("/entries", params={"game": "chess"}, headers=OWNER).status_code == 422


def test_the_history_never_says_who_it_was(clock):
    a = player("hist_named")
    gid = game_with_bot(a)
    client.get(f"/games/{gid}/stamp", headers=a)
    text = client.get("/entries", headers=OWNER).text
    assert "hist_named" not in text and "Secret plan" not in text
    assert set(history()[0]) == {"game", "start", "end", "people", "now", "exact"}


def test_the_activity_page_shows_the_history():
    page = (Path(server.__file__).parent / "leads" / "index.html").read_text(encoding="utf-8")
    assert "/entries?" in page and 'data-tab="history"' in page
    for game in entries.GAMES:  # a name for every game in the list
        assert f'id: "{game}"' in page
