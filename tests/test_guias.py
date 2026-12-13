"""
Hermetic tests for «Guías de video» (GET /guias, routes/guias.py): the R2
client is a fake, so nothing reaches the network.

Run: venv/bin/python -m pytest tests/test_guias.py -q
"""

import io
import json
from urllib.parse import parse_qs, urlparse

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from routes import guias
from main import app

client = TestClient(app)


class FakeR2:
    def __init__(self, manifest=None, error=None):
        self.manifest = manifest
        self.error = error
        self.signed = []

    def get_object(self, Bucket, Key):
        assert Key == "guias/manifest.json"
        if self.error:
            raise self.error
        if self.manifest is None:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        body = (
            self.manifest
            if isinstance(self.manifest, bytes)
            else json.dumps(self.manifest).encode()
        )
        return {"Body": io.BytesIO(body)}

    def generate_presigned_url(self, op, Params, ExpiresIn):
        self.signed.append(Params)
        q = {
            "disp": Params["ResponseContentDisposition"],
            "type": Params["ResponseContentType"],
            "exp": ExpiresIn,
        }
        return f"https://r2.test/{Params['Key']}?" + "&".join(
            f"{k}={v}" for k, v in q.items()
        )


def use(monkeypatch, fake):
    monkeypatch.setattr(guias, "get_r2_client", lambda: fake)
    return fake


def guide(**over):
    g = {
        "key": "trucha-manantial",
        "title": "Estanque de truchas con agua de manantial",
        "subtitle": "Para 500 truchas",
        "bullets": ["Lista de material", "", 3],
        "status": "a_la_venta",
        "price": 149,
        "pages": 18,
        "buy_url": "https://www.todoparaelcampo.com.mx/planos/trucha",
        "page_url": "https://www.todoparaelcampo.com.mx/trucha",
        "videos": [
            {
                "title": "Truchas",
                "folder": "trucha-manantial",
                "status": "Programado",
                "fb_at": "2026-12-16 14:00",
            }
        ],
        "files": [
            {
                "kind": "guia",
                "label": "Guía completa",
                "key": "guias/trucha-manantial/abc-trucha.pdf",
                "pages": 18,
                "bytes": 100,
            }
        ],
        "cover_key": "guias/trucha-manantial/abc-portada.jpg",
        "video_key": "guias/trucha-manantial/abc-video.mp4",
        "first_seen": "2026-12-13T10:00:00",
        "updated_at": "2026-12-13T10:00:00",
    }
    g.update(over)
    return g


def test_nothing_synced_yet_is_an_empty_list(monkeypatch):
    use(monkeypatch, FakeR2(manifest=None))
    r = client.get("/guias")
    assert r.status_code == 200
    assert r.json()["data"]["guides"] == []
    assert r.json()["data"]["synced_at"] is None


def test_guide_with_signed_links(monkeypatch):
    fake = use(
        monkeypatch,
        FakeR2(
            {"version": 1, "updated_at": "2026-12-13T10:00:00", "guides": [guide()]}
        ),
    )
    data = client.get("/guias").json()["data"]
    assert data["synced_at"] == "2026-12-13T10:00:00"
    (g,) = data["guides"]
    assert g["title"].startswith("Estanque de truchas")
    assert g["bullets"] == ["Lista de material"]
    f = g["files"][0]
    assert f["url"].startswith("https://r2.test/guias/trucha-manantial/abc-trucha.pdf")
    assert "disp=inline" in f["url"]
    # Download name is ASCII and says what it is.
    assert (
        'attachment; filename="Estanque de truchas con agua de manantial - Guia completa.pdf"'
        in parse_qs(urlparse(f["download_url"]).query)["disp"][0]
    )
    assert "type=image/jpeg" in g["cover_url"] and "type=video/mp4" in g["video_url"]
    assert all(p["Key"].startswith("guias/") for p in fake.signed)
    assert f"exp={guias.LINK_SECONDS}" in f["url"]
    assert "key" not in f


def test_keys_outside_guias_are_never_signed(monkeypatch):
    bad = guide(
        files=[
            {"label": "x", "key": "cotizacion/1/secret.pdf"},
            {"label": "y", "key": "guias/../factura/1.pdf"},
            {"label": "ok", "key": "guias/t/ok.pdf"},
        ],
        cover_key="factura/2/x.jpg",
        video_key=None,
    )
    fake = use(monkeypatch, FakeR2({"guides": [bad]}))
    (g,) = client.get("/guias").json()["data"]["guides"]
    assert [f["label"] for f in g["files"]] == ["ok"]
    assert g["cover_url"] is None and g["video_url"] is None
    assert [p["Key"] for p in fake.signed] == ["guias/t/ok.pdf", "guias/t/ok.pdf"]


def test_unusable_entries_are_skipped(monkeypatch):
    use(
        monkeypatch,
        FakeR2(
            {
                "guides": [
                    "nope",
                    guide(key=""),
                    guide(title=None),
                    guide(files=[]),
                    guide(key="ok", status="raro", buy_url="https://x"),
                ]
            }
        ),
    )
    (g,) = client.get("/guias").json()["data"]["guides"]
    assert g["key"] == "ok"
    # An unknown status is shown as a draft, and a draft never carries a buy link.
    assert g["status"] == "en_revision" and g["buy_url"] is None


@pytest.mark.parametrize(
    "fake",
    [
        FakeR2(error=ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")),
        FakeR2(manifest=b"{not json"),
    ],
)
def test_read_failure_is_a_502_in_spanish(monkeypatch, fake):
    use(monkeypatch, fake)
    r = client.get("/guias")
    assert r.status_code == 502
    assert "guías" in r.json()["detail"]
