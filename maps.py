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


# A ticket is worth the length of its shortest way: long trips pay more, short ones less.
for _map in MAPS.values():
    _map["tickets"] = [[a, b, distance(_map["routes"], a, b)] for a, b, _ in _map["tickets"]]


def planes(map_id, length):
    full = MAPS[map_id]["planes"]
    return round(full * 0.6) if length == "quick" else full
