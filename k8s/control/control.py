"""OilToFly control: watches the game's pods in Docker Desktop's Kubernetes live, shows what crashed and why, and lets
you restart, roll back or fix things from this computer or your phone. Auto mode fixes common problems by itself.

  powershell -ExecutionPolicy Bypass -File k8s\\control.ps1               this computer and your phone at home
  powershell -ExecutionPolicy Bypass -File k8s\\control.ps1 -LocalOnly    this computer only

It runs on your computer, outside Kubernetes, so it keeps working when the cluster is in trouble. It needs only
Python (any 3.9 or newer, standard library only) and kubectl, which comes with Docker Desktop.

On this computer the page opens without a password. From the phone it asks for the password printed at start (kept
in your user folder, file .oiltofly-control.json; --new-password makes a new one and signs every phone out).
"""
import argparse
import hashlib
import hmac
import http.server
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser
from collections import defaultdict, deque
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
CONTEXT, NAMESPACE = "docker-desktop", "oiltofly"
KUBE = ["kubectl", "--context", CONTEXT, "-n", NAMESPACE]
GAME_URL = "http://127.0.0.1:8080/readyz"
CONFIG = Path.home() / ".oiltofly-control.json"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # no console windows flashing up on Windows
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # the game on this computer, never via a proxy
DOCKER_DESKTOP = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Docker" / "Docker" / "Docker Desktop.exe"

EVERY = 2               # seconds between checks
MEASURE_EVERY = 10      # seconds between CPU and memory readings (and Kubernetes warnings)
SETTLE = 20             # a problem must last this long before auto mode acts: Kubernetes often fixes it first
AUTO_GAP = 40           # seconds between two automatic fixes, so each one can take effect
AUTO_TRIES = 3          # automatic fixes per problem within AUTO_WINDOW; then auto mode stops and asks you
AUTO_WINDOW = 15 * 60
NOT_READY_AFTER = 45    # seconds a running pod may stay not ready before it counts as a problem
NOT_ANSWERING_AFTER = 30
GRACE = 15              # a problem must stay away this long to count as solved: a crashing pod runs for a moment
DOCKER_STARTING = 240   # after Docker Desktop starts, Kubernetes may take this long to answer
CRASH_STATES = {"CrashLoopBackOff", "Error", "RunContainerError", "CreateContainerError",
                "CreateContainerConfigError", "StartError", "OOMKilled"}
IMAGE_STATES = {"ErrImagePull", "ImagePullBackOff", "InvalidImageName", "ErrImageNeverPull"}
POD_NAME = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")


# ---------------- small helpers

def kubectl(*args, timeout=30):
    try:
        p = subprocess.run(KUBE + list(args), capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout, creationflags=NO_WINDOW)
    except FileNotFoundError:
        return 127, "", "kubectl was not found. It comes with Docker Desktop: is Docker Desktop installed?"
    except subprocess.TimeoutExpired:
        return 124, "", "kubectl took too long to answer"
    return p.returncode, p.stdout, p.stderr.strip()


def k8s_time(text):
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def crash_words(reason, code):
    """A crash in plain words."""
    if reason == "Unknown":  # what Kubernetes says about the pods that ran when it stopped itself
        return "stopped when Docker Desktop or Kubernetes restarted"
    if reason == "OOMKilled":
        return "ran out of memory"
    if code == 137:
        return "was killed (out of memory, or stopped from outside)"
    if code == 143:
        return "was asked to stop"
    if code == 3:
        return "the game server could not start"
    if code == 0:
        return "ended"
    if code is None:
        return reason or "stopped"
    return f"failed (exit code {code})"


def first_up(text):
    return text[:1].upper() + text[1:]


# The web server's own lines about its workers stopping: true, but they never say why.
GUNICORN = re.compile(r"\[\d+\] \[(ERROR|INFO|WARNING|CRITICAL)\] (Worker|Shutting down|Reason|Booting|Listening|Using worker"
                      r"|Handling signal|Starting gunicorn)")
TROUBLE = re.compile(r"Error|Exception|Timeout|FATAL|PANIC|error|[Ff]ailed|[Rr]efused|[Dd]enied|[Cc]an'?not|[Cc]ould ?n[o']t|"
                     r"[Kk]illed")


def why(lines):
    """The line in a crashed program's last output that best says why: the last error that isn't a traceback's
    "File ..." line or the web server saying a worker stopped."""
    for line in reversed(lines):
        text = line.strip()
        if text and not text.startswith(("File \"", "^", "~")) and not GUNICORN.search(text) and TROUBLE.search(text):
            return text[:300]
    return None


def docker_desktop_running():
    """True or False on Windows; None when it can't tell."""
    if os.name != "nt":
        return None
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Docker Desktop.exe", "/NH", "/FO", "CSV"], capture_output=True,
                             text=True, errors="replace", timeout=10, creationflags=NO_WINDOW).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    return "Docker Desktop.exe" in out


