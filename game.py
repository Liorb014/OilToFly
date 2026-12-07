"""OilToFly rules. Pure functions over a JSON-friendly dict, no web or database code."""
import random

from maps import COLORS, MAPS, planes

POINTS = {1: 1, 2: 2, 3: 4, 4: 7, 5: 10, 6: 15}
LONGEST_BONUS = 10
LAST_ROUND_AT = 2  # planes left that triggers the final round
DOUBLE_FROM = 4  # both lanes of a double route can be used from this many players
rng = random.SystemRandom()


class RuleError(Exception):
    pass


def new_game(player_ids, map_id="world", length="normal"):
    deck = COLORS * 12 + ["wild"] * 14
    rng.shuffle(deck)
    tickets = list(range(len(MAPS[map_id]["tickets"])))
    rng.shuffle(tickets)
    state = {
        "map": map_id, "length": length, "order": list(player_ids), "turn": 0, "phase": "setup", "deck": deck, "discard": [],
        "market": [], "ticket_deck": tickets, "owners": {}, "drawn": 0,
        "final_turns": None, "passes": 0, "results": None, "players": {},
    }
    for pid in player_ids:
        state["players"][str(pid)] = {
            "hand": [deck.pop() for _ in range(4)], "planes": planes(map_id, length), "score": 0, "tickets": [],
            "offer": [tickets.pop() for _ in range(3)], "routes": [], "done": [],
        }
    _refill(state)
    return state


def current(state):
    return state["order"][state["turn"]]


def _take_card(state):
    if not state["deck"]:
        state["deck"], state["discard"] = state["discard"], []
        rng.shuffle(state["deck"])
    return state["deck"].pop() if state["deck"] else None


def _refill(state):
    market = state["market"]
    for attempt in range(4):  # bounded, in case nearly every remaining card is wild
        while len(market) < 5 and (card := _take_card(state)):
            market.append(card)
        if market.count("wild") < 3 or attempt == 3:
            return
        state["discard"] += market
        market.clear()


def route_cost(state, pid, route_id, color):
    """Cards that would be spent, or RuleError if the route can't be claimed."""
    routes = MAPS[state["map"]]["routes"]
    if not 0 <= route_id < len(routes):
        raise RuleError("No such route")
    route, me = routes[route_id], state["players"][str(pid)]
    if str(route_id) in state["owners"]:
        raise RuleError("Route already taken")
    twin = route.get("twin")
    if twin is not None and str(twin) in state["owners"]:
        if state["owners"][str(twin)] == pid:
            raise RuleError("You cannot take both lanes of a double route")
        if len(state["order"]) < DOUBLE_FROM:
            raise RuleError("Double route: with fewer than 4 players only one lane can be used")
    if me["planes"] < route["length"]:
        raise RuleError("Not enough planes")
    if route["color"] != "any":
        color = route["color"]
    if color not in COLORS and color != "wild":
        raise RuleError("Choose a fuel color")
    plain = 0 if color == "wild" else min(me["hand"].count(color), route["length"])
    wild = route["length"] - plain
    if me["hand"].count("wild") < wild:
        raise RuleError("Not enough fuel cards")
    return [color] * plain + ["wild"] * wild


def _can_claim_any(state, pid):
    for route in MAPS[state["map"]]["routes"]:
        for color in COLORS + ["wild"]:
            try:
                route_cost(state, pid, route["id"], color)
                return True
            except RuleError:
                pass
    return False


def _can_pass(state, pid):
    return not (state["deck"] or state["discard"] or state["market"]
                or state["ticket_deck"] or _can_claim_any(state, pid))


def _map_is_full(state):
    """No unclaimed route is short enough for anybody's remaining planes."""
    most = max(p["planes"] for p in state["players"].values())
    shut = len(state["order"]) < DOUBLE_FROM
    routes = MAPS[state["map"]]["routes"]
    return not any(str(r["id"]) not in state["owners"] and r["length"] <= most
                   and not (shut and r.get("twin") is not None and str(r["twin"]) in state["owners"]) for r in routes)


