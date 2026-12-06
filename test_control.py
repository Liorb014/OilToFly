"""The control app (k8s/control/control.py): what it calls a problem, what auto mode does about it, and who may use it.
No Kubernetes needed: the tests give it made-up pods and check what it makes of them."""
import http.client
import importlib.util
import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("control", Path(__file__).parent / "k8s" / "control" / "control.py")
control = importlib.util.module_from_spec(spec)
spec.loader.exec_module(control)

CONFIG = {"password": "abcd-efgh-jkmn", "secret": "ab" * 32, "auto": True, "resume_replicas": 2}


@pytest.fixture(autouse=True)
def no_side_effects(monkeypatch):
    """Never touch the real settings file or a real cluster."""
    monkeypatch.setattr(control, "save_config", lambda config: None)
    monkeypatch.setattr(control, "kubectl", lambda *args, **kw: (1, "", "no cluster in tests"))


@pytest.fixture
def watcher():
    w = control.Watcher(dict(CONFIG))
    w.first = False
    return w


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def game(**kw):
    return {"exists": True, "replicas": 2, "ready": 2, "updated": 2, "available": 2, "revision": 5, "image": "oiltofly:x",
            "stuck": False, "can_roll_back": True, "current_hash": "new", "previous_hash": "old", "rolling": False,
            "answering": True, **kw}


def pod(name, **kw):
    return {"name": name, "uid": name, "role": "game", "container": "app", "status": "Running", "ready": True,
            "restarts": 0, "age": 100, "not_ready_for": 0, "image": "oiltofly:x", "stopping": False, "version": None,
            "unschedulable": None, "last_crash": None, **kw}


DB = {"exists": True, "replicas": 1, "ready": 1}
DB_POD = pod("db-0", role="database", container="postgres")


# ---------------- reading a crash

def test_why_finds_the_real_cause_not_the_web_servers_goodbye():
    lines = """psycopg_pool.PoolTimeout: couldn't get a connection after 10.00 sec
[2026-12-06 01:06:29 +0000] [14] [INFO] Worker exiting (pid: 14)
error connecting in 'pool-1': failed to resolve host 'nowhere': [Errno -3] Temporary failure in name resolution
[2026-12-06 01:06:30 +0000] [1] [ERROR] Worker (pid:12) exited with code 3.
[2026-12-06 01:06:30 +0000] [1] [ERROR] Shutting down: Master
[2026-12-06 01:06:30 +0000] [1] [ERROR] Reason: Worker failed to boot.""".splitlines()
    assert "failed to resolve host 'nowhere'" in control.why(lines)
    assert control.why(["Traceback (most recent call last):", '  File "/app/x.py", line 1', "KeyError: 'x'"]) == "KeyError: 'x'"
    assert control.why(["[2026-12-06 01:06:30 +0000] [1] [INFO] Booting worker with pid: 11"]) is None


@pytest.mark.parametrize("reason, code, words", [
    ("Unknown", 255, "stopped when Docker Desktop or Kubernetes restarted"),
    ("OOMKilled", 137, "ran out of memory"),
    ("Error", 137, "was killed (out of memory, or stopped from outside)"),
    ("Error", 3, "the game server could not start"),
    ("Error", 1, "failed (exit code 1)"),
])
def test_crash_words(reason, code, words):
    assert control.crash_words(reason, code) == words


def test_not_ready_counts_from_the_last_start_not_from_before_a_restart(watcher):
    """After Docker Desktop restarts, pods say "not ready since an hour ago": they aren't stuck, they're starting."""
    now = time.time()
    raw = {"metadata": {"name": "oiltofly-a-1", "uid": "u1", "creationTimestamp": iso(now - 7200),
                        "labels": {"app": "oiltofly", "pod-template-hash": "a"}},
           "spec": {"containers": [{"name": "app"}]},
           "status": {"startTime": iso(now - 7200),
                      "conditions": [{"type": "Ready", "status": "False", "lastTransitionTime": iso(now - 3600)}],
                      "initContainerStatuses": [{"name": "wait-for-db", "ready": False,
                                                 "state": {"running": {"startedAt": iso(now - 10)}}}],
                      "containerStatuses": [{"name": "app", "ready": False, "restartCount": 1,
                                             "state": {"waiting": {"reason": "PodInitializing"}},
                                             "lastState": {"terminated": {"reason": "Unknown", "exitCode": 255,
                                                                          "finishedAt": iso(now - 20)}}}]}}
    p = watcher.pod_info(raw, now, {"rolling": False})
    assert p["status"] == "Waiting for the database"
    assert 9 <= p["not_ready_for"] <= 12
    assert p["last_crash"]["words"] == "stopped when Docker Desktop or Kubernetes restarted"
    watcher.back_at = now - 5  # Kubernetes itself answered again only 5 s ago
    assert watcher.pod_info(raw, now, {"rolling": False})["not_ready_for"] <= 6


