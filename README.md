# OilToFly

Online board game for 2-5 players, inspired by Ticket to Ride, with its own map and flight theme.

## Run
    pip install -r requirements.txt
    uvicorn server:app --port 8000

Open http://localhost:8000. To play alone as two people, use a second browser or a private window.
To let others on your Wi-Fi join, add `--host 0.0.0.0` and give them `http://<your-computer-ip>:8000`.

To put the game online see **[DEPLOY.md](DEPLOY.md)** (Docker Compose or Kubernetes).

## Rules (proposed defaults, change as you like)
- Choose a map (World, Europe, Asia, Africa, North America, South America) and a Quick or Normal game.
  The host can change both until the game starts.
- Each player starts with 18-30 planes (depends on map; quick games use 60%), 4 fuel cards and 3 destination tickets (keep at least 2).
- On your turn do ONE of:
  - Draw 2 fuel cards (face-up or from the deck). A face-up wild counts as both.
  - Claim a route by paying one card per plane in the route's color. Wilds replace any color.
  - Take 3 new tickets and keep at least 1.
- Route points by length 1-6: 1, 2, 4, 7, 10, 15.
- When someone ends a turn with 2 planes or fewer, everyone plays one last turn.
- At the end, completed tickets add their points and unfinished ones subtract them.
  The longest continuous path gets +10.
- Ties: most completed tickets, then longest path; still equal means a draw.
- No double routes: each route belongs to one player.
- On the map, each oil barrel on a route is one fuel card (and one plane) needed to claim it.

## Files
- `game.py` rules (numbers such as PLANES and POINTS are at the top)
- `maps.json` all maps: cities, routes, tickets, planes (`maps.py` loads it)
- `server.py` accounts, lobby; `db.py` saving (SQLite locally, PostgreSQL online); `limits.py` abuse limits
- `static/index.html` game screen

## What is saved (SQLite file `oiltofly_v4.db`)
- The full game, so it survives a server restart.
- Per participant: score, planes left, claimed routes, cards, tickets.
- Every move, with score and planes after it.
The server checks every move, and never sends one player's cards or tickets to another before the end.

## Test
    pip install -r requirements-dev.txt
    pytest

## Not done yet
- No passwords: your login lives in the browser you signed up in.
- A player who leaves stalls the game (no turn timer).
- No chat, sounds or computer opponents.
- See the known limits in DEPLOY.md before inviting a crowd.
