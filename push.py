"""Tells the owner's phone the moment someone goes into one of the four games: a notification with the game and the
player's name.

The activity page (leads/) turns it on, in a browser that has the owner's key: the browser gives an address of its maker's
push service, and it is kept in the `phones` table. entries.py calls entered() once for each new entry of a player, so what
counts as an entry there counts here too: being back within two minutes is the same one, visitors and bots are none.

The name is only passed on: it is never kept here, and neither the page nor its history shows it. The push service in
between can't read it either, as every message is sealed for that one browser (RFC 8291). The server signs its messages
(RFC 8292) with a key that it makes by itself the first time and keeps in `housekeeping`.
"""
import base64
import functools
import hashlib
import hmac
import http.client
import json
import logging
import os
import queue
import re
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

import db
import limits

log = logging.getLogger("uvicorn.error")  # the server's own log: Render's Logs, docker compose logs, kubectl logs

NAMES = {"oiltofly": "OilToFly", "colonist": "Colonist Rush", "fingler": "Secret Fingler", "casino": "Casino 81"}
ALL = "המשחקים שלי"
ABOUT = "https://game-leads.onrender.com"  # who sends, for the push service
# The push services of Chrome, of other browsers made from Chromium (they get Google's second address), Firefox, Safari
# and Edge. The server calls no other address.
SERVICES = ("fcm.googleapis.com", "jmt17.google.com", "updates.push.services.mozilla.com", "web.push.apple.com",
            ".notify.windows.com")
ADDRESS = re.compile(r"https://[a-z0-9.-]+/[\w.~:/?@!$&'()*+,;=%-]+", re.ASCII)
PHONES = 10  # browsers with notifications on, at most; the ones that turned them on last stay
KEEP_FOR = 24 * 60 * 60  # seconds the push service keeps a message for a phone that is off
TRIES = (0, 2, 10)  # seconds before each try to hand a message over
NAME_LENGTH = 40
# So nobody can bury the phone: 20 entries in a row, then one more every 30 seconds. Above that, one notification says
# that there are many, at most every 10 minutes. The history has them all.
one_by_one, many = limits.Bucket(1 / 30, 20), limits.Bucket(1 / 600, 1)

waiting = queue.SimpleQueue()
sender = None
starting = threading.Lock()


def b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# ---- The server's own key ----
@functools.lru_cache(maxsize=1)
def key():
    """Made once and kept in the database, so that it stays the same for every process and after every restart: a
    browser takes messages only from the key it was given when notifications were turned on."""
    fresh = ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value.to_bytes(32)
    with db.transaction(write=True) as con:
        con.execute("INSERT INTO housekeeping (name, value) VALUES ('push_key', ?) ON CONFLICT (name) DO NOTHING",
                    (b64(fresh),))
        kept = con.one("SELECT value FROM housekeeping WHERE name = 'push_key'")["value"]
    return ec.derive_private_key(int.from_bytes(unb64(kept)), ec.SECP256R1())


def point(private):
    return private.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)


def public():
    """What the browser needs to turn notifications on."""
    return b64(point(key()))


def signed(address, at):
    """The Authorization header that shows the push service who sends (RFC 8292)."""
    claims = {"aud": f"https://{urlsplit(address).hostname}", "exp": int(at) + 12 * 60 * 60, "sub": ABOUT}
    text = ".".join(b64(json.dumps(part, separators=(",", ":")).encode())
                    for part in ({"typ": "JWT", "alg": "ES256"}, claims))
    r, s = decode_dss_signature(key().sign(text.encode(), ec.ECDSA(hashes.SHA256())))
    return f"vapid t={text}.{b64(r.to_bytes(32) + s.to_bytes(32))}, k={public()}"


def hkdf(salt, secret, info, length):
    return hmac.digest(hmac.digest(salt, secret, "sha256"), info + b"\1", "sha256")[:length]


def sealed(text, p256dh, auth, own=None, salt=None):
    """The bytes to send, which only the browser with these keys can open (RFC 8291). own, salt: new ones every time."""
    own, salt = own or ec.generate_private_key(ec.SECP256R1()), salt or os.urandom(16)
    theirs, mine = unb64(p256dh), point(own)
    shared = own.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), theirs))
    secret = hkdf(unb64(auth), shared, b"WebPush: info\0" + theirs + mine, 32)
    lock = AESGCM(hkdf(salt, secret, b"Content-Encoding: aes128gcm\0", 16))
    nonce = hkdf(salt, secret, b"Content-Encoding: nonce\0", 12)
    return salt + (4096).to_bytes(4) + bytes([len(mine)]) + mine + lock.encrypt(nonce, text + b"\2", None)


# ---- The phones ----
def owner():
    """Goes with each phone. When the owner changes STATS_KEY, whoever turned notifications on with the old key gets no
    more of them; the owner's own page turns them on again by itself the next time it is opened."""
    stats_key = os.environ.get("STATS_KEY", "").strip()
    return hashlib.sha256(f"phone {stats_key}".encode()).hexdigest() if stats_key else None


def reachable(address):
    if not ADDRESS.fullmatch(address):
        return False
    host = urlsplit(address).hostname
    return any(host.endswith(s) if s.startswith(".") else host == s for s in SERVICES)


