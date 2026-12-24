"""The loading page: the game marks its answers, says that it is up, and serves the page and the worker that shows it."""
import os
import re
import tempfile

os.environ.setdefault("OILTOFLY_DB", os.path.join(tempfile.mkdtemp(), "test.db"))

from fastapi.testclient import TestClient

import server

client = TestClient(server.app)


def test_says_it_is_up_to_the_page_on_another_address():
    r = client.get("/healthz")
    assert r.json() == {"ok": True}
    assert r.headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-origin" not in client.get("/maps").headers


def test_marks_every_answer_as_its_own():
    for path in ("/", "/healthz", "/live/sw.js", "/loading.html", "/nothing-here", "/me"):
        assert client.get(path).headers["x-game"] == "oiltofly", path


def test_serves_the_page_and_a_worker_with_its_fingerprint():
    page = client.get("/loading.html")
    assert page.headers["content-type"].startswith("text/html")
    assert "https://oiltofly-qgyt.onrender.com" in page.text
    worker = client.get("/sw.js")
    assert worker.headers["content-type"].startswith("text/javascript")
    assert re.search(r'const CACHE = "loading-[0-9a-f]{12}"', worker.text)


def test_the_activity_page_leaves_the_loading_page_alone():
    assert 'k.startsWith("live-")' in client.get("/live/sw.js").text
