"""Loads the maps. Edit maps.json to change cities, routes or tickets."""
import heapq
import json
from pathlib import Path

MAPS = json.loads((Path(__file__).parent / "maps.json").read_text())
COLORS = ["red", "blue", "green", "yellow", "black", "white"]
LENGTHS = ("quick", "normal")


def distance(routes, a, b):
    """Fewest barrels needed to get from a to b."""
    todo, seen = [(0, a)], set()
    while todo:
        total, city = heapq.heappop(todo)
        if city == b:
            return total
        if city in seen:
            continue
        seen.add(city)
        for r in routes:
            if city in (r["a"], r["b"]):
                heapq.heappush(todo, (total + r["length"], r["b"] if city == r["a"] else r["a"]))
    raise ValueError(f"{a} and {b} are not connected")


TICKET_MIN, TICKET_MAX = 4, 24


def ticket_points(way):
    """A ticket is worth the barrels of its shortest way, but never less than 4 or more than 24.
    A trip that is far beyond 24 barrels gets a small extra: +1 from 30 barrels, +2 from 38."""
    if way <= TICKET_MAX:
        return max(TICKET_MIN, way)
    return TICKET_MAX + (way >= 30) + (way >= 38)


for _map in MAPS.values():
    _map["tickets"] = [[a, b, ticket_points(distance(_map["routes"], a, b))] for a, b, _ in _map["tickets"]]


def planes(map_id, length):
    full = MAPS[map_id]["planes"]
    return round(full * 0.6) if length == "quick" else full