def test_a_crash_is_noted_once_with_its_lines_and_a_kubernetes_restart_is_not_a_crash(watcher):
    now = time.time()
    crashed = pod("g1", restarts=1, last_crash={"id": "c1", "reason": "Error", "code": 3, "words": "x", "ago": 5000})
    watcher.notice_crashes([crashed], now)  # first sight, long ago: not news
    assert not watcher.activity
    crashed["last_crash"] = {"id": "c2", "reason": "Error", "code": 3, "words": "the game server could not start", "ago": 1}
    watcher.notice_crashes([crashed], now)
    watcher.notice_crashes([crashed], now + 2)  # the same crash, seen again
    assert [a["kind"] for a in watcher.activity] == ["crash"]
    assert "the game server could not start" in watcher.activity[0]["text"]
    assert watcher.crashed_lately("g1", now) == 1
    crashed["last_crash"] = {"id": "c3", "reason": "Unknown", "code": 255, "words": "", "ago": 1}
    watcher.notice_crashes([crashed], now + 4)
    assert watcher.activity[0]["kind"] == "info" and "restarted along with Kubernetes" in watcher.activity[0]["text"]


# ---------------- what counts as a problem, and its fix

def test_a_new_version_that_crashes_is_rolled_back(watcher):
    found = watcher.diagnose(game(rolling=True), DB, [pod("g-old"), pod("g-new", status="CrashLoopBackOff", ready=False,
                                                                       version="new", restarts=2), DB_POD], time.time())
    assert found["bad-version"]["fix"] == {"action": "rollback"}


def test_a_crash_on_the_running_version_restarts_that_pod(watcher):
    found = watcher.diagnose(game(), DB, [pod("g1", status="CrashLoopBackOff", ready=False, restarts=1), DB_POD], time.time())
    assert found["crash:g1"]["fix"] == {"action": "restart_pod", "target": "g1"}
    assert found["crash:g1"]["title"].endswith("crashed")
    found = watcher.diagnose(game(), DB, [pod("g1", status="CrashLoopBackOff", ready=False, restarts=4), DB_POD], time.time())
    assert found["crash:g1"]["title"].endswith("keeps crashing")


def test_when_the_database_is_down_the_fix_is_the_database(watcher):
    db_pod = dict(DB_POD, ready=False, status="CrashLoopBackOff")
    found = watcher.diagnose(game(), dict(DB, ready=0), [pod("g1", status="CrashLoopBackOff", ready=False), db_pod],
                             time.time())
    assert found["db-down"]["fix"] == {"action": "restart_db"}
    assert found["crash:g1"]["fix"] == {"action": "restart_db"}
    found = watcher.diagnose(game(), dict(DB, replicas=0, ready=0), [pod("g1", ready=False, not_ready_for=50)], time.time())
    assert found["db-off"]["fix"] == {"action": "start_db"}


def test_starting_pods_are_not_stuck_and_dont_get_restarted(watcher):
    now = time.time()
    watcher.problems = {"not-answering": {"since": now - 600, "level": "warn"}}  # not answering for long...
    found = watcher.diagnose(game(answering=False, ready=0), DB, [pod("g1", ready=False, not_ready_for=20), DB_POD], now)
    assert set(found) == {"not-answering"} and found["not-answering"]["level"] == "warn"  # ...but its pods are starting
    found = watcher.diagnose(game(answering=False, ready=0), DB, [pod("g1", ready=False, not_ready_for=60), DB_POD], now)
    assert found["not-ready:g1"]["fix"] == {"action": "restart_pod", "target": "g1"}
    assert "not-answering" not in found  # the stuck pod's fix explains it


def test_not_answering_for_no_visible_reason_restarts_the_game(watcher):
    now = time.time()
    found = watcher.diagnose(game(answering=False), DB, [pod("g1"), DB_POD], now)
    assert found["not-answering"]["level"] == "warn"  # give it a moment first
    watcher.problems = {"not-answering": {"since": now - 31, "level": "warn"}}
    found = watcher.diagnose(game(answering=False), DB, [pod("g1"), DB_POD], now)
    assert found["not-answering"]["fix"] == {"action": "restart_game"}


def test_nothing_is_solved_while_kubernetes_is_down(watcher):
    t = time.time()
    watcher.settle({"kube-down": {"level": "bad", "title": "Kubernetes isn't answering", "detail": ""}}, t, reachable=False)
    watcher.settle({"docker-off": {"level": "bad", "title": "Docker Desktop isn't running", "detail": ""}}, t + 20,
                   reachable=False)
    assert not [a for a in watcher.activity if a["kind"] == "fixed"]  # one problem only turned into another
    watcher.settle({}, t + 60)
    assert {a["text"] for a in watcher.activity if a["kind"] == "fixed"} == {
        "Solved: Kubernetes isn't answering", "Solved: Docker Desktop isn't running"}


