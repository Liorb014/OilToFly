"""push.py: the notification on the owner's phone for each entry. The addresses that turn it on and off, and what the
games send, are tested in test_entries.py."""
import json
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

os.environ.setdefault("OILTOFLY_DB", os.path.join(tempfile.mkdtemp(), "test.db"))

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import db
import entries
import limits
import push

NOW = datetime(2027, 3, 1, 12, tzinfo=timezone.utc)


def private(text):
    return ec.derive_private_key(int.from_bytes(push.unb64(text)), ec.SECP256R1())


class Browser:
    """A browser with notifications on, and its push service: opens what it gets the way a browser does (RFC 8291)."""
    def __init__(self, name):
        self.address = f"https://fcm.googleapis.com/fcm/send/{name}:APA91b"
        self.own, self.secret = ec.generate_private_key(ec.SECP256R1()), os.urandom(16)
        self.keys = {"address": self.address, "p256dh": push.b64(push.point(self.own)), "auth": push.b64(self.secret)}
        self.answers, self.got, self.asked = [], [], []

    def take(self, body, headers):
        answer = self.answers.pop(0) if self.answers else 201
        self.asked.append(headers)
        if isinstance(answer, Exception):
            raise answer
        if answer == 201:
            self.got.append(json.loads(self.open(body)))
        return answer, "said"

    def open(self, body):
        salt, size, length = body[:16], int.from_bytes(body[16:20]), body[20]
        theirs, sealed = body[21:21 + length], body[21 + length:]
        assert (size, length) == (4096, 65) and len(body) <= 4096
        shared = self.own.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), theirs))
        secret = push.hkdf(self.secret, shared, b"WebPush: info\0" + push.point(self.own) + theirs, 32)
        text = AESGCM(push.hkdf(salt, secret, b"Content-Encoding: aes128gcm\0", 16)).decrypt(
            push.hkdf(salt, secret, b"Content-Encoding: nonce\0", 12), sealed, None)
        assert text.endswith(b"\2")
        return text[:-1]


@pytest.fixture
def phones(monkeypatch):
    """Turns notifications on for new browsers: phones("a"). Nothing leaves this computer."""
    db.init()
    with db.transaction(write=True) as con:
        for table in ("phones", "entries"):
            con.execute(f"DELETE FROM {table}")
    monkeypatch.setenv("STATS_KEY", "test-owner-key")
    monkeypatch.setattr(push, "one_by_one", limits.Bucket(1 / 30, 20))
    monkeypatch.setattr(push, "many", limits.Bucket(1 / 600, 1))
    monkeypatch.setattr(push, "TRIES", (0, 0, 0))
    monkeypatch.setattr(push, "tell", push.pass_on)  # at once, not from the sending thread
    here = {}
    monkeypatch.setattr(push, "deliver", lambda address, body, headers: here[address].take(body, headers))

    def on(name):
        b = Browser(name)
        here[b.address] = b
        push.add(**b.keys)
        return b
    return on


def test_seals_a_message_as_the_standard_says():
    """The example in RFC 8291, appendix A: same keys, same salt, same bytes."""
    body = push.sealed(
        b"When I grow up, I want to be a watermelon",
        "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4", "BTBZMqHH6r4Tts7J_aSIgg",
        own=private("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), salt=push.unb64("DGv6ra1nlYgDCS1FRnbzlw"))
    assert push.b64(body) == (
        "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_"
        "yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")


def test_signs_with_a_key_of_its_own_that_stays_the_same(phones):
    phone = phones("signed")
    first = push.public()
    push.key.cache_clear()  # another process, or the server after a restart
    assert push.public() == first and len(push.unb64(first)) == 65
    push.entered("casino", "Avi", NOW, "entry-1")
    headers = phone.asked[0]
    assert (headers["Content-Encoding"], headers["Urgency"], headers["TTL"]) == ("aes128gcm", "high", "86400")
    token, key = headers["Authorization"].removeprefix("vapid t=").split(", k=")
    head, claims, signature = token.split(".")
    raw = push.unb64(signature)
    ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), push.unb64(key)).verify(
        encode_dss_signature(int.from_bytes(raw[:32]), int.from_bytes(raw[32:])), f"{head}.{claims}".encode(),
        ec.ECDSA(hashes.SHA256()))  # raises if it isn't right
    claims = json.loads(push.unb64(claims))
    assert key == first and json.loads(push.unb64(head)) == {"typ": "JWT", "alg": "ES256"}
    assert claims["aud"] == "https://fcm.googleapis.com" and 0 < claims["exp"] - time.time() <= 24 * 60 * 60