def _end_turn(state):
    state["drawn"] = 0
    pid = current(state)
    if state["final_turns"] is not None:
        state["final_turns"] -= 1
        if state["final_turns"] == 0:
            return _finish(state)
    elif state["players"][str(pid)]["planes"] <= LAST_ROUND_AT or _map_is_full(state):
        # everyone else plays once more; the player who brought the end doesn't play again
        state["final_turns"] = len(state["order"]) - 1
        if not state["final_turns"]:
            return _finish(state)
    state["turn"] = (state["turn"] + 1) % len(state["order"])


def connected(routes, route_ids, a, b):
    seen, todo = {a}, [a]
    while todo:
        city = todo.pop()
        for rid in route_ids:
            ends = (routes[rid]["a"], routes[rid]["b"])
            if city in ends:
                other = ends[1] if city == ends[0] else ends[0]
                if other not in seen:
                    seen.add(other)
                    todo.append(other)
    return b in seen


def longest_path(routes, route_ids):
    """Longest chain of planes that never reuses a route."""
    links = {}
    for rid in route_ids:
        r = routes[rid]
        links.setdefault(r["a"], []).append((rid, r["b"]))
        links.setdefault(r["b"], []).append((rid, r["a"]))

    def walk(city, used):
        return max((routes[rid]["length"] + walk(other, used | {rid})
                    for rid, other in links[city] if rid not in used), default=0)

    return max((walk(city, frozenset()) for city in links), default=0)


def _score_tickets(state, pid):
    """Pay for tickets the moment their two cities are linked, in either direction. Returns the points."""
    board, me = MAPS[state["map"]], state["players"][str(pid)]
    done, gained = me.setdefault("done", []), 0
    for t in me["tickets"]:
        a, b, points = board["tickets"][t]
        if t not in done and connected(board["routes"], me["routes"], a, b):
            done.append(t)
            gained += points
    me["score"] += gained
    return gained


def _finish(state):
    state["phase"] = "finished"
    routes, tickets = MAPS[state["map"]]["routes"], MAPS[state["map"]]["tickets"]
    lengths = {pid: longest_path(routes, p["routes"]) for pid, p in state["players"].items()}
    best_length = max(lengths.values())
    results = []
    for pid, p in state["players"].items():
        _score_tickets(state, int(pid))  # anything not paid yet
        done = p["done"]
        gained = sum(tickets[t][2] for t in done)
        lost = sum(tickets[t][2] for t in p["tickets"] if t not in done)
        ticket_points = gained - lost
        bonus = LONGEST_BONUS if best_length and lengths[pid] == best_length else 0
        route_points = p["score"] - gained
        p["score"] += bonus - lost
        results.append({"player_id": int(pid), "route_points": route_points, "ticket_points": ticket_points,
                        "longest": lengths[pid], "bonus": bonus, "completed": len(done), "total": p["score"],
                        # every route with its points, so players can check the sum
                        "claimed": [[routes[i]["a"], routes[i]["b"], routes[i]["length"], POINTS[routes[i]["length"]]]
                                    for i in p["routes"]]})
    results.sort(key=_rank, reverse=True)
    state["results"] = results


def _rank(result):
    """Ties: most completed tickets, then longest path."""
    return result["total"], result["completed"], result["longest"]


def winner(state):
    first, *rest = state["results"]
    return None if rest and _rank(rest[0]) == _rank(first) else first["player_id"]