def test_a_problem_that_flickers_keeps_its_start_and_is_said_once(watcher):
    t = time.time()
    crash = {"level": "bad", "title": "Game pod g1 crashed", "detail": "", "fix": {"action": "restart_pod", "target": "g1"}}
    watcher.settle({"crash:g1": dict(crash)}, t)
    watcher.settle({}, t + 5)  # the pod runs for a moment...
    watcher.settle({"crash:g1": dict(crash)}, t + 10)  # ...and crashes again
    assert watcher.problems["crash:g1"]["since"] == t
    assert [a["kind"] for a in watcher.activity] == ["problem"]


# ---------------- auto mode

@pytest.fixture
def acted(watcher, monkeypatch):
    calls, done = [], threading.Event()

    def act(fix, by="you", reason=None):
        calls.append((fix["action"], by))
        done.set()
    monkeypatch.setattr(watcher, "act", act)
    return calls, done


def problem(fix, since, **kw):
    return {"level": "bad", "title": "t", "fix": fix, "restart": None, "auto": True, "since": since, **kw}


def test_auto_mode_waits_then_fixes_and_leaves_time_for_it_to_work(watcher, acted):
    calls, done = acted
    now = time.time()
    watcher.problems = {"db-off": problem({"action": "start_db"}, now - 5)}
    watcher.heal(now)
    assert not calls  # Kubernetes often fixes things itself: wait SETTLE first
    watcher.problems["db-off"]["since"] = now - control.SETTLE
    watcher.heal(now)
    assert done.wait(5) and calls == [("start_db", "auto")]
    watcher.heal(now + 1)
    time.sleep(0.1)
    assert len(calls) == 1  # not again before AUTO_GAP


def test_auto_mode_stops_after_its_tries_and_asks_you(watcher, acted):
    calls, _ = acted
    now = time.time()
    watcher.problems = {"crash:g1": problem({"action": "restart_pod", "target": "g1"}, now - 300)}
    watcher.fixes["crash:g1"] = [now - 600, now - 300, now - 100]
    watcher.heal(now)
    time.sleep(0.1)
    assert not calls and "crash:g1" in watcher.gave_up
    assert watcher.activity[0]["kind"] == "gave-up"


def test_auto_mode_never_rolls_back_into_the_version_it_left(watcher, acted):
    calls, done = acted
    now = time.time()
    watcher.problems = {"bad-version": problem({"action": "rollback"}, now - 60)}
    watcher.view = {"game": game(current_hash="c", previous_hash="b")}
    watcher.left = ("b", now - 120)  # it rolled back from "b" two minutes ago: "undo" now would bring "b" back
    watcher.heal(now)
    time.sleep(0.1)
    assert not calls and "Auto mode won't roll back again" in watcher.activity[0]["text"]
    watcher.gave_up.clear()
    watcher.view = {"game": game(current_hash="d", previous_hash="c")}  # a new bad deploy: rolling back is right
    watcher.heal(now)
    assert done.wait(5) and calls == [("rollback", "auto")]
    assert watcher.left[0] == "d"


def test_roll_back_names_the_version_it_goes_to(watcher):
    def replica_set(revision, label, image):
        return {"metadata": {"annotations": {"deployment.kubernetes.io/revision": str(revision)},
                             "labels": {"pod-template-hash": label}},
                "spec": {"template": {"spec": {"containers": [{"name": "app", "image": image}]}}}}
    dep = {"metadata": {"annotations": {"deployment.kubernetes.io/revision": "9"}},
           "spec": {"replicas": 2, "template": {"spec": {"containers": [{"name": "app", "image": "oiltofly:c"}]}}},
           "status": {"readyReplicas": 2, "updatedReplicas": 2, "availableReplicas": 2, "replicas": 2}}
    sets = [replica_set(3, "a", "oiltofly:a"), replica_set(9, "c", "oiltofly:c"), replica_set(7, "b", "oiltofly:b")]
    g = watcher.game_info(dep, sets)
    # "kubectl rollout undo" goes to the highest version below the running one, not the oldest kept
    assert (g["revision"], g["current_hash"], g["image"]) == (9, "c", "oiltofly:c")
    assert (g["previous_revision"], g["previous_hash"], g["previous_image"]) == (7, "b", "oiltofly:b")
    assert g["can_roll_back"] and not g["previous_left"] and not g["rolling"]
    watcher.left = ("b", time.time())  # auto mode rolled back from "b": the page warns before bringing it back
    assert watcher.game_info(dep, sets)["previous_left"]
    only = watcher.game_info(dep, [replica_set(9, "c", "oiltofly:c")])
    assert not only["can_roll_back"] and only["previous_revision"] is None and only["previous_image"] is None
    assert not only["previous_left"]


