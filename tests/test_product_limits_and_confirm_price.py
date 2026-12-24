"""
Product form limits (a 1,128-letter name was a bare 500, Hernán 12-18) and
PUT /products/{id}/confirm-price. Hermetic SQLite, no network.

Run: venv/bin/python -m pytest tests/test_product_limits_and_confirm_price.py -q
"""

import os
import tempfile
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from auth import verify_google_token
from main import app
from models import Base, Product, ProductCategory, ProductUnit, get_db

_tmpdir = tempfile.mkdtemp(prefix="product_limits_")
engine = create_engine(
    f"sqlite:///{os.path.join(_tmpdir, 'limits.db')}",
    connect_args={"check_same_thread": False},
)
Base.metadata.create_all(bind=engine)
TestingSession = sessionmaker(bind=engine, autocommit=False, autoflush=False)
client = TestClient(app)

ON_ID, OFF_ID = 51, 1025
SALE = {
    "enabled": True,
    "unit_label": "rollo",
    "delivery": ["recoger"],
    "min_qty": 1,
    "max_qty": 50,
    "stock_status": "in_stock",
}


def _db():
    db = TestingSession()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture(autouse=True)
def _overrides():
    saved = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[verify_google_token] = lambda: {"email": "h@example.com"}
    yield
    app.dependency_overrides.clear()
    app.dependency_overrides.update(saved)


@pytest.fixture(autouse=True)
def _rows():
    db = TestingSession()
    db.query(Product).delete()
    db.query(ProductCategory).delete()
    db.add(ProductCategory(id=1, name="Alambres", slug="alambres"))
    db.flush()
    for pid, sale in ((ON_ID, SALE), (OFF_ID, None)):
        db.add(
            Product(
                id=pid,
                name=f"P{pid}",
                sku=f"S{pid}",
                category_id=1,
                unit=ProductUnit.ROLLO,
                price=Decimal("1250.00"),
                online_sale=sale,
            )
        )
    db.commit()
    db.close()


@pytest.mark.parametrize(
    "field,value,words",
    [
        ("name", "x" * 256, "El nombre es muy largo"),
        ("sku", "x" * 101, "SKU"),
        ("base_sku", "x" * 51, "SKU base"),
        ("price", 100_000_000, "precio"),
        ("price", -1, "precio"),
    ],
)
def test_too_long_or_impossible_values_say_what_to_fix(field, value, words):
    new = {"name": "Panel", "sku": "HELIOS-1", "category_id": 1, field: value}
    for r in (
        client.post("/products", json=new),
        client.put(f"/products/{ON_ID}", json={field: value}),
    ):
        assert r.status_code == 400
        assert words in r.json()["detail"]


def test_name_at_the_limit_saves():
    new = {"name": "ñ" * 255, "sku": "HELIOS-1", "category_id": 1}
    assert client.post("/products", json=new).json()["success"] is True


def test_confirm_price_sets_the_unit_and_survives_a_settings_save():
    r = client.put(
        f"/products/{ON_ID}/confirm-price",
        json={"price": 1250, "unit_label": " rollo de 10 kg ", "max_qty": 20},
    )
    assert r.status_code == 200
    sale = r.json()["online_sale"]
    assert sale.pop("updated_at")
    assert sale == {
        **SALE,
        "unit_label": "rollo de 10 kg",
        "max_qty": 20,
        "confirmed_price": 1250.0,
        "confirmed_by": "h@example.com",
        "updated_by": "h@example.com",
    }
    saved = client.put(
        f"/products/{ON_ID}/online-sale", json={**SALE, "max_qty": 9}
    ).json()["online_sale"]
    assert (saved["max_qty"], saved["confirmed_price"]) == (9, 1250.0)


def test_confirm_price_refuses_a_stale_price_and_an_off_product():
    stale = client.put(f"/products/{ON_ID}/confirm-price", json={"price": 91.96})
    assert stale.status_code == 409
    off = client.put(f"/products/{OFF_ID}/confirm-price", json={"price": 1250})
    assert off.status_code == 409
    assert "Vender en línea" in off.json()["detail"]
    missing = client.put("/products/999999/confirm-price", json={"price": 1})
    assert missing.status_code == 404


def test_confirm_price_needs_a_unit_and_sane_quantities():
    url = f"/products/{ON_ID}/confirm-price"
    before = client.get(f"/products/{ON_ID}").json().get("online_sale")
    old_tab = client.put(url, json={"price": 1250})
    assert old_tab.status_code == 409
    assert "Recarga" in old_tab.json()["detail"]
    assert client.put(url, json={"price": 1250, "unit_label": "  "}).status_code == 422
    swapped = client.put(
        url, json={"price": 1250, "unit_label": "caja", "min_qty": 9, "max_qty": 2}
    )
    assert swapped.status_code == 400
    assert client.get(f"/products/{ON_ID}").json().get("online_sale") == before
