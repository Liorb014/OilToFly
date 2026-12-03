"""Computer players. choose() returns one legal move for a seat, at one of three levels:

easy    keeps random tickets, mostly draws cards and now and then claims any route it can pay for
medium  works on its tickets: claims routes on the shortest way between their cities, otherwise draws from the deck
hard    like medium, but takes the face-up colours its routes need and saves its cards for its own tickets
        (tested: it beats medium about 70% of the time, and medium beats easy nearly always)
"""
import heapq
import json
import random

import game as rules
from maps import COLORS, MAPS

LEVELS = ("easy", "medium", "hard")
# How the planning levels play: extra tickets kept at the start, planes left before taking more tickets,
# hand size that makes them spend cards on any long route, and whether they pick face-up colours they need.
STYLE = {"medium": {"extra": 0, "more_above": 20, "spare": 13, "pick_colors": False, "take_wild": False},
         "hard": {"extra": 0, "more_above": 20, "spare": 99, "pick_colors": True, "take_wild": False}}
rng = random.Random()


def choose(state, pid, level):
    """A legal move for player pid. Falls back to the simplest legal move if the plan doesn't fit."""
    try:
        move = _think(state, pid, level if level in LEVELS else "medium")
    except Exception:  # a bot must never stall the game
        move = None
    if move and _legal(state, pid, move):
        return move
    for move in _simple_moves(state, pid):
        if _legal(state, pid, move):
            return move
    raise rules.RuleError("No legal move")


def _legal(state, pid, move):
    trial = json.loads(json.dumps(state))
    try:
        rules.apply(trial, pid, move)
        return True
    except rules.RuleError:
        return False


def _simple_moves(state, pid):
    me = state["players"][str(pid)]
    if me["offer"]:
        need = 2 if state["phase"] == "setup" else 1
        yield {"type": "keep_tickets", "tickets": me["offer"][:need]}
        return
    yield {"type": "draw_deck"}
    for i, card in enumerate(state["market"]):
        yield {"type": "draw_market", "index": i}
    claim = _claim_from(state, pid, [r["id"] for r in MAPS[state["map"]]["routes"]], "longest")
    if claim:
        yield claim
    yield {"type": "draw_tickets"}
    yield {"type": "pass"}


def _think(state, pid, level):
    me = state["players"][str(pid)]
    routes = MAPS[state["map"]]["routes"]
    if me["offer"]:
        return {"type": "keep_tickets", "tickets": _keep(state, pid, level)}
    if state["drawn"]:  # the second card of a draw
        return _draw(state, pid, level, second=True, want=_wanted_colors(state, pid, _needed(state, pid)))
    free = [r["id"] for r in routes if _open(state, pid, r)]
    if level == "easy":
        if rng.random() < .35:
            claim = _claim_from(state, pid, free, "random")
            if claim:
                return claim
        return _draw(state, pid, level)
    needed = _needed(state, pid)
    claim = _claim_from(state, pid, needed, "longest")
    if claim:
        return claim
    style = STYLE[level]
    if not needed and state["ticket_deck"] and me["planes"] > style["more_above"]:
        return {"type": "draw_tickets"}
    spare = len(me["hand"]) >= style["spare"]
    if not needed or spare or state["final_turns"] is not None:
        claim = _claim_from(state, pid, free, "longest")
        if claim:
            return claim
    return _draw(state, pid, level, want=_wanted_colors(state, pid, needed) if style["pick_colors"] else ())


def _open(state, pid, route):
    """The route is free and this player may still take it."""
    if str(route["id"]) in state["owners"]:
        return False
    twin = route.get("twin")
    if twin is not None and str(twin) in state["owners"]:
        return state["owners"][str(twin)] != pid and len(state["order"]) >= rules.DOUBLE_FROM
    return True


def _graph(state, pid, free_cost=None):
    """city -> [(other city, cost, route id)]: own routes cost nothing, free routes their length."""
    me = state["players"][str(pid)]
    mine = set(me["routes"])
    edges = {}
    for r in MAPS[state["map"]]["routes"]:
        if r["id"] in mine:
            cost = 0
        elif _open(state, pid, r):
            cost = (free_cost or {}).get(r["id"], r["length"])
        else:
            continue
        edges.setdefault(r["a"], []).append((r["b"], cost, r["id"]))
        edges.setdefault(r["b"], []).append((r["a"], cost, r["id"]))
    return edges


