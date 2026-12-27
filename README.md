# OilToFly

Online board game for 2-5 players, inspired by Ticket to Ride, with its own map and flight theme.

More of my projects are in [my portfolio](https://liorb014.github.io/).

## Run
    pip install -r requirements.txt
    uvicorn server:app --port 8000

Open http://localhost:8000. To play alone as two people, use a second browser or a private window.
To let others on your Wi-Fi join, add `--host 0.0.0.0` and give them `http://<your-computer-ip>:8000`.

To put the game online see **[DEPLOY.md](DEPLOY.md)** (Docker Compose).

## Rules (proposed defaults, change as you like)
- Choose a map (World, Europe, Asia, Africa, North America, South America) and a Quick or Normal game.
  The host can change both until the game starts.
- Each player starts with 48 planes (29 in a quick game), 4 fuel cards and 3 destination tickets (keep at least 2).
- On your turn do ONE of:
  - Draw 2 fuel cards (face-up or from the deck). A face-up wild counts as both.
  - Claim a route by paying one card per plane in the route's color. Wilds replace any color.
  - Take 3 new tickets and keep at least 1.
- Route points by length 1-6: 1, 2, 4, 7, 10, 15.
- Route lengths on every map, longer lines getting more barrels: about 10% are 1 barrel, 25% are 2, 25% are 3,
  15% are 4, 15% are 5, and only the longest 10% are 6.
- When someone ends a turn with 2 planes or fewer, or no free route is short enough for anyone, everyone else plays
  one last turn; the player who brought the end doesn't play again.
- A ticket pays as soon as your routes link its two cities (any direction, any order). It is worth the barrels
  on the shortest way between them: at least 4 points and at most 24 (a very far pair gets +1 from 30 barrels and +2 from 38). Unfinished tickets are subtracted at the end.
  The longest continuous path gets +10.
- Points are secret: during the game each player sees only their own score, and nobody is told when someone
  else completes a ticket. Everyone's points are shown at the end.
- Ties: most completed tickets, then the longest path (its length, even when nobody tied gets the bonus); still equal means a draw.
- Double routes: with 4-5 players both lanes can be used (by different players); with 2-3 players only one lane, and nobody takes both. A lane that nobody can take any more is drawn faded, which only happens with 2-3 players. Routes are straight lines like in Ticket to Ride and never cross; they only meet at cities. Every city has 2-6 neighbours (usually 3-4), about 3 in 10 links are double, and every continent has several ways out.
- On the map, each oil barrel on a route is one fuel card (and one plane) needed to claim it.
- Game screen: the players on top, then the map and your tickets/card bank; your hand starts level with the moves log below (the page scrolls if needed). Drag the bars to resize and the dots to move panels between the two right-hand columns (saved per browser).
  On a phone the panels under the map (tickets, card bank, hand, chat, moves, help) are one list: the ▲ ▼ arrows
  inside each panel, along the side where its text starts, move it up or down (also saved per browser).
- Your tickets list always shows the unfinished tickets first.
- Zooming and dragging slide and stretch the map as it was last drawn, and it is drawn again, sharp, a moment after they
  stop (`slideMap`), so they stay smooth on phones.
- A move changes only what it touches on the screen (`patch` in `static/index.html`): the map, the scrolled panels and
  a message being typed stay as they are.
- Whose turn it is shows on a thin strip along the bottom edge of the map, in that player's colour, with the Pass button
  when passing is allowed. When the map is taller than the screen the strip stays in sight at the bottom of the screen.
- Maps look like a real atlas: real coastlines and country borders (gently stretched so the cities have room), soft country colours, blue sea with shallow water along the coasts. The routes are straight and clean on top: thick lines with a dark edge and big barrels, in strong fuel colours, and a dashed flight line down the middle while a route is free. A bought route is clearly taken: wider and solid, in its owner's colour, inside a white outline, with a big plane on each barrel. Names, barrels and lines keep clear gaps (checked by the tests). Other map colours can be picked in Settings.
- 3D map (Settings, on by default): the map is seen at an angle, like a board on a table. The land stands on cliffs
  above the sea, city dots are tokens lying on the ground, and barrels, signs and ships stand upright, the nearer ones
  in front. The tilt is mild (0.85) so that name signs don't run into each other; turning it off gives the flat map.
- Pointing at a ticket makes its two cities glow on the map; a click or tap keeps them glowing for 4 seconds.
  Only that player sees it.
- Sounds: a soft tick when the turn passes to someone else, a cabin "ding-dong" when it is your turn (also when you
  open a game that is waiting on you).
- Turn alert (Settings, on by default): when it is your turn "Your turn!" pops up for a moment and phones buzz. If the
  game is in a background tab, its title flashes "🔔 Your turn!" until you look, and a notification pops up once you
  allow it in Settings (browsers allow notifications only on https, or on localhost).
- Music: six tunes made by the browser (Calm skies, Night flight, Tailwind, Island hop, Jet stream, Desert wind).
  Pick one in Settings, or let them play one after another, about a minute each.
- Leaderboard (on the welcome page, open to everyone): each player's best score from all finished games, with wins
  and games played. Games still being played don't count, since points are secret until the end.
- Map pieces size, in `static/index.html`: `DRUM` sets the barrels (about 38 map pixels across, which fills most of
  the room `maps.json` keeps around them) and `PLANE` the plane on a bought route's barrels (it sticks out of the
  barrel a little), `LINE` and `EDGE` the width of a route line's colour and of its dark edge,
  `TAKEN_WIDER` and `TAKEN_RIM` how much wider a bought route is and how wide its white outline,
  and `GROW` makes city dots and name signs bigger (now 2 map pixels on every side).