def test_every_phone_hears_who_went_into_which_game(phones):
    a, b = phones("a"), phones("b")
    push.entered("casino", "Avi", NOW, "entry-1")
    push.entered("oiltofly", "דנה", NOW, "entry-2")
    push.entered("colonist", None, NOW, "entry-3")
    at = int(NOW.timestamp() * 1000)
    assert a.got == b.got == [
        {"title": "Casino 81", "body": "כניסה חדשה: \u2068Avi\u2069", "tag": "entry-1", "at": at},
        {"title": "OilToFly", "body": "כניסה חדשה: \u2068דנה\u2069", "tag": "entry-2", "at": at},
        {"title": "Colonist Rush", "body": "כניסה חדשה, בלי שם", "tag": "entry-3", "at": at}]
    assert set(push.NAMES) == set(entries.GAMES)


def test_no_name_can_break_a_notification_or_look_like_another(phones):
    phone = phones("a")
    for name, shown in (("  two   words ", "two words"), ("a\nCasino 81\r\nb", "a Casino 81 b"),
                        ("\u202eivA\u2069\u2067x\u200f", "ivAx"), ("\x00\x1b[31mred", "[31mred"), ("x" * 500, "x" * 40),
                        ('", "title": "Bank', '", "title": "Bank'), ("half \ud83d", "half"), ("👍 ok", "👍 ok")):
        push.entered("fingler", name, NOW, "entry-1")
        assert (phone.got[-1]["title"], phone.got[-1]["body"]) == ("Secret Fingler", f"כניסה חדשה: \u2068{shown}\u2069"), name
    for name in ("", "   ", "\u200b\u2068\n", None, 7, ["Avi"]):
        push.entered("fingler", name, NOW, "entry-1")
        assert phone.got[-1]["body"] == "כניסה חדשה, בלי שם", name


def test_a_phone_that_turned_them_off_is_forgotten_and_the_others_still_hear(phones):
    gone, here = phones("gone"), phones("here")
    gone.answers = [410]
    push.entered("casino", "Avi", NOW, "entry-1")
    push.entered("casino", "Dana", NOW, "entry-2")
    assert len(gone.asked) == 1 and len(here.got) == 2
    push.remove(here.address)
    push.entered("casino", "Noa", NOW, "entry-3")
    assert len(here.got) == 2 and push.phones() == []


def test_tries_again_when_the_push_service_is_down_but_not_when_it_refuses(phones):
    phone = phones("a")
    phone.answers = [503, OSError("no network")]
    push.entered("casino", "Avi", NOW, "entry-1")
    assert (len(phone.asked), len(phone.got)) == (3, 1)
    phone.answers = [500, 429, 500]
    push.entered("casino", "Dana", NOW, "entry-2")
    phone.answers = [403]
    push.entered("casino", "Noa", NOW, "entry-3")
    assert (len(phone.asked), len(phone.got), len(push.phones())) == (7, 1, 1)
    assert push.hello(phone.address) and phone.got[-1]["title"] == push.ALL
    phone.answers = [403]
    assert not push.hello(phone.address) and not push.hello("https://fcm.googleapis.com/unknown")


def test_only_a_push_service_is_ever_called(phones, caplog):
    good = Browser("a").keys
    for address in ("https://fcm.googleapis.com/fcm/send/a:b-c_d", "https://jmt17.google.com/fcm/send/a:b-c_d",
                    "https://updates.push.services.mozilla.com/wpush/v2/gA=", "https://web.push.apple.com/QA", "https://wns2-db5p.notify.windows.com/w/?token=a%2fb"):
        push.add(**{**good, "address": address})
    for bad in ({"address": a} for a in (
            "http://fcm.googleapis.com/x", "https://example.com/x", "https://127.0.0.1/x", "https://fcm.googleapis.com.example.com/x",
            "https://fcm.googleapis.com@example.com/x", "https://example.com/fcm.googleapis.com", "https://fcm.googleapis.com:8443/x",
            "https://notify.windows.com.example.com/", "https://fcm.googleapis.com/x\r\nHost: example.com", "https://fcm.googleapis.com/ x",
            "https://fcm.googleapis.com/ש", "https://google.com/x",
            "https://www.google.com/x", "https://jmt17.google.com.example.com/x", "")):
        with pytest.raises(ValueError):
            push.add(**{**good, **bad})
    # What the log says of a browser that isn't on the list: the push service, and nothing of its own address.
    said = [r.getMessage() for r in caplog.records]
    assert "[push] a browser whose push service isn't on the list: example.com" in said and not any("/x" in s for s in said)
    for bad in ({"p256dh": ""}, {"p256dh": "AAAA"}, {"p256dh": push.b64(b"\4" + b"\1" * 64)}, {"auth": ""}, {"auth": "ש"}, {"auth": "AAAA"}):
        with pytest.raises(ValueError):
            push.add(**{**good, **bad})
    assert len(push.phones()) == 5


