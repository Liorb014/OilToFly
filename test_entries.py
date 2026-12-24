"""entries.py: the history of entries to the owner's four games, how the other games send theirs, and which of them are
told to the owner's phone (push.py; what goes out is tested in test_push.py)."""
import json
import os
import secrets
import tempfile
import threading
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
import push
import server
from test_push import Browser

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


def test_the_history_says_who_went_in_and_nothing_else(clock):
    a = player("hist_named")
    gid = game_with_bot(a)
    client.get(f"/games/{gid}/stamp", headers=a)
    client.post("/here", json={"id": "tab-of-nobody"})
    assert "Secret plan" not in client.get("/entries", headers=OWNER).text  # the game's own name
    assert set(history()[0]) == {"game", "name", "start", "end", "people", "now", "exact"}
    assert [r["name"].startswith("hist_named") for r in history()] == [True]
    assert [r["name"] for r in history("visitor")] == [None]
    assert client.get("/entries").status_code == 401 and client.get("/entries", headers=a).status_code == 401


@pytest.fixture
def told(clock, monkeypatch):
    """What push.py was asked to tell the owner: (game, name, start)."""
    calls = []
    monkeypatch.setattr(push, "entered", lambda game, name, at, entry: calls.append((game, name, at)))
    return calls


def test_a_player_going_in_is_told_once_with_their_name(clock, told):
    r = client.post("/players", json={"username": f"told_{secrets.token_hex(3)}"}).json()
    a = {"Authorization": f"Bearer {r['token']}"}
    client.post("/here", json={"id": "tab-of-told"})  # a visitor so far: nobody hears of that
    gid = game_with_bot(a)
    stamp = lambda: client.get(f"/games/{gid}/stamp", headers=a)
    assert told == []
    stamp()
    assert told == [("oiltofly", r["username"], clock.at)]
    clock.on(60)
    client.post(f"/games/{gid}/start", headers=a)
    stamp()
    client.post(f"/games/{gid}/leave", json={}, headers=a)
    clock.on(110)  # back within two minutes
    stamp()
    assert len(told) == 1
    clock.on(130)
    stamp()
    assert len(told) == 2


def test_the_other_games_send_a_name_that_is_told_and_kept(clock, told):
    row = {"game": "fingler", "kind": "player", "start": ms(clock.at), "end": ms(clock.at), "inside": True}
    assert send({**row, "id": "named-0001", "name": "Dana"}, {**row, "id": "named-0002", "kind": "visitor", "name": "Nobody"},
                {**row, "id": "named-0003"}) == 204
    assert sorted(str(r["name"]) for r in history()) == ["Dana", "None"] and [r["name"] for r in history("visitor")] == [None]
    clock.on(300)
    # The first name stays, also when a later note has none; one who chose a name only after going in gets it then.
    assert send({**row, "id": "named-0001", "name": "Dana 2", "end": ms(clock.at)}, {**row, "id": "named-0003", "name": "  דנה\n"}) == 204
    clock.on(300)
    assert send({**row, "id": "named-0001", "end": ms(clock.at)}, {**row, "id": "named-0003", "end": ms(clock.at)}) == 204
    assert sorted(r["name"] for r in history()) == ["Dana", "דנה"]
    assert [(game, name) for game, name, _ in told] == [("fingler", "Dana"), ("fingler", None)]
    # Whatever a name looks like, or none at all, its entry is taken: a name must never cost the history a row.
    odd = [None, 7, ["x"], {"a": 1}, "x" * 5000, "half an emoji \ud83d"]
    for i, name in enumerate(odd):
        body = json.dumps({"entries": [{**row, "id": f"odd-name-{i}", "name": name}]})
        r = client.post("/entries", content=body, headers={**OWNER, "Content-Type": "application/json"})
        assert r.status_code == 204, (name, r.text)
    assert send({**row, "id": "nameless-1"}) == 204
    assert len(history()) == len(odd) + 3 and len(told) == len(odd) + 3
    assert {r["name"] for r in history()} == {"Dana", "דנה", None, "x" * push.NAME_LENGTH, "half an emoji"}


def test_only_the_owner_turns_notifications_on_and_off(clock, monkeypatch):
    db.run("DELETE FROM phones")
    phone = Browser("mine")
    monkeypatch.setattr(push, "deliver", lambda address, body, headers: phone.take(body, headers))
    asks = (("get", "/push", None), ("post", "/push", phone.keys), ("post", "/push/off", {"address": phone.address}))
    for headers in ({}, {"Authorization": "Bearer wrong"}, player("push_x")):
        for method, path, body in asks:
            r = getattr(client, method)(path, headers=headers, **({"json": body} if body else {}))
            assert r.status_code == 401 and "key" not in r.json(), path
    assert db.rows("SELECT * FROM phones") == []

    assert client.get("/push", headers=OWNER).json() == {"key": push.public()}
    assert client.post("/push", json=phone.keys, headers=OWNER).json() == {"sent": None, "app": False} and phone.got == []
    assert client.post("/push", json={**phone.keys, "hello": True}, headers=OWNER).json() == {"sent": True, "app": False}
    assert [m["tag"] for m in phone.got] == ["hello"] and len(push.phones()) == 1
    phone.answers = [403]
    assert client.post("/push", json={**phone.keys, "hello": True}, headers=OWNER).json() == {"sent": False, "app": False}
    assert client.post("/push", json={**phone.keys, "app": True}, headers=OWNER).json() == {"sent": None, "app": True}
    assert client.post("/push", json=Browser("another").keys, headers=OWNER).json() == {"sent": None, "app": True}
    assert client.post("/push/off", json={"address": Browser("another").address}, headers=OWNER).status_code == 204
    for bad in ({"address": "https://example.com/x"}, {"p256dh": "x"}, {"auth": ""}, {"address": "x" * 1001}):
        assert client.post("/push", json={**phone.keys, **bad}, headers=OWNER).status_code == 422, bad
    assert client.post("/push/off", json={"address": phone.address}, headers=OWNER).status_code == 204
    assert push.phones() == []
    monkeypatch.delenv("STATS_KEY")
    for method, path, body in asks:
        assert getattr(client, method)(path, headers=OWNER, **({"json": body} if body else {})).status_code == 404


def test_the_activity_page_may_turn_notifications_on_from_its_own_address(clock):
    asks = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization,content-type"}
    r = client.options("/push", headers={"Origin": server.LEADS, **asks})
    assert r.status_code == 200 and "POST" in r.headers["access-control-allow-methods"]
    assert "access-control-allow-origin" not in client.options("/push", headers={"Origin": "https://example.com", **asks}).headers


def test_the_activity_page_shows_the_history():
    page = (Path(server.__file__).parent / "leads" / "index.html").read_text(encoding="utf-8")
    assert "/entries?" in page and 'data-tab="history"' in page
    for game in entries.GAMES:  # a name for every game in the list
        assert f'id: "{game}"' in page