def test_auto_mode_leaves_alone_what_it_must_not_do(watcher, acted):
    calls, _ = acted
    now = time.time()
    watcher.problems = {"not-deployed": problem({"action": "deploy"}, now - 600, auto=False)}
    watcher.heal(now)
    watcher.config["auto"] = False
    watcher.problems = {"db-off": problem({"action": "start_db"}, now - 600)}
    watcher.heal(now)
    time.sleep(0.1)
    assert not calls


def test_actions_are_checked_before_anything_runs(watcher):
    watcher.view = {"pods": [pod("g1")], "game": game()}
    assert watcher.act({"action": "rm -rf"}) == (False, "Unknown action")
    assert watcher.act({"action": "restart_pod", "target": "kube-system/x"}) == (False, "No such pod")
    assert watcher.act({"action": "restart_pod", "target": "g2"}) == (False, "No such pod")
    assert watcher.act({"action": "scale", "value": 99}) == (False, "Choose 0 to 6 pods")
    assert watcher.act({"action": "scale", "value": "many"}) == (False, "Say how many pods")


# ---------------- signing in from the phone

def test_sign_in_ticket_and_lockout():
    auth = control.Auth(dict(CONFIG))
    assert auth.valid(auth.ticket())
    expires, sign = auth.ticket().split(".")
    assert not auth.valid(f"{int(expires) + 1}.{sign}")  # can't stretch its life
    assert not auth.valid(auth.ticket(days=-1)) and not auth.valid("") and not auth.valid("x.y")
    for _ in range(5):
        assert auth.try_password("10.0.0.5", "wrong") == (False, "Wrong password")
    assert auth.try_password("10.0.0.5", CONFIG["password"])[0] is False  # locked out, even with the right one
    assert auth.try_password("10.0.0.6", " ABCD-efgh-jkmn ") == (True, "Signed in")  # another device; case and spaces
    for i in range(25):
        auth.try_password(f"10.0.1.{i}", "wrong")
    assert auth.try_password("10.0.0.7", CONFIG["password"])[0] is False  # 30 wrong in an hour: everyone waits


@pytest.fixture
def server(watcher):
    s = control.Server(("127.0.0.1", 0), control.Handler)
    s.watcher, s.auth, s.phone_url = watcher, control.Auth(watcher.config), "http://192.168.1.50:8090"
    s.hosts = {"127.0.0.1", "localhost", "::1", "192.168.1.50"}
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield s
    s.shutdown()
    s.server_close()


def call(server, method, path, host=None, body=None, **headers):
    port = server.server_address[1]
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request(method, path, body=json.dumps(body) if body is not None else None,
              headers={"Host": f"{host or '127.0.0.1'}:{port}", **headers})
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, r.getheader("Set-Cookie"), data


def test_this_computer_needs_no_password_but_the_phone_does(server):
    status, _, data = call(server, "GET", "/api/state")
    assert status == 200 and json.loads(data)["password"] == CONFIG["password"]
    assert call(server, "GET", "/api/state", host="192.168.1.50")[0] == 401
    assert call(server, "GET", "/", host="192.168.1.50")[0] == 200  # the page itself, to show the sign-in
    status, cookie, _ = call(server, "POST", "/api/login", host="192.168.1.50", body={"password": CONFIG["password"]},
                             **{"X-Control": "1"})
    assert status == 200 and "HttpOnly" in cookie and "SameSite=Strict" in cookie
    status, _, data = call(server, "GET", "/api/state", host="192.168.1.50", Cookie=cookie.split(";")[0])
    assert status == 200 and json.loads(data)["password"] is None  # the phone never gets to see the password


def test_other_web_pages_cant_send_commands(server):
    assert call(server, "POST", "/api/action", body={"action": "recheck"})[0] == 403  # no X-Control header
    assert call(server, "POST", "/api/action", body={"action": "recheck"},
                **{"X-Control": "1", "Origin": "http://evil.example"})[0] == 403
    assert call(server, "GET", "/api/state", host="evil.example")[0] == 403  # a made-up name pointed at this computer
    assert call(server, "POST", "/api/action", body=[1], **{"X-Control": "1"})[0] == 400
    status, _, data = call(server, "POST", "/api/action", body={"action": "recheck"}, **{"X-Control": "1"})
    assert status == 200 and json.loads(data)["ok"]