def apply(state, pid, move):
    """Change state according to one move. Returns a description safe to show everyone."""
    kind = move.get("type")
    me = state["players"][str(pid)]
    if state["phase"] == "finished":
        raise RuleError("Game is over")

    if kind == "keep_tickets":
        keep = move.get("tickets") or []
        need = 2 if state["phase"] == "setup" else 1
        if not me["offer"]:
            raise RuleError("You have no tickets to choose")
        if len(set(keep)) != len(keep) or not set(keep) <= set(me["offer"]) or len(keep) < need:
            raise RuleError(f"Keep at least {need} of the offered tickets")
        me["tickets"] += keep
        state["ticket_deck"][:0] = [t for t in me["offer"] if t not in keep]  # to the bottom
        me["offer"] = []
        _score_tickets(state, pid)  # a new ticket may already be linked
        if state["phase"] == "setup":
            if not any(p["offer"] for p in state["players"].values()):
                state["phase"] = "play"
        else:
            _end_turn(state)
        return f"kept {len(keep)} tickets"

    if state["phase"] != "play":
        raise RuleError("Waiting for everyone to choose tickets")
    if current(state) != pid:
        raise RuleError("It is not your turn")
    if me["offer"]:
        raise RuleError("Choose your tickets first")
    if state["drawn"] and kind not in ("draw_deck", "draw_market"):
        raise RuleError("Take your second card")

    if kind in ("draw_deck", "draw_market"):
        if kind == "draw_deck":
            card = _take_card(state)
            if not card:
                raise RuleError("The deck is empty")
            weight, text = 1, "drew from the deck"
        else:
            index = move.get("index")
            if not isinstance(index, int) or not 0 <= index < len(state["market"]):
                raise RuleError("No such face-up card")
            card = state["market"][index]
            if card == "wild" and state["drawn"]:
                raise RuleError("A face-up wild can't be your second card")
            state["market"].pop(index)
            weight, text = (2 if card == "wild" else 1), f"took a {card} card"
            _refill(state)
        me["hand"].append(card)
        state["passes"] = 0
        state["drawn"] += weight
        more = state["deck"] or state["discard"] or any(c != "wild" for c in state["market"])
        if state["drawn"] >= 2 or not more:
            _end_turn(state)
        return text

    if kind == "claim":
        route_id = move.get("route")
        if not isinstance(route_id, int):
            raise RuleError("No such route")
        cost = route_cost(state, pid, route_id, move.get("color"))
        for card in cost:
            me["hand"].remove(card)
        state["discard"] += cost
        route = MAPS[state["map"]]["routes"][route_id]
        me["planes"] -= route["length"]
        me["score"] += POINTS[route["length"]]
        me["routes"].append(route_id)
        state["owners"][str(route_id)] = pid
        state["passes"] = 0
        _score_tickets(state, pid)  # only the player sees it, through their own score and tickets
        _refill(state)
        _end_turn(state)
        return f"claimed {route['a']} - {route['b']}"

    if kind == "draw_tickets":
        if not state["ticket_deck"]:
            raise RuleError("No tickets left")
        me["offer"] = [state["ticket_deck"].pop() for _ in range(min(3, len(state["ticket_deck"])))]
        state["passes"] = 0
        return "drew new tickets"

    if kind == "pass":
        if not _can_pass(state, pid):
            raise RuleError("You still have a move available")
        state["passes"] += 1
        if state["passes"] >= len(state["order"]):
            _finish(state)
        else:
            _end_turn(state)
        return "passed"

    raise RuleError("Unknown move")


def view(state, viewer_id):
    """The game as one player may see it: no opponents' cards or points, no deck order. All is shown at the end."""
    board = MAPS[state["map"]]

    def ticket(t):
        a, b, points = board["tickets"][t]
        return {"id": t, "a": a, "b": b, "points": points}

    me = state["players"][str(viewer_id)]
    finished = state["phase"] == "finished"
    return {
        "phase": state["phase"],
        "current_player_id": current(state) if state["phase"] == "play" else None,
        "market": state["market"], "deck_count": len(state["deck"]) + len(state["discard"]),
        "tickets_left": len(state["ticket_deck"]), "owners": state["owners"], "drawn": state["drawn"],
        "final_round": state["final_turns"] is not None, "results": state["results"],
        "can_pass": state["phase"] == "play" and current(state) == viewer_id and _can_pass(state, viewer_id),
        "stats": {pid: {"score": p["score"] if finished or pid == str(viewer_id) else None,
                        "planes": p["planes"], "cards": len(p["hand"]),
                        "tickets": len(p["tickets"])} for pid, p in state["players"].items()},
        "me": {"hand": me["hand"], "offer": [ticket(t) for t in me["offer"]],
               "tickets": [{**ticket(t), "done": connected(board["routes"], me["routes"], *board["tickets"][t][:2])}
                           for t in me["tickets"]]},
        "revealed": {pid: [{**ticket(t), "done": connected(board["routes"], p["routes"], *board["tickets"][t][:2])}
                           for t in p["tickets"]] for pid, p in state["players"].items()}
        if finished else None,
    }
