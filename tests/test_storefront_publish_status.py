"""GET /storefront/publish-status: when a finished run is really on the store.
GitHub and the store are faked. No network, no DB."""

import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routes.storefront as storefront
from auth import verify_google_token

app = FastAPI()
app.include_router(storefront.router)
app.dependency_overrides[verify_google_token] = lambda: {"email": "h@example.com"}
client = TestClient(app)


class Fake:
    def __init__(self, status, body):
        self.status_code, self.body = status, body

    def json(self):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


def ask(monkeypatch, run, pushed=None, live=None):
    monkeypatch.setenv("GITHUB_STOREFRONT_TOKEN", "t")
    seen = []

    def get(url, **kwargs):
        seen.append((url, kwargs))
        if url.endswith("/runs"):
            return Fake(200, {"workflow_runs": [run]})
        answer = pushed if "/contents/" in url else live
        if isinstance(answer, requests.RequestException):
            raise answer
        return answer or Fake(404, {})

    monkeypatch.setattr(storefront.requests, "get", get)
    r = client.get("/storefront/publish-status")
    assert r.status_code == 200
    return r.json(), seen


OK = {"id": 50, "status": "completed", "conclusion": "success"}
at = lambda n: Fake(200, {"run_id": n})


@pytest.mark.parametrize(
    "pushed,live,site",
    [
        (at(50), at(50), "live"),
        (at(50), at(49), "deploying"),
        (at(50), at(51), "live"),  # a newer publish already went out
        (at(50), Fake(404, {}), "deploying"),
        (at(50), requests.ConnectionError(), "deploying"),
        (at(49), at(49), "unchanged"),
        (Fake(404, {}), None, None),  # before the first publish.json
        (Fake(200, ValueError("html")), None, None),
        (requests.Timeout(), None, None),
    ],
)
def test_site_state(monkeypatch, pushed, live, site):
    body, _ = ask(monkeypatch, OK, pushed, live)
    assert (body["conclusion"], body["site"]) == ("success", site)


@pytest.mark.parametrize(
    "run",
    [
        {"id": 50, "status": "in_progress", "conclusion": None},
        {"id": 50, "status": "completed", "conclusion": "failure"},
    ],
)
def test_unfinished_or_failed_runs_are_not_looked_up(monkeypatch, run):
    body, seen = ask(monkeypatch, run)
    assert body["site"] is None
    assert len(seen) == 1


def test_the_github_token_never_goes_to_the_store(monkeypatch):
    _, seen = ask(monkeypatch, OK, at(50), at(50))
    store = [kw for url, kw in seen if url.startswith(storefront.STORE_URL)]
    assert store and all("headers" not in kw for kw in store)