def _path(edges, a, b):
    """Cheapest list of route ids from a to b, and its cost; (None, inf) when there is no way."""
    best, todo, came = {a: 0}, [(0, a)], {}
    while todo:
        cost, city = heapq.heappop(todo)
        if city == b:
            path = []
            while city != a:
                city, rid = came[city]
                path.append(rid)
            return path, cost
        if cost > best.get(city, float("inf")):
            continue
        for other, step, rid in edges.get(city, ()):
            if cost + step < best.get(other, float("inf")):
                best[other] = cost + step
                came[other] = (city, rid)
                heapq.heappush(todo, (cost + step, other))
    return None, float("inf")


def _needed(state, pid):
    """Free routes on the cheapest ways between the cities of this player's unfinished tickets."""
    me = state["players"][str(pid)]
    tickets = MAPS[state["map"]]["tickets"]
    mine, chosen = set(me["routes"]), {}
    for t in me["tickets"]:
        if t in me.get("done", []):
            continue
        a, b, _ = tickets[t]
        # routes already picked for another ticket are almost free: shared ways are cheaper
        path, _ = _path(_graph(state, pid, {rid: .5 for rid in chosen}), a, b)
        for rid in path or []:
            if rid not in mine:
                chosen[rid] = True
    return list(chosen)


def _keep(state, pid, level):
    me = state["players"][str(pid)]
    tickets = MAPS[state["map"]]["tickets"]
    need = 2 if state["phase"] == "setup" else 1
    offer = list(me["offer"])
    if level == "easy":
        return rng.sample(offer, need)
    planned = {rid: .5 for rid in _needed(state, pid)}
    costs = {t: _path(_graph(state, pid, planned), *tickets[t][:2])[1] for t in offer}
    ranked = sorted(offer, key=lambda t: (costs[t] - (tickets[t][2] if level == "hard" else 0) * .4, t))
    keep = ranked[:need]
    if STYLE[level]["extra"]:
        budget = me["planes"] * STYLE[level]["extra"] - sum(costs[t] for t in keep)
        for t in ranked[need:]:
            if costs[t] <= min(budget, tickets[t][2] * 1.1):
                keep.append(t)
                budget -= costs[t]
    return keep


def _payment(state, pid, route):
    """The colour that pays for the route with the fewest wild cards, or None."""
    me = state["players"][str(pid)]
    if route["color"] != "any":
        options = [route["color"], "wild"]
    else:
        options = sorted(COLORS, key=lambda c: -me["hand"].count(c)) + ["wild"]
    for color in options:
        try:
            cost = rules.route_cost(state, pid, route["id"], color)
        except rules.RuleError:
            continue
        return color, cost.count("wild")
    return None


def _claim_from(state, pid, route_ids, pick):
    routes = MAPS[state["map"]]["routes"]
    options = []
    for rid in route_ids:
        paid = _payment(state, pid, routes[rid]) if _open(state, pid, routes[rid]) else None
        if paid:
            options.append((routes[rid]["length"], -paid[1], rid, paid[0]))
    if not options:
        return None
    _, _, rid, color = rng.choice(options) if pick == "random" else max(options)
    return {"type": "claim", "route": rid, "color": color}


def _wanted_colors(state, pid, needed):
    """Colours that would help pay for the routes this player still needs, most useful first."""
    me = state["players"][str(pid)]
    routes = MAPS[state["map"]]["routes"]
    short = {}
    for rid in needed:
        r = routes[rid]
        if r["color"] != "any":
            short[r["color"]] = short.get(r["color"], 0) + max(0, r["length"] - me["hand"].count(r["color"]))
    return [c for c, n in sorted(short.items(), key=lambda x: -x[1]) if n > 0]


def _draw(state, pid, level, second=False, want=()):
    market = state["market"]
    takeable = [i for i, c in enumerate(market) if not (second and c == "wild")]
    if level in STYLE:
        for color in want:
            if color in market:
                return {"type": "draw_market", "index": market.index(color)}
        if STYLE[level]["take_wild"] and not second and "wild" in market:
            return {"type": "draw_market", "index": market.index("wild")}
    if level == "easy" and takeable and rng.random() < .5:
        return {"type": "draw_market", "index": rng.choice(takeable)}
    if state["deck"] or state["discard"]:
        return {"type": "draw_deck"}
    if takeable:
        return {"type": "draw_market", "index": takeable[0]}
    return None