def test_a_new_key_of_the_owner_ends_the_old_ones(phones, monkeypatch):
    phone = phones("a")
    monkeypatch.setenv("STATS_KEY", "a new key")
    push.entered("casino", "Avi", NOW, "entry-1")
    assert phone.got == []
    push.add(**phone.keys)  # the page is opened with the new key
    push.entered("casino", "Avi", NOW, "entry-2")
    assert len(phone.got) == 1
    monkeypatch.delenv("STATS_KEY")
    push.entered("casino", "Avi", NOW, "entry-3")
    assert len(phone.got) == 1


def test_the_latest_phones_stay(phones):
    on = [phones(f"p{i}") for i in range(push.PHONES + 2)]
    assert [p["address"] for p in push.phones()] == [b.address for b in on[2:]]


def test_many_entries_in_a_row_become_one_notification(phones):
    phone = phones("a")
    for i in range(60):
        push.entered("fingler", f"bot{i}", NOW, f"entry-{i}")
    assert len(phone.got) == 21 and phone.got[-1]["tag"] == "many"


def sent(entry, **more):
    ms = int(NOW.timestamp() * 1000)
    return SimpleNamespace(**{"id": entry, "game": "casino", "kind": "player", "start": ms, "end": ms, "inside": True,
                              "drop": False, "name": "Avi", **more})


def test_an_entry_from_another_game_is_told_once(phones):
    phone = phones("a")
    entries.take([sent("entry-0001"), sent("entry-0002", kind="visitor", name=None)], NOW)
    entries.take([sent("entry-0001", end=int(NOW.timestamp() * 1000) + 300_000)], NOW + timedelta(minutes=5))
    entries.take([sent("entry-0001", inside=False)], NOW + timedelta(minutes=6))
    assert [m["tag"] for m in phone.got] == ["entry-0001"]
    entries.take([sent("entry-0003", inside=False, name="Dana")], NOW + timedelta(minutes=59))  # came and went meanwhile
    entries.take([sent("entry-0004")], NOW + timedelta(minutes=61))  # no news any more
    assert [m["tag"] for m in phone.got] == ["entry-0001", "entry-0003"]
    assert db.one("SELECT COUNT(*) AS n FROM entries")["n"] == 4


def test_a_name_is_kept_in_the_history_alone(phones):
    phones("a")
    entries.take([sent("entry-0001", name="Someone\n Special")], NOW)
    assert [e["name"] for e in entries.page(NOW, "player")["entries"]] == ["Someone Special"]
    for table in ("phones", "housekeeping"):
        assert "Special" not in str([tuple(dict(r).values()) for r in db.rows(f"SELECT * FROM {table}")])


def test_trouble_with_notifications_never_loses_an_entry(phones, monkeypatch):
    phones("a")
    monkeypatch.setattr(push, "deliver", lambda *_: 1 / 0)
    entries.take([sent("entry-0001")], NOW)
    monkeypatch.setattr(push, "entered", lambda *_: 1 / 0)
    entries.take([sent("entry-0002")], NOW)
    assert db.one("SELECT COUNT(*) AS n FROM entries")["n"] == 2


def test_while_the_app_takes_them_browsers_get_nothing(phones):
    browser, app = phones("a"), phones("the-app")
    assert not push.in_app() and len(push.phones()) == 2  # turned on in the app, but nothing has arrived there yet
    push.add(**app.keys, app=True)
    push.entered("casino", "Avi", NOW, "entry-1")
    assert push.in_app() and (len(browser.got), len(app.got)) == (0, 1)
    push.add(**browser.keys)  # its page was opened again
    app.answers = [503] * len(push.TRIES)  # a trouble on the way is no reason to go back to the browser
    push.entered("casino", "Dana", NOW, "entry-2")
    assert (len(browser.got), len(app.got)) == (0, 1)
    app.answers = [410]  # the app was taken off the phone: this very entry shows in the browser
    push.entered("casino", "Gil", NOW, "entry-3")
    assert not push.in_app() and [m["tag"] for m in browser.got] == ["entry-3"] and len(push.phones()) == 1
    push.add(**app.keys, app=True)
    push.remove(app.address)  # turned off in the app
    push.entered("casino", "Noa", NOW, "entry-4")
    assert len(browser.got) == 2


def test_a_thread_of_its_own_sends_them(phones, monkeypatch):
    phone = phones("a")
    monkeypatch.undo()  # the real tell(), and with it the real deliver(): so give it this phone's again
    monkeypatch.setenv("STATS_KEY", "test-owner-key")
    monkeypatch.setattr(push, "deliver", lambda address, body, headers: time.sleep(.2) or phone.take(body, headers))
    began = time.monotonic()
    push.entered("casino", "Avi", NOW, "entry-1")
    push.entered("casino", "Dana", NOW, "entry-2")
    assert time.monotonic() - began < .15  # the game doesn't wait
    while len(phone.got) < 2 and time.monotonic() - began < 5:
        time.sleep(.01)
    assert [m["tag"] for m in phone.got] == ["entry-1", "entry-2"]
