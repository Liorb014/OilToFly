"""Loads the maps. Edit maps.json to change cities, routes or tickets."""
import json
from pathlib import Path

MAPS = json.loads((Path(__file__).parent / "maps.json").read_text())
COLORS = ["red", "blue", "green", "yellow", "black", "white"]
LENGTHS = ("quick", "normal")


def planes(map_id, length):
    full = MAPS[map_id]["planes"]
    return round(full * 0.6) if length == "quick" else full
