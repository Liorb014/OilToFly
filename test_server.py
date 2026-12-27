from itertools import combinations
import heapq
import math
import os
import random
import re
import secrets
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

os.environ["OILTOFLY_DB"] = os.path.join(tempfile.mkdtemp(), "test.db")
os.environ["CLEANUP_EVERY_MINUTES"] = "0"  # no background cleanup during the tests
os.environ["STATS_LOG_SECONDS"] = "0"  # nor lines about who is playing
os.environ["RATE_PER_SECOND"] = os.environ["RATE_BURST"] = os.environ["SIGNUPS_PER_HOUR"] = "100000"

import pytest
from fastapi.testclient import TestClient

import game
import limits
import maps
import server

client = TestClient(server.app)


RUN = secrets.token_hex(3)


def player(name):
    r = client.post("/players", json={"username": f"{name}_{RUN}", "country": "IL"})
    assert r.status_code == 201, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def new_game(host, **extra):
    return client.post("/games", json={"name": "g", **extra}, headers=host).json()["id"]


def bot_move(state, pid):
    """A simple legal move: claim when possible (longest first), otherwise draw."""
    me = state["players"][str(pid)]
    if me["offer"]:
        return {"type": "keep_tickets", "tickets": me["offer"][:2]}
    if not state["drawn"]:
        for route in sorted(maps.MAPS[state["map"]]["routes"], key=lambda r: -r["length"]):
            for color in maps.COLORS:
                try:
                    game.route_cost(state, pid, route["id"], color)
                    return {"type": "claim", "route": route["id"], "color": color}
                except game.RuleError:
                    pass
    if state["deck"] or state["discard"]:
        return {"type": "draw_deck"}
    for i, card in enumerate(state["market"]):
        if card != "wild" or not state["drawn"]:
            return {"type": "draw_market", "index": i}
    return {"type": "draw_tickets"} if state["ticket_deck"] else {"type": "pass"}


def cards_total(state):
    return len(state["deck"] + state["discard"] + state["market"]) + sum(
        len(p["hand"]) for p in state["players"].values())


@pytest.mark.parametrize("map_id", list(maps.MAPS))
@pytest.mark.parametrize("count", [2, 3, 4, 5])
def test_whole_games_finish_and_nothing_is_lost(count, map_id):
    for seed in range(10):
        game.rng = random.Random(seed)
        ids = list(range(1, count + 1))
        state = game.new_game(ids, map_id, ("quick", "normal")[seed % 2])
        for pid in ids:
            game.apply(state, pid, bot_move(state, pid))
        for _ in range(3000):
            if state["phase"] == "finished":
                break
            game.apply(state, game.current(state), bot_move(state, game.current(state)))
            assert cards_total(state) == 86
        assert state["phase"] == "finished"
        assert all(p["planes"] >= 0 for p in state["players"].values())
        assert len(state["results"]) == count


@pytest.mark.parametrize("map_id", list(maps.MAPS))
def test_map_is_consistent(map_id):
    m = maps.MAPS[map_id]
    for r in m["routes"]:
        assert r["a"] in m["cities"] and r["b"] in m["cities"] and r["color"] in maps.COLORS + ["any"]
    assert set(m["cities"]) == set(m["countries"]) == set(m["labels"])
    every = [r["id"] for r in m["routes"]]
    assert len(m["tickets"]) >= 15
    assert all(game.connected(m["routes"], every, a, b) for a, b, _ in m["tickets"])


