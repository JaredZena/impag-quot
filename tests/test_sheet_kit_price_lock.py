"""
Bombeo kits priced by JD's sheet (supplier_sku "gsheet:kit:<pump>"): the admin
list and detail say `price_from_sheet`, and PUT /products/{id} refuses a price
change with a Spanish 409 (every publish rewrites the price from the sheet, so
a hand edit was silently lost; Hernán 12-08). Other fields and the unchanged
price (the edit form re-sends it) still save. Hermetic SQLite, no network.

Run: venv/bin/python -m pytest tests/test_sheet_kit_price_lock.py -q
"""

import os
import tempfile
from datetime import datetime
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from auth import verify_google_token
from main import app
from models import (
    Base,
    Product,
    ProductCategory,
    ProductUnit,
    Supplier,
    SupplierProduct,
    get_db,
)

_tmpdir = tempfile.mkdtemp(prefix="sheet_kit_lock_")
engine = create_engine(
    f"sqlite:///{os.path.join(_tmpdir, 'lock.db')}",
    connect_args={"check_same_thread": False},
)
Base.metadata.create_all(bind=engine)
TestingSession = sessionmaker(bind=engine, autocommit=False, autoflush=False)
client = TestClient(app)

KIT_ID = 791
PLAIN_ID = 979
OLD_LINK_ID = 500  # its sheet supplier row was archived: back to a normal price
_saved: dict = {}


def _db():
    db = TestingSession()
    try:
        yield db
    finally:
        db.close()


def setup_module(module):
    for dep in (get_db, verify_google_token):
        if dep in app.dependency_overrides:
            _saved[dep] = app.dependency_overrides[dep]
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[verify_google_token] = lambda: {
        "email": "hernan@example.com"
    }
    db = TestingSession()
    try:
        cat = ProductCategory(name="Equipos de Bombeo", slug="bombeo")
        sup = Supplier(name="Villarreal Division Equipos")
        db.add_all([cat, sup])
        db.flush()
        for pid, sku, price in (
            (KIT_ID, "KIT-KOLOS3-35-30-2", "35797.61"),
            (PLAIN_ID, "KIT-SOL1000W", "22241.38"),
            (OLD_LINK_ID, "KIT-OLD", "1000.00"),
        ):
            db.add(
                Product(
                    id=pid,
                    name=sku,
                    sku=sku,
                    category_id=cat.id,
                    unit=ProductUnit.PIEZA,
                    iva=True,
                    price=Decimal(price),
                    is_active=True,
                )
            )
        db.flush()
        db.add_all(
            [
                SupplierProduct(
                    supplier_id=sup.id,
                    product_id=KIT_ID,
                    supplier_sku="gsheet:kit:KOLOS3-35-30-2",
                    cost=Decimal("25058.33"),
                    currency="MXN",
                ),
                SupplierProduct(
                    supplier_id=sup.id,
                    product_id=PLAIN_ID,
                    supplier_sku="VDE-1000",
                    cost=Decimal("22787.14"),
                    currency="MXN",
                ),
                SupplierProduct(
                    supplier_id=sup.id,
                    product_id=OLD_LINK_ID,
                    supplier_sku="gsheet:kit:OLD",
                    cost=Decimal("700"),
                    currency="MXN",
                    archived_at=datetime(2026, 1, 1),
                ),  # noqa: DTZ001
            ]
        )
        db.commit()
    finally:
        db.close()


def teardown_module(module):
    for dep in (get_db, verify_google_token):
        app.dependency_overrides.pop(dep, None)
    app.dependency_overrides.update(_saved)


def _price(pid):
    db = TestingSession()
    try:
        return float(db.get(Product, pid).price)
    finally:
        db.close()


def test_list_and_detail_flag_sheet_priced_kits():
    rows = {p["id"]: p for p in client.get("/products?limit=50").json()["data"]}
    assert rows[KIT_ID]["price_from_sheet"] is True
    assert rows[PLAIN_ID]["price_from_sheet"] is False
    assert rows[OLD_LINK_ID]["price_from_sheet"] is False
    assert client.get(f"/products/{KIT_ID}").json()["data"]["price_from_sheet"] is True
    assert (
        client.get(f"/products/{PLAIN_ID}").json()["data"]["price_from_sheet"] is False
    )


def test_price_change_on_a_sheet_kit_is_refused_in_spanish():
    r = client.put(f"/products/{KIT_ID}", json={"price": 16810.34})
    assert r.status_code == 409
    assert "hoja de JD" in r.json()["detail"]
    assert _price(KIT_ID) == 35797.61
    r = client.put(f"/products/{KIT_ID}", json={"price": None})
    assert r.status_code == 409


def test_unchanged_price_and_other_fields_still_save_on_a_kit():
    r = client.put(
        f"/products/{KIT_ID}",
        json={"price": 35797.61, "storefront_title": "Kit 0.4 HP"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["data"]["storefront_title"] == "Kit 0.4 HP"
    assert client.put(f"/products/{KIT_ID}", json={"stock": 2}).status_code == 200


def test_normal_products_and_archived_links_keep_free_prices():
    assert client.put(f"/products/{PLAIN_ID}", json={"price": 22500}).status_code == 200
    assert _price(PLAIN_ID) == 22500
    assert (
        client.put(f"/products/{OLD_LINK_ID}", json={"price": 1200}).status_code == 200
    )
    assert _price(OLD_LINK_ID) == 1200


def test_kit_margin_is_refused_but_the_unchanged_one_saves():
    db = TestingSession()
    db.get(Product, KIT_ID).default_margin = Decimal("0.2500")
    db.commit()
    db.close()
    r = client.put(f"/products/{KIT_ID}", json={"default_margin": 0.15})
    assert r.status_code == 409
    assert "25%" in r.json()["detail"]
    assert client.put(f"/products/{KIT_ID}", json={"default_margin": 0.25}).json()[
        "success"
    ]
    assert client.put(f"/products/{PLAIN_ID}", json={"default_margin": 0.15}).json()[
        "success"
    ]