def lan_address():
    """This computer's address on the home network (no packet is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return None


def load_config(new_password=False):
    try:
        config = json.loads(CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        config = {}
    if new_password or "password" not in config:
        alphabet = "abcdefghjkmnpqrstuvwxyz23456789"  # nothing that looks alike (no l/1, o/0)
        config["password"] = "-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(3))
        config["secret"] = secrets.token_hex(32)  # signs the phone's sign-in; a new one signs every phone out
    config.setdefault("auto", False)
    config.setdefault("resume_replicas", 2)
    save_config(config)
    return config


def save_config(config):
    try:
        CONFIG.write_text(json.dumps(config, indent=1), encoding="utf-8")
    except OSError as error:
        print(f"Could not save {CONFIG}: {error}", file=sys.stderr)


# ---------------- watching

class Watcher:
    def __init__(self, config):
        self.config = config
        self.lock = threading.RLock()     # guards everything below
        self.acting = threading.Lock()    # one action at a time, yours or auto mode's
        self.wake = threading.Event()
        self.view = {"reachable": None, "checked": None}
        self.problems = {}                # key -> problem, with "since"
        self.activity = deque(maxlen=300)
        self.last_stops = {}              # pod uid -> its container's last stop, as seen
        self.crashes = {}                 # pod name -> the last crash: when, what, its last log lines
        self.crash_times = defaultdict(deque)  # pod name -> when it crashed lately
        self.fading = {}                  # problems just gone, which may come back (see GRACE)
        self.fixes = defaultdict(list)    # problem key -> times auto mode fixed it
        self.gave_up = set()
        self.busy = None                  # the action running now, in words
        self.last_auto = 0.0
        self.left = (None, 0.0)           # the version auto mode last rolled back from, and when
        self.usage, self.cpu_seen, self.measured = {}, {}, 0.0
        self.events = []
        self.first = True
        self.docker_running = None        # whether Docker Desktop ran when Kubernetes was last down
        self.docker_started = 0.0         # when Docker Desktop was seen starting
        self.back_at = 0.0                # when Kubernetes answered again after being down

    # ---- the loop

    def run(self):
        while True:
            try:
                self.check()
            except Exception as error:  # noqa: BLE001 - keep watching whatever happens
                self.note("error", f"The watcher hit a problem: {type(error).__name__}: {error}")
            self.wake.wait(EVERY)
            self.wake.clear()

    def note(self, kind, text, detail=None):
        with self.lock:
            self.activity.appendleft({"at": time.time(), "kind": kind, "text": text, "detail": detail})

    def check(self):
        now = time.time()
        code, out, err = kubectl("get", "pods,deployments,statefulsets,replicasets", "-o", "json", timeout=20)
        if code != 0:
            said = ((err or "").strip().splitlines() or ["kubectl failed"])[-1][:200]  # the last line says it best
            running = docker_desktop_running()
            if running and self.docker_running is False:  # it just started: by you, by auto mode or by itself
                self.docker_started = max(self.docker_started, now)
            self.docker_running = running
            if running is False and DOCKER_DESKTOP.exists():
                found = {"docker-off": {
                    "level": "bad", "title": "Docker Desktop isn't running",
                    "detail": "Kubernetes runs inside Docker Desktop, so the game is down. Starting Docker Desktop brings "
                              "it all back by itself in a minute or two: the game, the database and every saved game.",
                    "fix": {"action": "start_docker"}, "restart": None}}
            elif running and now - self.docker_started < DOCKER_STARTING:
                found = {"docker-starting": {
                    "level": "warn", "title": "Docker Desktop is starting",
                    "detail": "Kubernetes, the game and the database come back by themselves, usually within a minute or "
                              "two.", "fix": None, "restart": None, "auto": False}}
            else:
                found = {"kube-down": {
                    "level": "bad", "title": "Kubernetes isn't answering",
                    "detail": ("Docker Desktop is running: if it's still starting, give it a minute or two. If not, check "
                               "that Kubernetes is switched on in Docker Desktop (Settings > Kubernetes). " if running else
                               "Is Docker Desktop running, with Kubernetes switched on (Settings > Kubernetes)? ")
                              + f"kubectl said: {said}", "fix": None, "restart": None}}
            self.settle(found, now, reachable=False)
            with self.lock:
                self.view = {"reachable": False, "error": said, "checked": now}
            self.heal(now)
            return
        if self.view.get("reachable") is False:
            self.back_at = now  # every pod starts again now: give them time before calling them stuck
        items = json.loads(out).get("items", [])
        pods_raw = [i for i in items if i["kind"] == "Pod"]
        dep = next((i for i in items if i["kind"] == "Deployment" and i["metadata"]["name"] == "oiltofly"), None)
        sts = next((i for i in items if i["kind"] == "StatefulSet" and i["metadata"]["name"] == "db"), None)
        sets = [i for i in items if i["kind"] == "ReplicaSet"
                and any(o.get("name") == "oiltofly" for o in i["metadata"].get("ownerReferences", []))]

        game = self.game_info(dep, sets)
        pods = [self.pod_info(p, now, game) for p in pods_raw]
        pods.sort(key=lambda p: (p["role"] != "game", p["name"]))
        self.notice_crashes(pods, now)
        if now - self.measured >= MEASURE_EVERY:
            self.measure(pods, now)
            self.events = self.warnings(now)
            self.measured = now
        game.update(self.ask_game())
        db = {"exists": sts is not None, "replicas": (sts or {}).get("spec", {}).get("replicas", 0),
              "ready": (sts or {}).get("status", {}).get("readyReplicas", 0) or 0}
        with self.lock:
            for p in pods:
                p["usage"] = self.usage.get(p["name"])
                p["crash"] = self.crashes.get(p["name"])
            self.view = {"reachable": True, "checked": now, "game": game, "db": db, "pods": pods,
                         "events": self.events}
        self.settle(self.diagnose(game, db, pods, now), now)
        self.first = False
        self.heal(now)

    # ---- what is there

    def game_info(self, dep, sets):
        if not dep:
            return {"exists": False}
        spec, status = dep.get("spec", {}), dep.get("status", {})
        revision = int(dep["metadata"].get("annotations", {}).get("deployment.kubernetes.io/revision", 0) or 0)
        rev = lambda s: int(s["metadata"].get("annotations", {}).get("deployment.kubernetes.io/revision", -1))  # noqa: E731
        label = lambda s: (s or {}).get("metadata", {}).get("labels", {}).get("pod-template-hash")  # noqa: E731
        # a Deployment and its ReplicaSets keep the pod template in the same place
        image_of = lambda o: (o.get("spec", {}).get("template", {}).get("spec", {})  # noqa: E731
                              .get("containers") or [{}])[0].get("image", "")
        current = next((s for s in sets if rev(s) == revision), None)
        older = [s for s in sets if s is not current]
        previous = max((s for s in sets if rev(s) < revision), key=rev, default=None)  # where "rollout undo" goes
        stuck = any(c.get("type") == "Progressing" and c.get("reason") == "ProgressDeadlineExceeded"
                    for c in status.get("conditions", []))
        return {"exists": True, "replicas": spec.get("replicas", 0), "ready": status.get("readyReplicas", 0) or 0,
                "updated": status.get("updatedReplicas", 0) or 0, "available": status.get("availableReplicas", 0) or 0,
                "revision": revision, "image": image_of(dep), "stuck": stuck, "can_roll_back": bool(older),
                "current_hash": label(current), "previous_hash": label(previous),
                "previous_revision": rev(previous) if previous else None,
                "previous_image": image_of(previous) if previous else None,
                # auto mode rolled back from it because it didn't start: rolling back would bring that version back
                "previous_left": bool(self.left[0]) and label(previous) == self.left[0],
                "rolling": (status.get("updatedReplicas", 0) or 0) < spec.get("replicas", 0)
                or (status.get("replicas", 0) or 0) > spec.get("replicas", 0)}

    def pod_info(self, pod, now, game):
        meta, status = pod["metadata"], pod.get("status", {})
        labels = meta.get("labels", {})
        role = "database" if labels.get("app") == "oiltofly-db" else "game"
        container = (pod.get("spec", {}).get("containers") or [{}])[0].get("name", "")
        cs = next((c for c in status.get("containerStatuses") or [] if c.get("name") == container), {})
        state = cs.get("state", {})
        if meta.get("deletionTimestamp"):
            words = "Stopping"
        elif "waiting" in state:
            words = state["waiting"].get("reason") or "Waiting"
        elif "terminated" in state:
            words = state["terminated"].get("reason") or "Stopped"
        elif "running" in state:
            words = "Running"
        else:
            words = status.get("phase") or "Unknown"
        for init in status.get("initContainerStatuses") or []:
            if not init.get("ready"):
                waiting = init.get("state", {}).get("waiting", {}).get("reason")
                if waiting in CRASH_STATES | IMAGE_STATES:
                    words = waiting
                elif init.get("name") == "wait-for-db":
                    words = "Waiting for the database"
                else:
                    words = f"Starting ({init.get('name')})"
                break
        conditions = {c.get("type"): c for c in status.get("conditions", [])}
        ready_cond = conditions.get("Ready", {})
        ready = ready_cond.get("status") == "True"
        scheduled = conditions.get("PodScheduled", {})
        last = cs.get("lastState", {}).get("terminated")
        started = k8s_time(status.get("startTime")) or k8s_time(meta.get("creationTimestamp"))
        latest = [k8s_time(c.get("state", {}).get(k, {}).get("startedAt"))
                  for c in (status.get("initContainerStatuses") or []) + (status.get("containerStatuses") or [])
                  for k in ("running", "terminated")]
        unready_since = max([t for t in latest if t] + [k8s_time(ready_cond.get("lastTransitionTime")) or 0,
                                                       k8s_time(meta.get("creationTimestamp")) or 0, self.back_at])
        hash_ = labels.get("pod-template-hash")
        return {
            "name": meta["name"], "uid": meta.get("uid"), "role": role, "container": container, "status": words,
            "ready": ready, "restarts": int(cs.get("restartCount", 0) or 0), "age": now - started if started else None,
            "not_ready_for": max(now - unready_since, 0) if not ready and unready_since else 0,
            "image": cs.get("image") or "", "stopping": bool(meta.get("deletionTimestamp")),
            "version": None if role != "game" or not game.get("rolling") or not hash_
            else ("new" if hash_ == game.get("current_hash") else "old"),
            "unschedulable": scheduled.get("message") if scheduled.get("reason") == "Unschedulable" else None,
            "last_crash": {"id": (last.get("containerID") or "") + (last.get("finishedAt") or ""),
                           "reason": last.get("reason"), "code": last.get("exitCode"),
                           "words": crash_words(last.get("reason"), last.get("exitCode")),
                           "ago": now - (k8s_time(last.get("finishedAt")) or now)} if last else None,
        }

    def notice_crashes(self, pods, now):
        """A pod whose container just stopped crashed: say so at once, with the last lines it printed. (Kubernetes
        counts the restart only once the container runs again, which can be minutes later.)"""
        seen = {}
        for p in pods:
            seen[p["uid"]] = mark = (p["last_crash"] or {}).get("id")
            earlier = p["uid"] not in self.last_stops  # first sight: a crash from before this app was watching
            if not mark or (not earlier and self.last_stops[p["uid"]] == mark):
                continue
            if earlier and p["last_crash"]["ago"] >= 3600:
                continue
            if (p["last_crash"] or {}).get("reason") == "Unknown":
                if not earlier:
                    self.note("info", f"{p['role'].capitalize()} pod {p['name']} restarted along with Kubernetes")
                continue
            code, out, _ = kubectl("logs", p["name"], "-c", p["container"], "--previous", "--tail=40", timeout=15)
            lines = out.splitlines() if code == 0 else []
            last = p["last_crash"] or {}
            what = f"{p['role'].capitalize()} pod {p['name']} crashed: {last.get('words') or p['status']}"
            if earlier:
                what += f" ({round(last.get('ago', 0) / 60)} min ago)"
            cause = why(lines)
            with self.lock:
                self.crashes[p["name"]] = {"at": now, "what": what, "why": cause, "lines": lines}
                if not earlier:
                    self.crash_times[p["name"]].append(now)
            self.note("crash", what + (f". {cause}" if cause else ""), "\n".join(lines) or None)
        self.last_stops = seen

    def measure(self, pods, now):
        """CPU and memory of each running pod, read from its cgroup."""
        procs = {}
        for p in pods:
            if p["status"] == "Running" and not p["stopping"]:
                procs[p["name"]] = subprocess.Popen(
                    KUBE + ["exec", p["name"], "-c", p["container"], "--", "cat", "/sys/fs/cgroup/cpu.stat",
                            "/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory.max"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, creationflags=NO_WINDOW)
        usage = {}
        for name, proc in procs.items():
            try:
                out = proc.communicate(timeout=10)[0]
            except subprocess.TimeoutExpired:
                proc.kill()
                continue
            lines = [line.split() for line in out.splitlines() if line.strip()]
            stats = {parts[0]: parts[1] for parts in lines if len(parts) == 2}
            single = [parts[0] for parts in lines if len(parts) == 1]
            if "usage_usec" not in stats:
                continue
            used = int(stats["usage_usec"]) / 1e6
            before = self.cpu_seen.get(name)
            self.cpu_seen[name] = (used, now)
            usage[name] = {
                "cpu": (used - before[0]) / (now - before[1]) if before and now > before[1] else None,
                "memory": int(single[0]) if single and single[0].isdigit() else None,
                "limit": int(single[1]) if len(single) > 1 and single[1].isdigit() else None}
        with self.lock:
            self.usage = usage

    def warnings(self, now):
        code, out, _ = kubectl("get", "events", "--field-selector", "type=Warning", "-o", "json", timeout=15)
        if code != 0:
            return []
        found = []
        for e in json.loads(out).get("items", []):
            at = k8s_time(e.get("lastTimestamp") or e.get("eventTime") or e.get("metadata", {}).get("creationTimestamp"))
            if at and now - at < 15 * 60:
                found.append({"ago": now - at, "object": e.get("involvedObject", {}).get("name"),
                              "reason": e.get("reason"), "message": (e.get("message") or "")[:300],
                              "count": e.get("count") or 1})
        return sorted(found, key=lambda e: e["ago"])[:10]

    def ask_game(self):
        start = time.perf_counter()
        try:
            with DIRECT.open(GAME_URL, timeout=3) as r:
                return {"answering": r.status == 200, "ms": round((time.perf_counter() - start) * 1000)}
        except Exception as error:  # noqa: BLE001 - any failure means "not answering"
            return {"answering": False, "ms": None, "answer_error": str(error)[:120]}

    # ---- what is wrong, and what would fix it

    def diagnose(self, game, db, pods, now):
        found = {}
        if not game.get("exists"):
            found["not-deployed"] = {"level": "bad", "title": "OilToFly isn't deployed in Kubernetes",
                                     "detail": "Deploy builds the code in this folder and starts it.",
                                     "fix": {"action": "deploy"}, "restart": None, "auto": False}
            return found
        db_pod = next((p for p in pods if p["role"] == "database"), None)
        db_ok = bool(db_pod and db_pod["ready"])
        db_fix = {"action": "start_db"} if db["replicas"] == 0 else {"action": "restart_db"}
        if not db["exists"]:
            found["db-missing"] = {"level": "bad", "title": "The database isn't set up in Kubernetes",
                                   "detail": "Deploy sets it up again, along with the game.",
                                   "fix": {"action": "deploy"}, "restart": None, "auto": False}
        elif db["replicas"] == 0 and game["replicas"] > 0:
            found["db-off"] = {"level": "bad", "title": "The database is switched off",
                               "detail": "The game can't load or save anything. Starting it keeps all saved data.",
                               "fix": db_fix, "restart": None}
        elif db_pod and not db_ok and not db_pod["stopping"]:
            crashing = db_pod["status"] in CRASH_STATES or db_pod["not_ready_for"] > NOT_READY_AFTER
            if crashing:
                found["db-down"] = {"level": "bad", "title": "The database isn't working",
                                    "detail": f"{db_pod['name']}: {db_pod['status']}. Restarting it keeps all saved data "
                                              "(it lives on its own disk).",
                                    "fix": db_fix, "restart": {"action": "restart_db"}}

        if game["stuck"] and game["can_roll_back"]:
            found["bad-version"] = {"level": "bad", "title": "The new version doesn't start",
                                    "detail": "Kubernetes gave up waiting for it. The previous version keeps serving.",
                                    "fix": {"action": "rollback"}, "restart": {"action": "restart_game"}}
        for p in (p for p in pods if p["role"] == "game" and not p["stopping"]):
            crashing = p["status"] in CRASH_STATES or (self.crashed_lately(p["name"], now) >= 2 and not p["ready"])
            image = p["status"] in IMAGE_STATES
            if (crashing or image) and p["version"] == "new" and game["can_roll_back"]:
                cause = (self.crashes.get(p["name"]) or {}).get("why")
                found["bad-version"] = {
                    "level": "bad", "title": "The new version doesn't start",
                    "detail": f"{p['name']}: {p['status']}" + (f" ({cause})" if cause else "")
                              + ". The previous version keeps serving players until this is fixed.",
                    "fix": {"action": "rollback"}, "restart": {"action": "restart_pod", "target": p["name"]},
                    "pod": p["name"]}
            elif image:
                found[f"image:{p['name']}"] = {
                    "level": "bad", "title": f"Game pod {p['name']} can't get its program",
                    "detail": f"{p['status']}: the image {p['image'] or game['image']} is missing. Deploy again.",
                    "fix": {"action": "rollback"} if game["can_roll_back"] else {"action": "deploy"},
                    "restart": None, "auto": game["can_roll_back"], "pod": p["name"]}
            elif crashing:
                cause = (self.crashes.get(p["name"]) or {}).get("why")
                needs_db = not db_ok
                again = self.crashed_lately(p["name"], now) >= 2 or (p["status"] == "CrashLoopBackOff" and p["restarts"] >= 3)
                found[f"crash:{p['name']}"] = {
                    "level": "bad", "title": f"Game pod {p['name']} {'keeps crashing' if again else 'crashed'}",
                    "detail": first_up((p["last_crash"] or {}).get("words") or p["status"])
                              + (f": {cause}" if cause else "") + (". The database isn't ready, which is the likely cause."
                                                                    if needs_db else ""),
                    "fix": db_fix if needs_db else {"action": "restart_pod", "target": p["name"]},
                    "restart": {"action": "restart_pod", "target": p["name"]}, "pod": p["name"]}
            elif not p["ready"] and p["not_ready_for"] > NOT_READY_AFTER and not p["unschedulable"]:
                found[f"not-ready:{p['name']}"] = {
                    "level": "bad", "title": f"Game pod {p['name']} is stuck",
                    "detail": f"{p['status']} but not ready for {round(p['not_ready_for'])} s"
                              + (": the database isn't ready." if not db_ok else ": it fails its health check."),
                    "fix": db_fix if not db_ok else {"action": "restart_pod", "target": p["name"]},
                    "restart": {"action": "restart_pod", "target": p["name"]}, "pod": p["name"]}
            elif p["unschedulable"] and (p["age"] or 0) > 30:
                found[f"pending:{p['name']}"] = {
                    "level": "bad", "title": f"Game pod {p['name']} can't start anywhere",
                    "detail": f"Kubernetes says: {p['unschedulable']}. Docker Desktop may need more memory or CPU "
                              "(Settings > Resources), or run fewer pods.", "fix": None, "restart": None}
            if (p["last_crash"] or {}).get("reason") == "OOMKilled" and p["last_crash"]["ago"] < 600:
                found[f"memory:{p['name']}"] = {
                    "level": "warn", "title": f"Game pod {p['name']} ran out of memory",
                    "detail": "Kubernetes restarted it. If this keeps happening, raise the memory limit in "
                              "k8s/app.yaml (resources: limits: memory) or run fewer server processes.",
                    "fix": None, "restart": None}

        explained = any(v.get("fix") for v in found.values())  # another problem's fix covers it
        starting = [p for p in pods if p["role"] == "game" and not p["ready"] and not p["stopping"]
                    and p["status"] not in CRASH_STATES | IMAGE_STATES and p["not_ready_for"] <= NOT_READY_AFTER]
        if game["replicas"] > 0 and not game.get("answering") and not explained:
            since = (self.problems.get("not-answering") or {}).get("since", now)
            if now - since >= NOT_ANSWERING_AFTER and not starting:
                found["not-answering"] = {
                    "level": "bad", "title": "The game doesn't answer at http://localhost:8080",
                    "detail": f"{game['ready']} of {game['replicas']} game pods are ready. "
                              "Restarting the game replaces its pods one at a time.",
                    "fix": {"action": "restart_game"}, "restart": None}
            else:
                found["not-answering"] = {"level": "warn", "title": "The game isn't answering yet",
                                          "detail": (f"{len(starting)} of its pods {'is' if len(starting) == 1 else 'are'} "
                                                     "starting. Give it a moment." if starting else
                                                     "Its pods may be starting. Give it a moment."),
                                          "fix": None, "restart": None, "auto": False}
        return found

    def crashed_lately(self, pod, now):
        times = self.crash_times.get(pod)
        while times and now - times[0] > 300:
            times.popleft()
        return len(times or ())

    def settle(self, found, now, reachable=True):
        """Keep each problem's start time; say when one appears or goes away (only once Kubernetes answers: until
        then a problem that went away just turned into another, like "isn't answering" into "isn't running")."""
        with self.lock:
            for key, problem in found.items():
                old = self.problems.get(key) or self.fading.pop(key, None)
                problem["since"] = old["since"] if old else now
                problem["seen"] = now
                problem.setdefault("auto", problem.get("fix") is not None)
                said = key.startswith("crash:") and now - (self.crashes.get(problem.get("pod")) or {}).get("at", 0) < 30
                if problem["level"] == "bad" and (not old or old["level"] != "bad") and not self.first and not said:
                    self.note("problem", problem["title"], problem["detail"])
            for key, old in self.problems.items():
                if key not in found:
                    self.fading[key] = old
            for key, old in list(self.fading.items()):
                if reachable and now - old["seen"] > GRACE:
                    del self.fading[key]
                    if old["level"] == "bad":
                        self.note("fixed", f"Solved: {old['title']}")
                        self.gave_up.discard(key)
            self.problems = found

    # ---- auto mode

    def heal(self, now):
        if not self.config.get("auto"):
            return
        with self.lock:
            if self.busy or now - self.last_auto < AUTO_GAP:
                return
            ready = [(k, p) for k, p in self.problems.items()
                     if p.get("fix") and p.get("auto") and k not in self.gave_up and now - p["since"] >= SETTLE]
            if not ready:
                return
            order = {"docker-off": 0, "db-off": 0, "db-down": 0, "bad-version": 1}
            key, problem = sorted(ready, key=lambda kp: (order.get(kp[0], 2), kp[1]["since"]))[0]
            recent = [t for t in self.fixes[key] if now - t < AUTO_WINDOW]
            if len(recent) >= AUTO_TRIES:
                self.gave_up.add(key)
                self.note("gave-up", f"Auto mode tried {AUTO_TRIES} times and stopped: {problem['title']}. It needs you.")
                return
            if problem["fix"]["action"] == "rollback":
                game = self.view.get("game") or {}
                if game.get("previous_hash") == self.left[0] and now - self.left[1] < AUTO_WINDOW:
                    self.gave_up.add(key)
                    self.note("gave-up", "Auto mode won't roll back again: that would bring back the version it just left, "
                                         f"which didn't start either. {problem['title']}: it needs you.")
                    return
                self.left = (game.get("current_hash"), now)
            self.fixes[key] = recent + [now]
            self.last_auto = now
        # beside the watcher, so a fix that hangs can never stop the watching
        threading.Thread(target=self.act, args=(problem["fix"],), kwargs={"by": "auto", "reason": problem["title"]},
                         daemon=True).start()

    # ---- actions

    def describe(self, fix):
        action, target, value = fix.get("action"), fix.get("target"), fix.get("value")
        return {
            "restart_pod": f"Restart pod {target}",
            "restart_game": "Restart the game, one pod at a time",
            "rollback": "Go back to the previous version",
            "scale": f"Run {value} game pod{'s' if value != 1 else ''}",
            "pause": "Pause the game (no pods)",
            "resume": "Start the game again",
            "restart_db": "Restart the database",
            "start_db": "Switch the database on",
            "deploy": "Deploy the code in this folder",
            "start_docker": "Start Docker Desktop",
            "recheck": "Check again now",
        }.get(action, action)

    def act(self, fix, by="you", reason=None):
        """Run one action. Returns (ok, message)."""
        action = fix.get("action")
        if action == "recheck":
            self.wake.set()
            return True, "Checking again"
        if action not in {"restart_pod", "restart_game", "rollback", "scale", "pause", "resume", "restart_db",
                          "start_db", "deploy", "start_docker"}:
            return False, "Unknown action"
        with self.lock:
            pods = {p["name"] for p in self.view.get("pods", [])}
            game = self.view.get("game") or {}
        if action == "restart_pod" and (not POD_NAME.match(str(fix.get("target", ""))) or fix["target"] not in pods):
            return False, "No such pod"
        if action == "scale":
            try:
                fix["value"] = int(fix.get("value"))
            except (TypeError, ValueError):
                return False, "Say how many pods"
            if not 0 <= fix["value"] <= 6:
                return False, "Choose 0 to 6 pods"
        if not self.acting.acquire(blocking=False):
            return False, f"Busy: {self.busy}"
        words = self.describe(fix)
        with self.lock:
            self.busy = words
        if action == "deploy":  # a minute or two: the page gets its answer now and sees the result in Activity
            threading.Thread(target=self.finish, args=(action, fix, game, by, reason, words), daemon=True).start()
            return True, "Deploying the code in this folder. It takes a minute or two; see Activity."
        return self.finish(action, fix, game, by, reason, words)

    def finish(self, action, fix, game, by, reason, words):
        try:
            if by == "you":  # your own action starts auto mode's count afresh
                with self.lock:
                    for key, p in self.problems.items():
                        if p.get("fix") == fix or p.get("restart") == fix:
                            self.fixes.pop(key, None)
                            self.gave_up.discard(key)
            ok, output = self.run_action(action, fix, game)
            who = "Auto mode" if by == "auto" else "You"
            text = f"{who}: {words}" + (f" (because: {reason})" if reason and by == "auto" else "")
            self.note("auto" if by == "auto" else "action", text + ("" if ok else " - it failed"), output or None)
            said = output.strip().splitlines()[-1] if output.strip() else ""
            if ok and action != "start_docker":  # kubectl's own words stay in Activity; the page says it plainly
                said = f"Done: {words}"
            return ok, said or words
        finally:
            with self.lock:
                self.busy = None
            self.acting.release()
            self.wake.set()

    def run_action(self, action, fix, game):
        if action == "start_docker":
            if docker_desktop_running():
                return True, "Docker Desktop is already running. Kubernetes answers once it has started."
            if not DOCKER_DESKTOP.exists():
                return False, f"Docker Desktop isn't where it usually is ({DOCKER_DESKTOP})"
            # Through "start", so Docker Desktop isn't this app's child and keeps running whatever happens to it. No pipes:
            # Docker Desktop would hold them open, and run() would wait for them forever, timeout or not.
            try:
                code = subprocess.run(["cmd", "/c", "start", "", str(DOCKER_DESKTOP)], stdin=subprocess.DEVNULL,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
                                      creationflags=NO_WINDOW).returncode
            except (OSError, subprocess.TimeoutExpired) as error:
                return False, f"Couldn't start Docker Desktop: {error}"
            if code != 0:
                return False, "Couldn't start Docker Desktop"
            self.docker_started = time.time()
            return True, "Docker Desktop is starting. Kubernetes and the game come back in a minute or two."
        if action == "restart_pod":
            code, out, err = kubectl("delete", "pod", fix["target"], "--wait=false")
        elif action == "restart_game":
            code, out, err = kubectl("rollout", "restart", "deployment/oiltofly")
        elif action == "rollback":
            code, out, err = kubectl("rollout", "undo", "deployment/oiltofly")
        elif action in ("scale", "pause", "resume"):
            if action == "pause" and game.get("replicas"):
                self.config["resume_replicas"] = game["replicas"]
                save_config(self.config)
            n = fix["value"] if action == "scale" else 0 if action == "pause" else self.config.get("resume_replicas") or 2
            code, out, err = kubectl("scale", "deployment/oiltofly", f"--replicas={n}")
        elif action == "restart_db":
            code, out, err = kubectl("delete", "pod", "db-0", "--wait=false")
        elif action == "start_db":
            code, out, err = kubectl("scale", "statefulset/db", "--replicas=1")
        else:  # deploy: build this folder's code and roll it out (k8s/up.ps1 rolls back by itself if it won't start)
            with tempfile.TemporaryFile() as log:  # a file, not a pipe: docker may leave helpers running that hold pipes
                try:
                    code = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                                           str(ROOT / "k8s" / "up.ps1")], stdin=subprocess.DEVNULL, stdout=log,
                                          stderr=subprocess.STDOUT, timeout=900, creationflags=NO_WINDOW).returncode
                    err = ""
                except (OSError, subprocess.TimeoutExpired) as error:
                    code, err = 1, str(error)
                log.seek(0)
                out = "\n".join(log.read().decode("utf-8", "replace").strip().splitlines()[-25:])
        return code == 0, (out + ("\n" + err if err else "")).strip()

    # ---- what the page gets

    def state(self, local, phone_url):
        now = time.time()
        with self.lock:
            problems = []
            for key, p in sorted(self.problems.items(), key=lambda kp: (kp[1]["level"] != "bad", kp[1]["since"])):
                if not self.config.get("auto") or not p.get("fix") or not p.get("auto"):
                    auto = "Auto mode can't fix this one" if self.config.get("auto") and p["level"] == "bad" else None
                elif key in self.gave_up:
                    auto = "Auto mode tried and stopped. It needs you"
                elif self.busy:
                    auto = "Auto mode is waiting for the current action"
                else:
                    wait = max(SETTLE - (now - p["since"]), AUTO_GAP - (now - self.last_auto), 0)
                    auto = f"Auto mode fixes this in {round(wait)} s" if wait > 0 else "Auto mode is fixing it"
                problems.append({**p, "key": key, "for": now - p["since"], "auto_status": auto,
                                 "fix_words": self.describe(p["fix"]) if p.get("fix") else None,
                                 "restart_words": self.describe(p["restart"]) if p.get("restart") else None})
            view = dict(self.view)
            if view.get("checked"):
                view["checked_ago"] = now - view["checked"]
            return {**view, "now": now, "problems": problems, "auto": bool(self.config.get("auto")),
                    "busy": self.busy, "activity": [{**a, "ago": now - a["at"]} for a in list(self.activity)[:80]],
                    "phone_url": phone_url if local else None, "password": self.config["password"] if local else None,
                    "limits": {"settle": SETTLE, "tries": AUTO_TRIES, "window_min": AUTO_WINDOW // 60}}

    def set_auto(self, on):
        with self.lock:
            self.config["auto"] = bool(on)
            save_config(self.config)
            if on:
                self.gave_up.clear()
                self.fixes.clear()
        self.note("info", "Auto mode is on: common problems get fixed by themselves" if on else "Auto mode is off")
        self.wake.set()

    def logs(self, pod, previous):
        with self.lock:
            found = next((p for p in self.view.get("pods", []) if p["name"] == pod), None)
        if not found:
            return 404, "No such pod"
        args = ["logs", pod, "-c", found["container"], "--tail=300", "--timestamps"] + (["--previous"] if previous else [])
        code, out, err = kubectl(*args, timeout=20)
        if code != 0:
            no_crash = previous and "previous terminated" in err
            return 200, ("This pod hasn't restarted, so there are no logs from before a restart."
                         if no_crash else err or "No logs")
        return 200, out or "(nothing printed yet)"


# ---------------- signing in from the phone

class Auth:
    def __init__(self, config):
        self.config = config
        self.failed = defaultdict(deque)  # address -> times of wrong passwords
        self.failed_all = deque()
        self.lock = threading.Lock()

    def ticket(self, days=30):
        expires = str(int(time.time()) + days * 86400)
        sign = hmac.new(bytes.fromhex(self.config["secret"]), expires.encode(), hashlib.sha256).hexdigest()
        return f"{expires}.{sign}"

    def valid(self, ticket):
        expires, _, sign = (ticket or "").partition(".")
        if not expires.isdigit() or int(expires) < time.time():
            return False
        good = hmac.new(bytes.fromhex(self.config["secret"]), expires.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(good, sign)

    def try_password(self, address, password):
        """(ok, message). Five wrong tries lock that device out for 5 minutes; 30 an hour lock everyone out."""
        now = time.time()
        with self.lock:
            mine = self.failed[address]
            while mine and now - mine[0] > 300:
                mine.popleft()
            while self.failed_all and now - self.failed_all[0] > 3600:
                self.failed_all.popleft()
            if len(mine) >= 5 or len(self.failed_all) >= 30:
                return False, "Too many wrong passwords. Wait a few minutes."
            if hmac.compare_digest(str(password).strip().lower(), self.config["password"]):
                mine.clear()
                return True, "Signed in"
            mine.append(now)
            self.failed_all.append(now)
            return False, "Wrong password"


# ---------------- the web server

class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "OilToFlyControl"

    def log_message(self, *args):  # quiet
        pass

    @property
    def app(self):
        return self.server

    def host_name(self):
        host = (self.headers.get("Host") or "").strip().lower()
        if host.startswith("["):
            return host[1:host.find("]")]
        return host.rsplit(":", 1)[0]

    def local(self):
        return self.client_address[0] in ("127.0.0.1", "::1") and self.host_name() in ("127.0.0.1", "localhost", "::1")

    def signed_in(self):
        if self.local():
            return True
        cookies = dict(part.strip().split("=", 1) for part in (self.headers.get("Cookie") or "").split(";") if "=" in part)
        return self.app.auth.valid(cookies.get("oiltofly_control"))

    def send(self, code, body, kind="application/json", headers=()):
        data = body if isinstance(body, bytes) else (json.dumps(body) if kind == "application/json" else body).encode()
        self.send_response(code)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                                                    "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def allowed(self):
        """Only the addresses this computer is known by: blocks web pages that point a made-up name at it."""
        return self.host_name() in self.app.hosts

    def do_GET(self):
        if not self.allowed():
            return self.send(403, {"error": "Unknown address"})
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            return self.send(200, (HERE / "control.html").read_bytes(), "text/html")
        if not self.signed_in():
            return self.send(401, {"error": "Sign in"})
        if url.path == "/api/state":
            return self.send(200, self.app.watcher.state(self.local(), self.app.phone_url))
        if url.path == "/api/logs":
            query = parse_qs(url.query)
            code, text = self.app.watcher.logs(query.get("pod", [""])[0], query.get("previous", ["0"])[0] == "1")
            return self.send(code, text, "text/plain")
        return self.send(404, {"error": "Not found"})

    def do_POST(self):
        # Read what was sent before answering, even to refuse it: closing a connection with unread data in it resets
        # the connection, and the other side may then lose the answer.
        try:
            length = max(0, min(int(self.headers.get("Content-Length") or 0), 10_000))
            sent = self.rfile.read(length)
        except (ValueError, OSError):
            return self.send(400, {"error": "Bad request"})
        # A web page elsewhere can't send this header to us without our permission, and we never give it.
        origin = self.headers.get("Origin")
        if (not self.allowed() or self.headers.get("X-Control") != "1"
                or (origin and urlparse(origin).netloc.lower() != (self.headers.get("Host") or "").lower())):
            return self.send(403, {"error": "Not allowed"})
        try:
            body = json.loads(sent or b"{}")
        except ValueError:
            return self.send(400, {"error": "Bad request"})
        if not isinstance(body, dict):
            return self.send(400, {"error": "Bad request"})
        path = urlparse(self.path).path
        if path == "/api/login":
            ok, message = self.app.auth.try_password(self.client_address[0], body.get("password", ""))
            if not ok:
                return self.send(403, {"error": message})
            return self.send(200, {"ok": True}, headers=[(
                "Set-Cookie", f"oiltofly_control={self.app.auth.ticket()}; Max-Age={30 * 86400}; Path=/; "
                              "HttpOnly; SameSite=Strict")])
        if path == "/api/logout":
            return self.send(200, {"ok": True}, headers=[("Set-Cookie", "oiltofly_control=; Max-Age=0; Path=/")])
        if not self.signed_in():
            return self.send(401, {"error": "Sign in"})
        if path == "/api/auto":
            self.app.watcher.set_auto(bool(body.get("on")))
            return self.send(200, {"ok": True})
        if path == "/api/action":
            fix = {k: body.get(k) for k in ("action", "target", "value") if body.get(k) is not None}
            ok, message = self.app.watcher.act(fix)
            return self.send(200 if ok else 409, {"ok": ok, "message": message} if ok else {"error": message})
        return self.send(404, {"error": "Not found"})


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--local-only", action="store_true", help="only this computer can open it (not your phone)")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--new-password", action="store_true", help="make a new phone password; signs every phone out")
    parser.add_argument("--no-browser", action="store_true", help="don't open the page on start")
    args = parser.parse_args()
    sys.stdout.reconfigure(line_buffering=True)

    config = load_config(args.new_password)
    lan = None if args.local_only else lan_address()
    try:
        server = Server(("127.0.0.1" if args.local_only else "0.0.0.0", args.port), Handler)
    except OSError as error:
        sys.exit(f"Can't use port {args.port} ({error}). Is the control app already running? "
                 f"Open http://127.0.0.1:{args.port} or choose another port with --port.")
    server.watcher = Watcher(config)
    server.auth = Auth(config)
    server.phone_url = f"http://{lan}:{args.port}" if lan else None
    server.hosts = {"127.0.0.1", "localhost", "::1"} | ({lan, socket.gethostname().lower()} if lan else set())
    threading.Thread(target=server.watcher.run, daemon=True).start()

    print(f"OilToFly control is running: http://127.0.0.1:{args.port}")
    if server.phone_url:
        print(f"On your phone (same Wi-Fi):  {server.phone_url}")
        print(f"Phone password:              {config['password']}")
        print("If Windows asks whether Python may use the network, allow it on private networks only.")
    print(f"Auto mode is {'on' if config['auto'] else 'off'}. Stop with Ctrl+C.")
    if not args.no_browser:
        webbrowser.open(f"http://127.0.0.1:{args.port}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")


if __name__ == "__main__":
    main()