- Looks: a globe with circling planes on the welcome page; waves and ships in the sea of every map.
- Bots: in the waiting room the host can add bots at three levels. Easy plays at random; Medium works on its
  tickets; Hard also takes the face-up colours it needs and saves cards for long routes. They move about a second apart.
- Leaving: if a player closes the game or stops answering for 8 seconds, the others see a 10-second countdown.
  If the player isn't back by then, a Medium bot plays for them until they return.
- Game over: a results board opens, like at the end of a board game: the winner in their colour, then three tabs.
  Score: routes, tickets, longest path bonus and total for every player, in order. Statistics: routes and barrels
  claimed, longest route and path, tickets completed and missed, turns, cards from the deck and face up, ticket draws,
  passes, planes and cards left (the best in each row stands out). Tickets and routes: how each player's points add up.
  From there: a rematch (same players and bots, same map), back to the welcome page, or back to the map, whose strip
  opens the results again.
- Premium (free switch while testing, the star button at the top): chat and emotes in games, direct messages,
  your own colour, profile picture and name, private games joined with a code or invite link, removing players
  from games you host (a bot takes their seat), and your own songs (kept only in your browser, heard only by you).
- Your own colour: one of the ready-made colours, or any colour at all from the rainbow circle (the browser's colour
  picker). In a game, a player whose colour looks nearly the same as the colour of someone seated before them gets
  another colour there (`ALIKE` in `server.py`; the ready-made colours are all far enough apart). Names and icons on
  a dark colour turn white.

## Files
- `game.py` rules (numbers such as PLANES and POINTS are at the top)
- `maps.json` all maps, made by an offline generator, not by hand: real countries (Natural Earth,
  public domain, stretched around the cities), cities in the middle of them, routes (planar, straight, single or double), barrel positions, signs,
  tickets, planes (`maps.py` loads it). Moving a city or changing a route also means updating its barrel positions.
- `server.py` accounts, lobby, presence, chat and messages; `bots.py` the computer players; `db.py` saving (SQLite locally, PostgreSQL online); `limits.py` abuse limits
- `static/index.html` welcome menu, game screen, settings (looks, music, sounds), English and Hebrew.
  Sounds and music are generated by the browser. Settings are saved per browser.
- `k8s/` Kubernetes files and the scripts to run and watch them (see DEPLOY.md);
  `.github/workflows/check.yml` the tests and a start-up check on every push
- `k8s/control.ps1` (and `k8s/control/`) the control app: watches the pods live, shows what crashed and why, and fixes
  it from this computer or your phone, by itself in auto mode (see DEPLOY.md)