def add(address, p256dh, auth, app=False):
    """Turns notifications on for one browser, or for the Game Leads app, which registers with Google as a browser does.
    ValueError: not an address or keys that can work."""
    if not reachable(address):
        host = re.match(r"https?://([a-z0-9.-]{1,80})", address)  # the host alone: the rest is private to that browser
        log.warning("[push] a browser whose push service isn't on the list: %s", host[1] if host else "no address")
        raise ValueError("not a push address")
    if len(unb64(auth)) != 16:
        raise ValueError("not a browser's key")
    ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64(p256dh))
    with db.transaction(write=True) as con:
        con.execute("""INSERT INTO phones (address, p256dh, auth, owner, added, app) VALUES (?,?,?,?,?,?)
            ON CONFLICT (address) DO UPDATE SET p256dh = excluded.p256dh, auth = excluded.auth, owner = excluded.owner,
            added = excluded.added, app = excluded.app""",
                    (address, p256dh, auth, owner(), datetime.now(timezone.utc).isoformat(), int(app)))
        con.execute("""DELETE FROM phones WHERE address NOT IN
            (SELECT address FROM phones ORDER BY added DESC, address LIMIT ?)""", (PHONES,))


def remove(address):
    db.run("DELETE FROM phones WHERE address = ?", (address,))


def phones():
    """Who gets the messages now. Every entry should show once on the owner's phone: so while the app takes them, the
    browsers don't get them. They stay on the list, for when it no longer does."""
    return db.rows("""SELECT address, p256dh, auth FROM phones WHERE owner = ?
        AND app = (SELECT MAX(app) FROM phones WHERE owner = ?) ORDER BY added""", (owner(), owner()))


def in_app():
    """Whether the app takes them, and not the browsers."""
    return db.one("SELECT 1 AS x FROM phones WHERE owner = ? AND app = 1", (owner(),)) is not None


# ---- Sending ----
def clean(name):
    """A name as it may stand in a notification. Players type what they like, so nothing invisible stays (line breaks,
    marks that turn the text around), and it is cut if long. What is ours stands before it: see entered()."""
    text = "".join(c if c.isprintable() else " " if c.isspace() else "" for c in name) if isinstance(name, str) else ""
    return " ".join(text.split())[:NAME_LENGTH].strip()


def entered(game, name, at, entry):
    """Someone just went into a game. Returns at once: the message goes out from a thread of its own, so a push service
    that is slow or down holds up nobody. The title is the game alone, and the name comes last, between marks that keep
    its direction (Hebrew or English) from moving the words around it."""
    ms = int(at.timestamp() * 1000)
    if one_by_one.allow("entries"):
        who = clean(name)
        tell({"title": NAMES[game], "body": f"כניסה חדשה: \u2068{who}\u2069" if who else "כניסה חדשה, בלי שם",
              "tag": entry, "at": ms})
    elif many.allow("many"):
        tell({"title": ALL, "body": "הרבה כניסות ברצף. כולן מופיעות בהיסטוריה.", "tag": "many", "at": ms})


def hello(address):
    """The first notification, right after they were turned on, to show that they arrive. False: it wasn't taken."""
    phone = db.one("SELECT address, p256dh, auth FROM phones WHERE address = ?", (address,))
    return phone is not None and send(phone, {
        "title": ALL, "body": "ההתראות פועלות. מעכשיו תגיע התראה כשמישהו נכנס למשחק.", "tag": "hello",
        "at": int(time.time() * 1000)}, TRIES[:2])


def tell(message):
    global sender
    waiting.put(message)
    with starting:
        if sender is None:
            sender = threading.Thread(target=loop, name="push", daemon=True)
            sender.start()


def loop():
    while True:
        pass_on(waiting.get())


def pass_on(message):
    try:
        asked = set()
        # Again after that: if the app turned out to be gone from the phone, this very message goes to the browsers.
        while left := [phone for phone in phones() if phone["address"] not in asked]:
            for phone in left:
                asked.add(phone["address"])
                send(phone, message)
    except Exception:  # one message that fails must never stop the next ones
        log.exception("[push] a notification was missed")


def send(phone, message, tries=None):
    """Hands one message to the push service of one phone. True: taken, and it is on its way."""
    body = sealed(json.dumps(message, ensure_ascii=False).encode(), phone["p256dh"], phone["auth"])
    for wait in tries or TRIES:
        time.sleep(wait)
        try:
            status, said = deliver(phone["address"], body, {
                "Authorization": signed(phone["address"], time.time()), "Content-Encoding": "aes128gcm",
                "Content-Type": "application/octet-stream", "TTL": str(KEEP_FOR), "Urgency": "high"})
        except (OSError, http.client.HTTPException) as error:
            status, said = 0, str(error)
        if 200 <= status < 300:
            return True
        if status in (404, 410):  # turned off in the browser, or the browser is gone
            remove(phone["address"])
            log.info("[push] a phone no longer takes notifications, so it was taken off the list")
            return False
        if 400 <= status < 500 and status != 429:
            break  # it will say the same again
    log.warning("[push] not taken (%s) %s", status or "no answer", said)
    return False


def deliver(address, body, headers):
    """One request, to an address that reachable() allowed. Follows no redirects."""
    to = urlsplit(address)
    con = http.client.HTTPSConnection(to.hostname, timeout=10)
    try:
        con.request("POST", f"{to.path}?{to.query}" if to.query else to.path, body, headers)
        answer = con.getresponse()
        return answer.status, answer.read(300).decode("utf-8", "replace")
    finally:
        con.close()