def test_no_two_routes_cross():
    side = lambda p, q, r: (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    for key, m in maps.MAPS.items():
        pieces = [(r["id"], a, b) for r in m["routes"] for a, b in zip(r["lines"][0], r["lines"][0][1:])]
        for (i, a, b), (j, c, d) in combinations(pieces, 2):
            assert i == j or not (side(a, b, c) * side(a, b, d) < 0 and side(c, d, a) * side(c, d, b) < 0), (key, i, j)


def ways(routes, a, b):
    """The route ids of one shortest way from a to b, in travel order."""
    todo, seen = [(0, a, [])], set()
    while todo:
        total, city, path = heapq.heappop(todo)
        if city == b:
            return path
        if city not in seen:
            seen.add(city)
            for r in routes:
                if city in (r["a"], r["b"]):
                    other = r["b"] if city == r["a"] else r["a"]
                    heapq.heappush(todo, (total + r["length"], other, path + [r["id"]]))


@pytest.mark.parametrize("map_id", list(maps.MAPS))
def test_every_ticket_pays_its_distance_from_either_end(map_id):
    m = maps.MAPS[map_id]
    for t, (a, b, points) in enumerate(m["tickets"]):
        path = ways(m["routes"], a, b)
        assert points == maps.ticket_points(sum(m["routes"][i]["length"] for i in path)) and 4 <= points <= 26
        for order in (path, path[::-1], path[1::2] + path[::2]):  # from a, from b, from the middle
            state = game.new_game([1, 2], map_id)
            state["phase"] = "play"
            me = state["players"]["1"]
            me.update(tickets=[t], offer=[])
            for step, route_id in enumerate(order):
                state["turn"] = 0
                me.update(hand=["wild"] * 6, planes=30)
                before, was_linked = me["score"], game.connected(m["routes"], me["routes"], a, b)
                text = game.apply(state, 1, {"type": "claim", "route": route_id, "color": "wild"})
                assert "ticket" not in text  # everyone sees the move; only the player sees the points
                linked = game.connected(m["routes"], me["routes"], a, b)
                paid = points if linked and not was_linked else 0
                assert me["score"] - before == game.POINTS[m["routes"][route_id]["length"]] + paid
            assert me["done"] == [t] and game.view(state, 1)["me"]["tickets"][0]["done"]
            game._finish(state)
            result = next(r for r in state["results"] if r["player_id"] == 1)
            assert result["ticket_points"] == points and result["total"] == me["score"]
            assert result["route_points"] == sum(game.POINTS[m["routes"][i]["length"]] for i in path)


def seg_gap(p, q, box):
    """Shortest distance between the line from p to q and a box (left, top, right, bottom); 0 when they touch."""
    steps = max(2, int(math.dist(p, q) / 2))
    return min(gap_to((p[0] + (q[0] - p[0]) * i / steps, p[1] + (q[1] - p[1]) * i / steps), box) for i in range(steps + 1))


def gap_to(point, box):
    return math.dist(point, (max(box[0], min(point[0], box[2])), max(box[1], min(point[1], box[3]))))


def near(a, b, pad):
    return a[0] < b[2] + pad and b[0] < a[2] + pad and a[1] < b[3] + pad and b[1] < a[3] + pad


@pytest.mark.parametrize("map_id", list(maps.MAPS))
def test_nothing_on_the_map_touches(map_id):
    m = maps.MAPS[map_id]
    signs = [(x - w / 2, y - 22, x + w / 2, y + 22) for x, y, w in m["labels"].values()]
    signs += [(x - len(t) * 13.5 - 8, y - 22, x + len(t) * 13.5 + 8, y + 22) for t, x, y in m["areas"]]
    lines = [(r["id"], p, q) for r in m["routes"] for p, q in zip(r["lines"][0], r["lines"][0][1:])]
    barrels = [(r["id"], (x - 14, y - 17, x + 14, y + 17)) for r in m["routes"] for x, y, _ in r["spots"]]
    for a, b in combinations(signs, 2):
        assert not near(a, b, 10), ("name and name", a, b)
    for box in signs:
        assert all(seg_gap(p, q, box) >= 14 for _, p, q in lines), ("name and line", box)
        assert not any(near(box, barrel, 10) for _, barrel in barrels), ("name and barrel", box)
        assert all(gap_to(city, box) >= 17 for city in m["cities"].values()), ("name and city dot", box)
    for (_, a), (_, b) in combinations(barrels, 2):
        assert math.hypot((a[0] - b[0]) / 36, (a[1] - b[1]) / 40) >= 1, ("barrel and barrel", a, b)
    for route_id, barrel in barrels:
        assert all(i == route_id or seg_gap(p, q, barrel) >= 8 for i, p, q in lines), ("barrel and line", route_id)
        assert all(gap_to(city, barrel) >= 24 for city in m["cities"].values()), ("barrel and city dot", route_id)
    for x, y in m["ships"]:
        ship = (x - 40, y - 34, x + 40, y + 30)
        assert not any(near(ship, sign, 6) for sign in signs), ("ship and name", x, y)
        assert not any(near(ship, barrel, 6) for _, barrel in barrels), ("ship and barrel", x, y)
        assert all(seg_gap(p, q, ship) >= 8 for _, p, q in lines), ("ship and line", x, y)
        assert all(gap_to(city, ship) >= 14 for city in m["cities"].values()), ("ship and city", x, y)
    for route in m["routes"]:
        for name, city in m["cities"].items():
            if name not in (route["a"], route["b"]):
                assert all(seg_gap(p, q, (*city, *city)) >= 60 for i, p, q in lines if i == route["id"]), (name, route["id"])


def test_ticket_points_are_4_to_24_and_a_little_more_for_very_far_ones():
    assert [maps.ticket_points(n) for n in (2, 4, 9, 24, 29, 30, 37, 38, 60)] == [4, 4, 9, 24, 24, 25, 25, 26, 26]


@pytest.mark.parametrize("map_id", list(maps.MAPS))
def test_every_city_stands_on_land(map_id):
    import re
    m = maps.MAPS[map_id]
    polygons = [[(float(x), float(y)) for x, y in re.findall(r"(-?\d+(?:\.\d+)?) (-?\d+(?:\.\d+)?)", ring)]
                for _, d in m["land"] for ring in d.split("Z") if ring.strip()]

    def inside(x, y, poly):
        hit = False
        for (x1, y1), (x2, y2) in zip(poly, poly[1:] + poly[:1]):
            if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
                hit = not hit
        return hit
    for name, (x, y) in m["cities"].items():
        assert sum(inside(x, y, poly) for poly in polygons) % 2 == 1 or any(inside(x, y, poly) for poly in polygons), name


def test_route_points_table_and_the_end_breakdown():
    assert game.POINTS == {1: 1, 2: 2, 3: 4, 4: 7, 5: 10, 6: 15}
    routes = maps.MAPS["world"]["routes"]
    four, five = (next(r for r in routes if r["length"] == n) for n in (4, 5))
    state = game.new_game([1, 2], "world")
    state["phase"] = "play"
    me = state["players"]["1"]
    me.update(tickets=[], offer=[])
    for route in (four, five):
        state["turn"] = 0
        me["hand"] = ["wild"] * 6
        game.apply(state, 1, {"type": "claim", "route": route["id"], "color": "wild"})
    game._finish(state)
    result = next(r for r in state["results"] if r["player_id"] == 1)
    assert [row[2:] for row in result["claimed"]] == [[4, 7], [5, 10]]
    assert result["route_points"] == 17 == sum(row[3] for row in result["claimed"])


@pytest.mark.parametrize("map_id", list(maps.MAPS))
def test_big_maps_have_48_planes_and_the_game_ends_when_the_map_is_full(map_id):
    m = maps.MAPS[map_id]
    assert maps.planes(map_id, "normal") == 48 and len(m["cities"]) >= 30 and sum(r["length"] for r in m["routes"]) >= 160
    state = game.new_game([1, 2, 3, 4, 5], map_id)
    state["phase"] = "play"
    for p in state["players"].values():
        p["offer"] = []
    for route in m["routes"][:-1]:
        state["owners"][str(route["id"])] = 2
    game._end_turn(state)
    assert state["final_turns"] is None  # one route is still free
    state["owners"][str(m["routes"][-1]["id"])] = 2
    game._end_turn(state)
    assert state["final_turns"] == 4  # the other four players; the one who filled the map doesn't play again


@pytest.mark.parametrize("count", [2, 3, 5])
def test_after_the_last_round_starts_only_the_others_play(count):
    state = game.new_game(list(range(1, count + 1)), "world")
    state["phase"] = "play"
    for p in state["players"].values():
        p["offer"] = []
    state["turn"] = 1
    ender = game.current(state)
    state["players"][str(ender)]["planes"] = game.LAST_ROUND_AT
    game._end_turn(state)
    played = []
    while state["phase"] != "finished":
        played.append(game.current(state))
        game._end_turn(state)
    assert sorted(played) == [p for p in state["order"] if p != ender]  # everyone else once, then the end


def test_world_has_one_city_each_in_usa_canada_and_greenland():
    countries = list(maps.MAPS["world"]["countries"].values())
    assert [countries.count(c) for c in ("USA", "CANADA", "GREENLAND")] == [1, 1, 1]


def test_ties_go_to_most_tickets_then_longest_path():
    def finished(*rows):  # (total, completed, longest) for players 1, 2, ...
        state = {"results": [{"player_id": i, "total": t, "completed": c, "longest": n, "bonus": 0}
                             for i, (t, c, n) in enumerate(rows, 1)]}
        state["results"].sort(key=game._rank, reverse=True)
        return game.winner(state)
    assert finished((50, 2, 9), (50, 3, 5)) == 2      # more tickets wins
    assert finished((50, 3, 9), (50, 3, 12)) == 2     # then the longer path, even with no bonus for either
    assert finished((50, 3, 12), (50, 3, 12)) is None  # still equal: a draw
    assert finished((51, 0, 0), (50, 9, 30)) == 1     # points come first


def test_longest_path():
    routes = maps.MAPS["world"]["routes"]
    ids = {frozenset((r["a"], r["b"])): r["id"] for r in routes}
    cities = sorted({c for r in routes for c in (r["a"], r["b"])})
    triangle = next([ids[frozenset(p)] for p in pairs] for pairs in (list(combinations(t, 2)) for t in combinations(cities, 3))
                    if all(frozenset(p) in ids for p in pairs))
    assert game.longest_path(routes, triangle) == sum(routes[i]["length"] for i in triangle)
    assert game.longest_path(routes, []) == 0


def test_five_player_limit_even_when_joining_at_once():
    people = [player(f"lim{i}") for i in range(9)]
    gid = new_game(people[0])
    with ThreadPoolExecutor(8) as pool:
        codes = list(pool.map(lambda h: client.post(f"/games/{gid}/join", headers=h).status_code, people[1:]))
    assert codes.count(200) == 4 and codes.count(409) == 4


def test_moves_are_checked_saved_and_private():
    a, b, outsider = player("alice"), player("bob"), player("eve")
    gid = new_game(a)
    url = f"/games/{gid}"
    client.post(f"{url}/join", headers=b)
    state = client.post(f"{url}/start", headers=a).json()

    def move(who, **body):
        version = client.get(url, headers=who).json()["version"]
        return client.post(f"{url}/moves", json={"version": version, **body}, headers=who)

    assert move(a, type="draw_deck").status_code == 409  # tickets not chosen yet
    for who in (a, b):
        offer = client.get(url, headers=who).json()["board"]["me"]["offer"]
        assert move(who, type="keep_tickets", tickets=[offer[0]["id"]]).status_code == 409
        assert move(who, type="keep_tickets", tickets=[t["id"] for t in offer]).status_code == 200
    assert move(b, type="draw_deck").status_code == 409  # not b's turn
    version = client.get(url, headers=a).json()["version"]
    body = {"version": version, "type": "draw_deck"}
    assert client.post(f"{url}/moves", json=body, headers=a).status_code == 200
    assert client.post(f"{url}/moves", json=body, headers=a).status_code == 409  # resent

    seen = client.get(url, headers=b).json()
    assert "deck" not in seen["board"] and seen["board"]["revealed"] is None
    assert len(seen["board"]["me"]["hand"]) == 4
    a_id, b_id = (p["player_id"] for p in state["players"])
    assert seen["board"]["stats"][str(a_id)]["cards"] == 5
    assert seen["board"]["stats"][str(a_id)]["score"] is None  # only a sees a's points
    assert seen["board"]["stats"][str(b_id)]["score"] == 0
    assert client.get(url, headers=outsider).status_code == 403
    assert client.get(url).status_code == 401
    assert client.get("/me/games", headers=a).json()[0]["planes"] == maps.planes("world", "normal")
    assert len(client.get(f"{url}/moves", headers=a).json()) == 3
    for m in client.get(f"{url}/moves", headers=b).json():
        assert (m["score_after"] is None) == (m["player_id"] == a_id)


def test_points_are_shown_to_everyone_at_the_end():
    state = game.new_game([1, 2], "world")
    for pid in (1, 2):
        game.apply(state, pid, bot_move(state, pid))
    state["players"]["1"]["score"] = 9
    assert game.view(state, 2)["stats"]["1"]["score"] is None
    assert game.view(state, 1)["stats"]["1"]["score"] == 9
    game._finish(state)
    assert game.view(state, 2)["stats"]["1"]["score"] == state["players"]["1"]["score"]
    with_old_news = "claimed Rome - Paris and completed a ticket (+12)"
    assert server.told(with_old_news) == "claimed Rome - Paris"


def test_my_games_is_capped_but_keeps_unfinished_games(monkeypatch):
    import db
    a = player("many")
    ids = [new_game(a) for _ in range(4)]  # oldest first
    with db.transaction(write=True) as con:
        con.execute("UPDATE games SET status = 'finished' WHERE id IN (?, ?)", (ids[2], ids[3]))
    monkeypatch.setattr(server, "MY_GAMES_LIMIT", 3)
    listed = [g["id"] for g in client.get("/me/games", headers=a).json()]
    assert listed == [ids[1], ids[0], ids[3]]  # both waiting games, then the newest finished one


def test_leaderboard_shows_each_players_best_finished_game(monkeypatch):
    import db
    a, b, newcomer = player("lead_a"), player("lead_b"), player("lead_c")
    ids = [client.get("/me", headers=h).json()["id"] for h in (a, b)]
    games = [new_game(a) for _ in range(3)]
    for gid in games:
        client.post(f"/games/{gid}/join", headers=b)
    with db.transaction(write=True) as con:
        for gid, scores in zip(games, [(40, 55), (90, 20), (500, 500)]):
            for pid, score in zip(ids, scores):
                con.execute("UPDATE participants SET score = ? WHERE game_id = ? AND player_id = ?", (score, gid, pid))
        con.execute("UPDATE games SET status = 'finished', winner_id = ? WHERE id = ?", (ids[1], games[0]))
        con.execute("UPDATE games SET status = 'finished', winner_id = ? WHERE id = ?", (ids[0], games[1]))
        con.execute("UPDATE games SET status = 'active' WHERE id = ?", (games[2],))  # still secret: does not count
    monkeypatch.setattr(server, "LEADERBOARD_SIZE", 100000)
    board = client.get("/leaderboard", headers=a).json()
    rows = {r["username"]: r for r in board["top"]}
    first, second = rows[f"lead_a_{RUN}"], rows[f"lead_b_{RUN}"]
    assert (first["score"], first["games"], first["wins"], first["map"]) == (90, 2, 1, "world")
    assert (second["score"], second["games"], second["wins"]) == (55, 2, 1)
    assert [r["rank"] for r in board["top"]] == list(range(1, len(board["top"]) + 1))
    assert [r["score"] for r in board["top"]] == sorted((r["score"] for r in board["top"]), reverse=True)
    assert first["rank"] < second["rank"] and board["me"]["rank"] == first["rank"]
    assert f"lead_c_{RUN}" not in rows
    monkeypatch.setattr(server, "LEADERBOARD_SIZE", 1)
    board = client.get("/leaderboard", headers=b).json()
    assert len(board["top"]) == 1 and board["me"]["rank"] == second["rank"]
    assert client.get("/leaderboard", headers=newcomer).json()["me"] is None
    visitor = client.get("/leaderboard")  # no account needed to look
    assert visitor.status_code == 200 and visitor.json()["me"] is None and len(visitor.json()["top"]) == 1


def test_opening_tickets_can_be_chosen_at_the_same_time():
    a, b = player("same_a"), player("same_b")
    gid = new_game(a)
    client.post(f"/games/{gid}/join", headers=b)
    client.post(f"/games/{gid}/start", headers=a)
    screens = [(h, client.get(f"/games/{gid}", headers=h).json()) for h in (a, b)]
    for headers, screen in screens:  # the second one is working from an older version
        body = {"version": screen["version"], "type": "keep_tickets",
                "tickets": [t["id"] for t in screen["board"]["me"]["offer"]]}
        assert client.post(f"/games/{gid}/moves", json=body, headers=headers).status_code == 200


def test_host_chooses_the_map():
    a, b = player("map_a"), player("map_b")
    assert client.post("/games", json={"name": "g", "map": "mars"}, headers=a).status_code == 422
    gid = new_game(a, map="asia")
    client.post(f"/games/{gid}/join", headers=b)
    choice = {"map": "europe", "length": "quick"}
    assert client.post(f"/games/{gid}/settings", json=choice, headers=b).status_code == 403
    assert client.post(f"/games/{gid}/settings", json=choice, headers=a).json()["map"] == "europe"
    board = client.post(f"/games/{gid}/start", headers=a).json()["board"]
    assert all(s["planes"] == maps.planes("europe", "quick") for s in board["stats"].values())
    assert all(t["a"] in maps.MAPS["europe"]["cities"] for t in board["me"]["offer"])
    assert client.post(f"/games/{gid}/settings", json=choice, headers=a).status_code == 409


def test_health_stamp_and_rate_limits(monkeypatch):
    assert client.get("/healthz").status_code == 200 and client.get("/readyz").status_code == 200
    a, b = player("stamp_a"), player("stamp_b")
    gid = new_game(a)
    first = client.get(f"/games/{gid}/stamp", headers=a).json()
    client.post(f"/games/{gid}/join", headers=b)
    assert client.get(f"/games/{gid}/stamp", headers=a).json() != first
    assert client.post("/players", json={"username": f"STAMP_A_{RUN}"}).status_code == 409
    assert client.get("/games/99999999999", headers=a).status_code == 404
    monkeypatch.setattr(limits, "requests", limits.Bucket(0.001, 2))
    assert [client.get("/maps").status_code for _ in range(3)] == [200, 200, 429]
    assert client.get("/healthz").status_code == 200
    monkeypatch.setattr(limits, "requests", limits.Bucket(1000, 1000))
    monkeypatch.setattr(limits, "signups", limits.Bucket(0.001, 1))
    codes = [client.post("/players", json={"username": f"s{i}_{RUN}"}).status_code for i in range(2)]
    assert codes == [201, 429]


def test_a_made_up_x_forwarded_for_does_not_change_the_address_the_limits_count(monkeypatch):
    """Anyone can send X-Forwarded-For. Every proxy adds the address it got the request from at the end, so only the
    proxies' entries are believed: FORWARDED_ALLOW_IPS, applied by uvicorn as in the server. On Render the header
    arrives as "what the player wrote, player, Cloudflare, Render" (seen in December 2026)."""
    import ipaddress
    import re
    from pathlib import Path
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
    here = Path(__file__).parent

    def behind(setting, proxy):
        trusted = [v.strip() for v in setting.split(",") if v]  # as gunicorn hands it to uvicorn,
        for v in trusted:
            if v != "*":
                ipaddress.ip_network(v)  # after checking it: a wrong entry would stop the server on start
        return TestClient(ProxyHeadersMiddleware(server.app, trusted), client=(proxy, 50000))

    dockerfile = (here / "Dockerfile").read_text().replace("\\\n", "")
    image = re.search(r'^ENV FORWARDED_ALLOW_IPS="([^"]*)"', dockerfile, re.M)[1]
    kubernetes = re.search(r'FORWARDED_ALLOW_IPS, value: "([^"]*)"', (here / "k8s" / "app.yaml").read_text())[1]
    render, caddy, k8s = behind(image, "10.214.0.9"), behind(image, "172.19.0.3"), behind(kubernetes, "10.244.0.1")

    def via_render(player, wrote=None):
        return {"X-Forwarded-For": ", ".join(([wrote] if wrote else []) + [player, "172.71.124.44", "10.26.252.59"])}

    counted = []

    class Counting(limits.Bucket):
        def allow(self, key):
            counted.append(key)
            return super().allow(key)

    monkeypatch.setattr(limits, "requests", Counting(0.001, 2))
    codes = [render.get("/maps", headers=via_render("203.0.113.7", f"198.51.100.{i}")).status_code for i in range(3)]
    assert codes == [200, 200, 429] and counted == ["203.0.113.7"] * 3
    # Other players still get in, even one who writes the first player's address, and each counts as themself.
    assert render.get("/maps", headers=via_render("203.0.113.8", "203.0.113.7")).status_code == 200
    assert render.get("/maps", headers=via_render("2001:db8::5", "198.51.100.1")).status_code == 200
    assert caddy.get("/maps", headers={"X-Forwarded-For": "203.0.113.9"}).status_code == 200  # Caddy writes only the player
    assert k8s.get("/maps", headers={"X-Forwarded-For": "198.51.100.1"}).status_code == 200  # adds none: believe none
    assert counted[3:] == ["203.0.113.8", "2001:db8::/64", "203.0.113.9", "10.244.0.1"]

    monkeypatch.setattr(limits, "requests", limits.Bucket(1000, 1000))
    monkeypatch.setattr(limits, "signups", limits.Bucket(0.001, 1))
    codes = [render.post("/players", json={"username": f"xff{i}_{RUN}"},
                         headers=via_render("203.0.113.10", f"198.51.100.{i}")).status_code for i in range(2)]
    assert codes == [201, 429]


def test_an_ipv6_player_counts_as_their_whole_64(monkeypatch):
    """An IPv6 player usually gets a whole /64 and can switch addresses inside it freely, so the limits count the /64.
    IPv4, IPv4 written as IPv6 (::ffff:1.2.3.4) and things that aren't addresses count as they are."""
    counted = []

    class Counting(limits.Bucket):
        def allow(self, key):
            counted.append(key)
            return super().allow(key)

    def get(addr):
        return TestClient(server.app, client=(addr, 50000)).get("/maps").status_code

    monkeypatch.setattr(limits, "requests", Counting(0.001, 2))
    assert [get("2001:db8:1:2::5"), get("2001:db8:1:2:a:b:c:d"), get("2001:db8:1:2::5")] == [200, 200, 429]
    assert get("2001:db8:1:3::5") == 200  # the next /64 over is someone else
    assert [get("203.0.113.20"), get("::ffff:203.0.113.20"), get("203.0.113.20")] == [200, 200, 429]
    assert get("203.0.113.21") == 200
    assert TestClient(server.app).get("/maps").status_code == 200
    assert counted == (["2001:db8:1:2::/64"] * 3 + ["2001:db8:1:3::/64"] + ["203.0.113.20"] * 3
                       + ["203.0.113.21", "testclient"])

    def sign_up(addr, i):
        return TestClient(server.app, client=(addr, 50000)).post("/players", json={"username": f"v6{i}_{RUN}"})

    monkeypatch.setattr(limits, "requests", limits.Bucket(1000, 1000))
    monkeypatch.setattr(limits, "signups", limits.Bucket(0.001, 1))
    codes = [sign_up(addr, i).status_code for i, addr in enumerate(["2001:db8:5:6::1", "2001:db8:5:6::2",
                                                                     "2001:db8:5:7::1"])]
    assert codes == [201, 429, 201]


@pytest.mark.parametrize("map_id", list(maps.MAPS))
def test_double_routes_and_plenty_of_ways_between_cities(map_id):
    m = maps.MAPS[map_id]
    routes = m["routes"]
    assert [r["id"] for r in routes] == list(range(len(routes)))
    twins = [r for r in routes if "twin" in r]
    assert len(twins) >= 4
    for r in twins:
        other = routes[r["twin"]]
        assert other["twin"] == r["id"] and {other["a"], other["b"]} == {r["a"], r["b"]}
        assert other["color"] != r["color"] and other["length"] == r["length"]
    pairs = {frozenset((r["a"], r["b"])) for r in routes}
    assert len(pairs) >= 1.4 * len(m["cities"])
    links = {c: {o for p in pairs if c in p for o in p if o != c} for c in m["cities"]}
    assert all(len(v) >= 1 for v in links.values()) and sum(len(v) < 2 for v in links.values()) <= 2   # at most two far-away end cities

    def reach(cut):   # cities still joined to the main network when this one link is removed
        seen, todo = set(), [max(links, key=lambda c: len(links[c]))]
        while todo:
            c = todo.pop()
            if c in seen:
                continue
            seen.add(c)
            todo += [o for o in links[c] if frozenset((c, o)) != cut]
        return len(seen)
    assert all(reach(p) >= len(links) - 2 for p in pairs), "a single link would cut the map in two"


def test_world_has_several_ways_out_of_every_continent():
    m = maps.MAPS["world"]
    continent = {}
    for name, cities in {"EU": "Reykjavik London Moscow Madrid Istanbul", "NA": "New York,Mexico City,Nuuk,Vancouver,Havana",
                         "AS": "Tel Aviv,Dubai,Delhi,Beijing,Tokyo,Bangkok,Singapore,Tehran,Astana,Ulaanbaatar,Yakutsk,Jakarta",
                         "OC": "Perth,Sydney,Auckland", "AF": "Cairo,Dakar,Lagos,Nairobi,Cape Town,Algiers,Kinshasa",
                         "SA": "Lima,Rio,Buenos Aires,Bogota,Santiago"}.items():
        for c in cities.replace(" ", ",").replace("New,York", "New York").replace("Mexico,City", "Mexico City").replace("Cape,Town", "Cape Town").replace("Buenos,Aires", "Buenos Aires").replace("Tel,Aviv", "Tel Aviv").split(","):
            continent[c] = name
    assert set(continent) == set(m["cities"])
    out = {n: set() for n in set(continent.values())}
    for r in m["routes"]:
        if continent[r["a"]] != continent[r["b"]]:
            out[continent[r["a"]]].add(frozenset((r["a"], r["b"])))
            out[continent[r["b"]]].add(frozenset((r["a"], r["b"])))
    assert all(len(v) >= 3 for v in out.values()), {k: len(v) for k, v in out.items()}


def test_double_route_lanes_depend_on_the_number_of_players():
    routes = maps.MAPS["world"]["routes"]
    lane = next(r for r in routes if "twin" in r)
    other = routes[lane["twin"]]
    for players, both_open in ((2, False), (3, False), (4, True), (5, True)):
        state = game.new_game(list(range(1, players + 1)), "world")
        state["phase"] = "play"
        for p in state["players"].values():
            p["hand"] = ["wild"] * 8
        state["owners"][str(lane["id"])] = 1
        with pytest.raises(game.RuleError):   # the same player never takes both lanes
            game.route_cost(state, 1, other["id"], "wild")
        if both_open:
            assert game.route_cost(state, 2, other["id"], "wild")
        else:
            with pytest.raises(game.RuleError, match="Double route"):
                game.route_cost(state, 2, other["id"], "wild")


def test_the_page_knows_from_how_many_players_both_lanes_are_open_and_is_never_an_old_copy():
    r = client.get("/")
    assert f"const DOUBLE_FROM = {game.DOUBLE_FROM};" in r.text
    assert r.headers["cache-control"] == "no-cache"


# ---------------- bots, leaving, rematch
import base64
import json
from datetime import datetime, timedelta, timezone

import bots
import db


def me_id(headers):
    return client.get("/me", headers=headers).json()["id"]


def stored_state(gid):
    with db.transaction() as con:
        return json.loads(con.one("SELECT state FROM games WHERE id = ?", (gid,))["state"])


def set_seen(gid, pid, seconds_ago):
    at = (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()
    with db.transaction(write=True) as con:
        con.execute("UPDATE participants SET seen = ? WHERE game_id = ? AND player_id = ?", (at, gid, pid))


def human_turn(gid, headers, pid):
    """Make one move for a person if they have something to do; True if they moved."""
    state = stored_state(gid)
    mine = state["players"][str(pid)]
    if state["phase"] == "finished" or not (mine["offer"] or (state["phase"] == "play" and game.current(state) == pid)):
        return False
    version = client.get(f"/games/{gid}", headers=headers).json()["version"]
    r = client.post(f"/games/{gid}/moves", json={"version": version, **bots.choose(state, pid, "medium")}, headers=headers)
    assert r.status_code == 200, r.text
    return True


@pytest.mark.parametrize("level", bots.LEVELS)
def test_bots_always_find_a_legal_move_and_finish_the_game(level):
    for map_id in ("world", "europe"):
        state = game.new_game([1, 2, 3], map_id, "quick")
        for _ in range(3000):
            if state["phase"] == "finished":
                break
            pid = next(p for p in (1, 2, 3) if state["players"][str(p)]["offer"]) if state["phase"] == "setup" else game.current(state)
            game.apply(state, pid, bots.choose(state, pid, level))   # raises if a bot ever picks an illegal move
        assert state["phase"] == "finished"


def test_the_host_adds_bots_and_they_play_a_whole_game(monkeypatch):
    monkeypatch.setattr(server, "BOT_DELAY", 0)
    a = player("botgame")
    gid = new_game(a, map="europe", length="quick")
    for level in ("easy", "hard"):
        r = client.post(f"/games/{gid}/bots", json={"level": level}, headers=a)
        assert r.status_code == 200, r.text
    assert client.post(f"/games/{gid}/bots", json={"level": "genius"}, headers=a).status_code == 422
    players = client.get(f"/games/{gid}", headers=a).json()["players"]
    assert [p["bot"] for p in players] == [None, "easy", "hard"]
    client.post(f"/games/{gid}/start", headers=a)
    pid = me_id(a)
    for _ in range(2000):
        if not human_turn(gid, a, pid):
            client.get(f"/games/{gid}/stamp", headers=a)   # polling lets the bots move
        if client.get(f"/games/{gid}", headers=a).json()["status"] == "finished":
            break
    seen = client.get(f"/games/{gid}", headers=a).json()
    assert seen["status"] == "finished" and len(seen["board"]["results"]) == 3
    moves = client.get(f"/games/{gid}/moves", headers=a).json()
    assert {m["player_id"] for m in moves} == {p["player_id"] for p in players}


def test_a_player_who_leaves_is_waited_for_then_a_bot_plays_until_they_return(monkeypatch):
    monkeypatch.setattr(server, "BOT_DELAY", 0)
    a, b = player("stay"), player("goes")
    ids = me_id(a), me_id(b)
    gid = new_game(a)
    client.post(f"/games/{gid}/join", headers=b)
    client.post(f"/games/{gid}/start", headers=a)
    status = lambda: {p["player_id"]: (p["status"], p["back_in"]) for p in client.get(f"/games/{gid}", headers=a).json()["players"]}
    assert status()[ids[1]] == ("here", None)
    set_seen(gid, ids[1], 9)   # b has been quiet for 9 seconds: the others are told and wait
    state, back_in = status()[ids[1]]
    assert state == "left" and 1 <= back_in <= 10
    client.get(f"/games/{gid}/stamp", headers=a)
    assert stored_state(gid)["players"][str(ids[1])]["offer"]   # nobody chose b's tickets while waiting
    set_seen(gid, ids[1], 20)   # still not back: a bot takes over
    assert status()[ids[1]] == ("away", None)
    client.get(f"/games/{gid}/stamp", headers=a)
    assert not stored_state(gid)["players"][str(ids[1])]["offer"]   # the bot kept b's opening tickets
    for _ in range(8):   # whenever it's b's turn, the bot moves for them
        if stored_state(gid)["phase"] == "play" and game.current(stored_state(gid)) == ids[1]:
            client.get(f"/games/{gid}/stamp", headers=a)
        else:
            human_turn(gid, a, ids[0])
    assert any(m["player_id"] == ids[1] and m["description"] != "kept 2 tickets"
               for m in client.get(f"/games/{gid}/moves", headers=a).json())
    client.get(f"/games/{gid}/stamp", headers=b)   # b is back
    assert status()[ids[1]] == ("here", None)


def test_closing_the_game_screen_counts_as_leaving_right_away():
    a, b = player("close_a"), player("close_b")
    gid = new_game(a)
    client.post(f"/games/{gid}/join", headers=b)
    client.post(f"/games/{gid}/start", headers=a)
    token = b["Authorization"].removeprefix("Bearer ")
    assert client.post(f"/games/{gid}/leave", json={"token": token}).status_code == 200   # as sent by a closing page
    gone = next(p for p in client.get(f"/games/{gid}", headers=a).json()["players"] if p["player_id"] == me_id(b))
    assert gone["status"] == "left" and gone["back_in"] >= 8
    assert client.post(f"/games/{gid}/leave", json={"token": "nope"}).status_code == 401


def test_rematch_brings_the_same_players_and_bots_back():
    a, b = player("again_a"), player("again_b")
    gid = new_game(a, map="asia")
    client.post(f"/games/{gid}/join", headers=b)
    client.post(f"/games/{gid}/bots", json={"level": "medium"}, headers=a)
    client.post(f"/games/{gid}/start", headers=a)
    assert client.post(f"/games/{gid}/rematch", headers=b).status_code == 409   # not over yet
    with db.transaction(write=True) as con:
        con.execute("UPDATE games SET status = 'finished' WHERE id = ?", (gid,))
    first = client.post(f"/games/{gid}/rematch", headers=b).json()   # b asks first and hosts the new game
    assert first["status"] == "waiting" and first["map"] == "asia" and first["host_id"] == me_id(b)
    assert [p["bot"] for p in first["players"]] == [None, "medium"]
    assert client.get(f"/games/{gid}", headers=a).json()["rematch_id"] == first["id"]
    second = client.post(f"/games/{gid}/rematch", headers=a).json()   # a joins the same new game
    assert second["id"] == first["id"] and len(second["players"]) == 3
    assert client.post(f"/games/{gid}/rematch", headers=a).json()["id"] == first["id"]   # asking twice is fine


# ---------------- Premium
PNG = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\0" * 40).decode()


def test_premium_features_are_locked_until_premium_is_switched_on():
    a, b = player("free_a"), player("free_b")
    gid = new_game(a)
    client.post(f"/games/{gid}/join", headers=b)
    locked = [(f"/games/{gid}/chat", {"text": "hi"}), (f"/games/{gid}/emote", {"emote": "gg"}),
              ("/me/name", {"username": f"new_{RUN}"}), ("/me/color", {"color": "#e040fb"}),
              ("/me/avatar", {"image": PNG}), ("/me/messages", {"to": f"free_b_{RUN}", "text": "hi"}),
              ("/games", {"name": "secret", "private": True}), (f"/games/{gid}/kick", {"player_id": me_id(b)})]
    for path, body in locked:
        assert client.post(path, json=body, headers=a).status_code == 403, path
    assert client.get("/me", headers=a).json()["premium"] is False
    assert client.post("/me/premium", json={"on": True}, headers=a).json()["premium"] is True
    for path, body in locked:
        assert client.post(path, json=body, headers=a).status_code in (200, 201), path
    assert client.post("/me/premium", json={"on": False}, headers=a).json()["premium"] is False   # the test switch goes both ways


def test_chat_emotes_and_direct_messages():
    a, b = player("talk_a"), player("talk_b")
    client.post("/me/premium", json={"on": True}, headers=a)
    gid = new_game(a)
    client.post(f"/games/{gid}/join", headers=b)
    before = client.get(f"/games/{gid}/stamp", headers=b).json()
    client.post(f"/games/{gid}/chat", json={"text": "  good luck!  "}, headers=a)
    client.post(f"/games/{gid}/emote", json={"emote": "clap"}, headers=a)
    assert client.post(f"/games/{gid}/emote", json={"emote": "rude"}, headers=a).status_code == 422
    assert client.get(f"/games/{gid}/stamp", headers=b).json() != before   # others fetch the game again
    seen = client.get(f"/games/{gid}", headers=b).json()   # everyone in the game reads the chat
    assert [(m["player_id"], m["text"]) for m in seen["chat"]] == [(me_id(a), "good luck!")]
    assert [e["emote"] for e in seen["emotes"]] == ["clap"]
    outsider = player("talk_c")
    assert client.get(f"/games/{gid}", headers=outsider).status_code == 403
    sent = client.post("/me/messages", json={"to": f"TALK_B_{RUN}", "text": "rematch later?"}, headers=a)
    assert sent.status_code == 201
    assert client.post("/me/messages", json={"to": "Bot Easy 1", "text": "hi"}, headers=a).status_code == 404
    assert client.get("/me/unread", headers=b).json() == {"messages": 1}
    talks = client.get("/me/messages", headers=b).json()
    assert talks[0]["username"] == f"talk_a_{RUN}" and talks[0]["unread"] == 1
    talk = client.get(f"/me/messages/{me_id(a)}", headers=b).json()
    assert [m["text"] for m in talk["messages"]] == ["rematch later?"]
    assert client.get("/me/unread", headers=b).json() == {"messages": 0}   # opening the conversation reads it
    assert client.post("/me/messages", json={"to": f"talk_a_{RUN}", "text": "yes"}, headers=b).status_code == 403   # b is not Premium


def test_premium_profile_name_colour_and_picture():
    a, b = player("look_a"), player("look_b")
    for h in (a, b):
        client.post("/me/premium", json={"on": True}, headers=h)
    assert client.post("/me/name", json={"username": f"look_b_{RUN}"}, headers=a).status_code == 409
    assert client.post("/me/name", json={"username": "no spaces"}, headers=a).status_code == 422
    assert client.post("/me/name", json={"username": f"pilot_{RUN}"}, headers=a).json()["username"] == f"pilot_{RUN}"
    for bad in ("red", "#12345", "#1234567", "#12345g", "123456", "", "#" + "1" * 20):
        assert client.post("/me/color", json={"color": bad}, headers=a).status_code == 422
    assert client.post("/me/color", json={"color": "#3FA7D6"}, headers=a).json()["color"] == "#3fa7d6"   # any colour
    for h in (a, b):   # both want the same colour: the first seat gets it
        client.post("/me/color", json={"color": "#e040fb"}, headers=h)
    gid = new_game(a)
    client.post(f"/games/{gid}/join", headers=b)
    painted = [p["color"] for p in client.get(f"/games/{gid}", headers=a).json()["players"]]
    assert painted[0] == "#e040fb" and painted[1] != "#e040fb"
    assert client.post("/me/avatar", json={"image": "data:image/png;base64,bm90IGFuIGltYWdl"}, headers=a).status_code == 422
    assert client.post("/me/avatar", json={"image": "data:image/svg+xml;base64,PHN2Zz4="}, headers=a).status_code == 422
    assert client.post("/me/avatar", json={"image": PNG}, headers=a).json()["avatar_at"]
    picture = client.get(f"/players/{me_id(a)}/avatar")
    assert picture.status_code == 200 and picture.headers["content-type"] == "image/png" and picture.content.startswith(b"\x89PNG")
    client.post("/me/premium", json={"on": False}, headers=a)   # Premium ends: the picture and colour stop showing
    assert client.get(f"/players/{me_id(a)}/avatar").status_code == 404
    assert client.get(f"/games/{gid}", headers=b).json()["players"][0]["color"] == server.SEAT_COLORS[0]


def test_own_colours_never_look_alike_in_a_game():
    def seats(*own):   # None: not Premium
        return [{"player_id": i, "seat": i, "premium": c is not None, "color": c} for i, c in enumerate(own)]

    assert server.colors(seats("#3fa7d6", None)) == {0: "#3fa7d6", 1: server.SEAT_COLORS[1]}
    painted = server.colors(seats("#3fa7d6", "#40a8d8"))   # nearly the same: the later seat gets another colour
    assert painted[0] == "#3fa7d6" and not server.alike(painted[1], ["#3fa7d6"])
    assert server.colors(seats("#00d0c0", None))[1] != server.SEAT_COLORS[1]   # also when it's only a seat's colour
    for own in (["#ff5fa2"] * 5, ["#e02424", "#e52a2a", "#ff0000", "#d91e1e", "#ee2222"], [None] * 5):
        shown = list(server.colors(seats(*own)).values())
        assert not any(server.alike(c, [d]) for c, d in combinations(shown, 2)), own
    assert server.colors(seats("blue", None))[0] == server.SEAT_COLORS[0]   # nothing odd from the database
    # the ready-made colours are far enough apart, so they never push each other aside
    assert not any(server.alike(c, [d]) for c, d in combinations(server.PALETTE, 2))


def test_private_games_and_removing_players():
    host, guest, other = player("priv_h"), player("priv_g"), player("priv_o")
    client.post("/me/premium", json={"on": True}, headers=host)
    made = client.post("/games", json={"name": "friends only", "private": True}, headers=host).json()
    gid, code = made["id"], made["code"]
    assert made["private"] and len(code) == 6
    assert gid not in [g["id"] for g in client.get("/games", headers=guest).json()]
    assert client.post(f"/games/{gid}/join", headers=guest).status_code == 403
    assert client.post("/games/join-code", json={"code": "ZZZZZZ"}, headers=guest).status_code == 404
    assert client.post("/games/join-code", json={"code": code.lower()}, headers=guest).json()["id"] == gid
    client.post("/games/join-code", json={"code": code}, headers=other)
    client.post(f"/games/{gid}/bots", json={"level": "easy"}, headers=host)
    assert client.post(f"/games/{gid}/kick", json={"player_id": me_id(host)}, headers=guest).status_code == 403   # only the host
    seats_after = client.post(f"/games/{gid}/kick", json={"player_id": me_id(guest)}, headers=host).json()["players"]
    assert [p["seat"] for p in seats_after] == [0, 1, 2] and me_id(guest) not in [p["player_id"] for p in seats_after]
    client.post(f"/games/{gid}/start", headers=host)
    client.post(f"/games/{gid}/kick", json={"player_id": me_id(other)}, headers=host)   # during the game a bot takes the seat
    assert client.get(f"/games/{gid}", headers=other).status_code == 403
    assert gid not in [g["id"] for g in client.get("/me/games", headers=other).json()]
    kicked = next(p for p in client.get(f"/games/{gid}", headers=host).json()["players"] if p["player_id"] == me_id(other))
    assert kicked["status"] == "kicked"


def test_the_docker_image_gets_every_module_the_server_imports():
    """The online server crashed once because a new module was missing from the image."""
    import ast
    import fnmatch
    from pathlib import Path
    here = Path(__file__).parent
    copied = [p for line in (here / "Dockerfile").read_text().splitlines() if line.startswith("COPY ")
              for p in line.split()[1:-1]]
    ignored = [p.strip() for p in (here / ".dockerignore").read_text().splitlines() if p.strip()]
    in_image = {f.name for f in here.glob("*.py")
                if any(fnmatch.fnmatch(f.name, p) for p in copied) and not any(fnmatch.fnmatch(f.name, p) for p in ignored)}
    needed, todo = set(), ["server.py"]
    while todo:
        name = todo.pop()
        if name in needed:
            continue
        needed.add(name)
        for node in ast.walk(ast.parse((here / name).read_text(encoding="utf-8"))):
            modules = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module] if isinstance(node, ast.ImportFrom) and node.module else []
            todo += [m.split(".")[0] + ".py" for m in modules if (here / (m.split(".")[0] + ".py")).exists()]
    assert needed <= in_image, f"missing from the Docker image: {sorted(needed - in_image)}"
    assert "maps.json" in copied


def test_starting_adds_only_what_the_database_is_missing(monkeypatch, tmp_path):
    """On PostgreSQL, ADD COLUMN and CREATE INDEX lock the table even when there is nothing to add. A copy starting
    during a rolling update once made a player's request fail that way, so they are only sent when needed."""
    monkeypatch.setattr(db, "SQLITE_PATH", str(tmp_path / "new.db"))
    db.init()
    with db.transaction() as con:
        for table, column, _ in db.COLUMNS:
            assert column in {row["name"] for row in con.all(f"PRAGMA table_info({table})")}
        indexes = {row["name"] for row in con.all("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert {"players_name", "games_code", "messages_to"} <= indexes
    assert len(db.INDEXES) == len({s.split(" ON ")[0].split()[-1] for s in db.INDEXES} & indexes)

    sent, execute = [], db.Connection.execute
    monkeypatch.setattr(db.Connection, "execute", lambda self, sql, params=(): sent.append(sql) or execute(self, sql, params))
    db.init()
    assert sent and not [sql for sql in sent if sql.startswith(("ALTER", "CREATE INDEX", "CREATE UNIQUE INDEX"))]


def test_replies_close_the_connection_once_the_pod_is_stopping(monkeypatch, tmp_path):
    """k8s/app.yaml's preStop hook makes DRAIN_FILE a few seconds before the pod stops; from then on each player's
    next request should go to another pod instead of failing when this one closes its connections."""
    from fastapi import FastAPI
    assert server.CloseWhenStopping in [m.cls for m in server.app.user_middleware]
    flag = tmp_path / "draining"
    monkeypatch.setattr(server, "DRAIN_FILE", str(flag))
    inner = FastAPI()
    inner.get("/ping")(lambda: {"ok": True})
    stopping = server.CloseWhenStopping(inner)
    web = TestClient(stopping)
    assert web.get("/ping").headers.get("connection") != "close"
    flag.touch()
    stopping.checked = 0  # skip the once-a-second wait
    reply = web.get("/ping")
    assert reply.json() == {"ok": True} and reply.headers["connection"] == "close"


OWNER = {"Authorization": "Bearer test-owner-key"}


def test_stats_are_for_the_owner_only(monkeypatch):
    monkeypatch.delenv("STATS_KEY", raising=False)
    assert client.get("/stats", headers=OWNER).status_code == 404   # no key set on the server: the numbers are off
    monkeypatch.setenv("STATS_KEY", "test-owner-key")
    for asked in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "test-owner-key"}, player("live_x")):
        r = client.get("/stats", headers=asked)
        assert r.status_code == 401 and "players" not in r.text, asked
        assert r.headers["www-authenticate"] == "Bearer"
    r = client.get("/stats", headers=OWNER)
    assert r.status_code == 200 and "access-control-allow-origin" not in r.headers
    assert client.get("/stats", headers={"Authorization": "bearer test-owner-key"}).status_code == 200


def test_stats_count_people_playing_now_and_nothing_private(monkeypatch):
    monkeypatch.setenv("STATS_KEY", "test-owner-key")
    before = client.get("/stats", headers=OWNER).json()
    a, b = player("live_a"), player("live_b")
    gid = new_game(a, name="Secret plan")
    client.post(f"/games/{gid}/join", headers=b)
    client.post(f"/games/{gid}/bots", json={"level": "easy"}, headers=a)   # bots are not players
    waiting = client.get("/stats", headers=OWNER).json()
    assert waiting["waiting"] == before["waiting"] + 1 and waiting["players"] == before["players"]
    client.post(f"/games/{gid}/start", headers=a)
    r = client.get("/stats", headers=OWNER)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    now = r.json()
    assert now["players"] == before["players"] + 2 and now["rooms"] == before["rooms"] + 1
    assert set(now) == {"game", "players", "rooms", "bots", "visitors", "waiting", "games_24h", "last_seen",
                        "memory_mb", "memory_limit_mb", "at"}
    assert now["bots"] == before["bots"] + 1 and now["memory_mb"] > 0
    assert "live_a" not in r.text and "Secret plan" not in r.text
    set_seen(gid, me_id(b), server.PLAYING_WINDOW + 5)   # b's screen stopped asking: b is no longer counted
    later = client.get("/stats", headers=OWNER).json()
    assert later["players"] == before["players"] + 1 and later["rooms"] == before["rooms"] + 1
    assert later["bots"] == before["bots"] + 1
    human_turn(gid, a, me_id(a))
    assert client.get("/stats", headers=OWNER).json()["games_24h"] >= 1


def test_visitors_are_open_tabs_beyond_the_players(monkeypatch):
    monkeypatch.setenv("STATS_KEY", "test-owner-key")
    with db.transaction(write=True) as con:
        con.execute("DELETE FROM visitors")
    assert client.get("/stats", headers=OWNER).json()["visitors"] == 0
    tabs = [f"tab-{RUN}-{i}" for i in range(3)]
    for tab in tabs + tabs[:1]:   # the same tab twice counts once
        assert client.post("/here", json={"id": tab}).status_code == 204
    for bad in ({"id": "short"}, {"id": "no spaces here"}, {"id": "x" * 65}, {}):
        assert client.post("/here", json=bad).status_code in (400, 422), bad
    now = client.get("/stats", headers=OWNER).json()
    assert now["visitors"] == max(0, 3 - now["players"])
    with db.transaction(write=True) as con:   # a tab that stopped saying it's open no longer counts
        con.execute("UPDATE visitors SET seen = ? WHERE id = ?",
                    ((datetime.now(timezone.utc) - timedelta(seconds=server.HERE_WINDOW + 5)).isoformat(), tabs[0]))
    assert client.get("/stats", headers=OWNER).json()["visitors"] == max(0, 2 - now["players"])


def test_only_the_activity_page_may_read_the_numbers_from_another_address(monkeypatch):
    monkeypatch.setenv("STATS_KEY", "test-owner-key")
    page, elsewhere = {"Origin": server.LEADS}, {"Origin": "https://example.com"}
    for path in ("/stats", "/entries"):
        asks = {"Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "authorization"}
        r = client.options(path, headers={**page, **asks})   # browsers ask this before they send the key
        assert r.status_code == 200 and r.headers["access-control-allow-origin"] == server.LEADS, path
        assert "authorization" in r.headers["access-control-allow-headers"].lower()
        assert "access-control-allow-origin" not in client.options(path, headers={**elsewhere, **asks}).headers
        for key, status in ((OWNER, 200), ({"Authorization": "Bearer wrong"}, 401)):
            r = client.get(path, headers={**page, **key})
            assert (r.status_code, r.headers["access-control-allow-origin"]) == (status, server.LEADS), path
            assert "access-control-allow-origin" not in client.get(path, headers={**elsewhere, **key}).headers


def test_the_activity_page_moved_to_its_own_address():
    for old in ("/live", "/live/"):
        r = client.get(old, follow_redirects=False)
        assert r.status_code == 307 and r.headers["location"] == server.LEADS + "/", old
    worker = client.get("/live/sw.js")   # clears the copy that phones kept of the page here
    assert worker.headers["content-type"].startswith("text/javascript") and "unregister" in worker.text
    assert client.get("/live/index.html").status_code == 404
    page = (Path(server.__file__).parent / "leads" / "index.html").read_text(encoding="utf-8")
    assert 'lang="he"' in page and "`${OILTOFLY}/stats`" in page
    assert re.search(r'const OILTOFLY = "https://oiltofly-qgyt\.onrender\.com"', page)