- `tools/loadtest.py` hundreds of simulated players at once, to see how many the server can take (see DEPLOY.md)
- `leads/` the activity page, at https://game-leads.onrender.com, a free static site (Render: root directory `leads`), so it
  opens at once and never sleeps. It shows how many are playing now in OilToFly, Colonist Rush, Secret Fingler and Casino 81,
  how many have a game open without being in a room yet (visitors: each open tab says so every 30 seconds, here to
  `POST /here` with a random id, kept 75 seconds in the `visitors` table), the bots in those rooms and each server's memory,
  refreshed every 20 seconds while it is on screen. Its old address here, `/live/`, leads there. On a phone, open it and
  choose **Add to Home Screen** (iPhone: Share menu in Safari; Android: Chrome's menu) to get it as an app. It reads
  `/stats` here (only that address may ask from a browser: `LEADS` in `server.py`) and `/api/stats` on the other games:
  counts only, never a name or a join code. The numbers are for the owner alone: set the same secret `STATS_KEY` on each
  game's server (without it, those addresses answer 404) and type it into the page once; it stays on that phone and goes in
  an `Authorization: Bearer` header, never in the address. Opening it wakes a sleeping free service, which then stays up 15
  minutes, so it stops refreshing by itself 5 minutes after the last tap.
  Its **history** tab (`#history`) lists every entry to the four games: who went in, when it started and how long it lasted.
  Its **notifications** button (להפעיל התראות) makes this phone show one each time someone goes into a game, with the game
  and the player's name, also while the page is closed. It works in a browser (Chrome or Opera on Android), once in each
  browser. The Game Leads app for Android shows this page in a WebView, which has no notifications for pages, so from
  version 1.1 the app takes the same messages by itself: it registers with the phone's Google Play services as a browser
  does, with this server's public key, and the page passes on where to send (`LiorPhone`, `phoneAlerts`). Every entry
  shows once: while the app takes them, browsers get none, and when it no longer does they get them again
- `loading/` the page players see while a sleeping server wakes up, instead of the host's page: `site/index.html` is one file
  in the game's look, in Hebrew and English. It asks `/healthz` every 2.5 seconds, opens the game by itself the moment it
  answers, and offers **Try again** after 75 seconds. The service worker `sw.js` shows it at the game's own address, in
  every browser that has been in the game before, only when the server doesn't answer as the game (the game marks its
  answers with `X-Game`). A browser's first visit while the server sleeps still gets the host's page: nothing of ours is
  running then. The same page also stands at https://play-oiltofly.onrender.com, a free static site (Render: root
  directory `loading/site`) that opens the game. Nothing links there any more: everything happens at the game's own address
- `entries.py` that history, one row an entry in the `entries` table: players (someone in a room; here, with a game open
  from its waiting room on) and visitors (someone who opened a game and never went into a room). Being back within two
  minutes is still the same entry. OilToFly writes its own; the other games send theirs to `POST /entries` with the
  owner's key, or, like Casino 81, with a proof that the game itself confirms when asked. A row has a random id, the
  game, its times and, for a player who chose one, the name they play under (since Dec 24 2026); only the owner's key opens
  it. Rows from before the history began say so in `source` and show as "about"
- `push.py` those notifications (Web Push): `entries.py` calls it once for each new entry of a player. The
  message, with the name, is sealed for that one browser: the push service that passes it on can't read it. The browsers
  are in the `phones` table, turned on and off at `/push` with the owner's key; changing `STATS_KEY` ends them all until the
  page is opened with the new one. The server makes its own signing key the first time and keeps it in `housekeeping`, so
  there is nothing to set up. More than 20 entries in a row become one notification that says there are many
- `activity.py` writes `[stats] rooms=N players=M` to the server's log when it starts and whenever either number changes:
  people (not bots) with a running game on screen, and those games. Their names follow, 50 at most, as in
  `[stats] rooms=1 players=2 names=["Avi","Dana"]`, and a line is written also when only the names change. The other
  games write the same line. Only the owner can read the log, and the activity page gets the numbers without the names.
  It looks every 10 seconds (`STATS_LOG_SECONDS`, 0 turns it off) and leaves the database alone while nobody plays

## What is saved (SQLite file `oiltofly_v4.db`)
- The full game, so it survives a server restart.
- Per participant: score, planes left, claimed routes, cards, tickets.
- Every move, with score and planes after it.
The server checks every move, and never sends one player's cards, tickets or points to another before the end.

## Test
    pip install -r requirements-dev.txt
    pytest

## Not done yet
- No passwords: your login lives in the browser you signed up in.
- Premium is a free switch: there is no payment yet.
- See the known limits in DEPLOY.md before inviting a crowd.
