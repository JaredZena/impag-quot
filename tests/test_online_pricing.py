"""
Hermetic tests for Precios en línea (services/online_pricing.py, routes/online_prices.py).
SQLite in-memory, no network.

Run: venv/bin/python -m pytest tests/test_online_pricing.py -q
"""

import os

os.environ["DATABASE_URL"] = "postgresql://test:test@online-pricing-tests.invalid/testdb"
os.environ["ALEMBIC_RUNNING"] = "1"
os.environ["DISABLE_AUTH"] = "true"
os.environ.setdefault("ALLOWED_EMAILS", "dev@local.test")

from datetime import datetime
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import services.online_pricing as op
from models import AppSetting, Product, ProductUnit, SupplierProduct, get_db
from routes.online_prices import router

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Session = sessionmaker(bind=engine, autoflush=False)

SETUP = {"commission_pct": 0.15, "shipping_payer": "cliente"}


def _create(table, skip=()):
    cols = ", ".join(
        f'"{c.name}" {"INTEGER PRIMARY KEY" if c.primary_key and c.name == "id" else "TEXT" if c.name in skip else c.type.compile(engine.dialect)}'
        for c in table.columns
    )
    with engine.begin() as con:
        con.execute(text(f"DROP TABLE IF EXISTS {table.name}"))
        con.execute(text(f"CREATE TABLE {table.name} ({cols})"))


@pytest.fixture()
def db(monkeypatch):
    from models import ProductCategory, Supplier

    for table in (Product, ProductCategory, AppSetting):
        _create(table.__table__)
    for table in (Supplier, SupplierProduct):
        _create(table.__table__, skip=("embedding",))
    monkeypatch.setattr(op.exchange_rate_service, "get_exchange_rate", lambda a, b: 18.0)
    session = Session()
    session.add(ProductCategory(id=7, name="Bombeo", slug="bombeo"))
    session.add_all([Supplier(id=1, name="VDE"), Supplier(id=2, name="Popusa")])
    session.commit()
    yield session
    session.close()


@pytest.fixture()
def client(db):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def add(db, pid, cost=100, price=None, margin="0.25", iva=True, **sp):
    db.add(
        Product(
            id=pid, name=f"Producto {pid}", sku=f"S{pid}", unit=ProductUnit.PIEZA, category_id=7,
            iva=iva, price=price, default_margin=Decimal(margin) if margin else None, is_active=True, embedded=False,
        )
    )
    if cost is not None:
        add_cost(db, pid, cost, **sp)
    db.commit()


def add_cost(db, pid, cost, supplier_id=1, **kw):
    sp = SupplierProduct(
        product_id=pid, supplier_id=supplier_id, cost=cost, embedded=False,
        **{"is_active": True, "currency": "MXN", "shipping_method": "DIRECT", "shipping_cost_direct": 0, **kw},
    )
    db.add(sp)
    db.commit()
    return sp.id


def one(client, pid):
    return client.get(f"/online-prices/products/{pid}").json()["data"]["item"]


def setup(client, **patch):
    res = client.put("/online-prices/settings", json={**SETUP, **patch})
    assert res.status_code == 200, res.text
    return res.json()["data"]


# ── the formula ──────────────────────────────────────────────────────────────


def test_no_price_until_commission_and_shipping_are_set(client, db):
    add(db, 1)
    data = client.get("/online-prices").json()["data"]
    assert data["missing"] == ["commission", "shipping_payer"]
    assert data["items"][0]["status"] == "setup" and data["items"][0]["public_price"] is None


def test_price_leaves_the_profit_after_commission_on_the_iva_price(client, db):
    add(db, 1, cost=1000)
    setup(client)
    i = one(client, 1)
    # 1000 / (1 - 0.15 - 0.15*1.16) = 1479.29 → x1.16 = 1715.98 → 1716
    assert i["public_price"] == 1716
    assert i["commission_amount"] == 257.4
    assert i["profit_pct"] >= 0.15
    assert i["price"] - i["commission_amount"] - i["cost"] == pytest.approx(i["profit"], abs=0.02)


def test_product_without_iva(client, db):
    add(db, 1, cost=70, iva=False)
    setup(client)
    assert one(client, 1)["public_price"] == 100  # 70 / (1 - .15 - .15), exact: no rounding dust


def test_shipping_and_fee_are_covered(client, db):
    add(db, 1, cost=70, iva=False)
    setup(client, shipping_payer="impag", shipping_cost=30, fixed_fee=5)
    i = one(client, 1)
    assert i["public_price"] == 150 and i["shipping_amount"] == 30 and i["fee_amount"] == 5
    assert i["profit_pct"] == 0.15


def test_impag_pays_shipping_but_nobody_said_how_much(client, db):
    add(db, 1)
    setup(client, shipping_payer="impag")
    assert one(client, 1)["status"] == "shipping"
    client.put("/online-prices/products/1", json={"shipping_cost": 0})
    assert one(client, 1)["status"] == "ok"


def test_commission_order_product_category_general(client, db):
    add(db, 1)
    setup(client, commission_by_category={"7": 0.2})
    assert one(client, 1)["commission_pct"] == 0.2
    client.put("/online-prices/products/1", json={"commission_pct": 0})
    assert one(client, 1)["commission_pct"] == 0


def test_impossible_mix_gives_no_price(client, db):
    add(db, 1)
    setup(client, commission_pct=0.5, min_profit_pct=0.5)
    i = one(client, 1)
    assert i["status"] == "impossible" and i["public_price"] is None


def test_rounding_up(client, db):
    add(db, 1, cost=1000)
    setup(client, round_to=50)
    assert one(client, 1)["public_price"] == 1750


def test_rounding_never_adds_more_than_five_percent(client, db):
    add(db, 1, cost=1.09)
    add(db, 2, cost=100)
    setup(client, round_to=100)
    assert one(client, 1)["public_price"] == 1.9
    assert one(client, 2)["public_price"] == 180  # 171.6: 200 would add 17%


# ── costs ────────────────────────────────────────────────────────────────────


def test_price_follows_the_cost_without_any_job(client, db):
    add(db, 1, cost=70, iva=False)
    setup(client)
    db.query(SupplierProduct).update({"cost": 140})
    db.commit()
    assert one(client, 1)["public_price"] == 200


def test_usd_cost_is_converted_and_does_not_win_on_its_raw_number(client, db):
    add(db, 1, cost=10, currency="USD")
    add_cost(db, 1, 150, supplier_id=2)
    i = one(client, 1)
    assert i["cost"] == 150 and i["cost_supplier"] == "Popusa"
    assert [s["cost"] for s in i["suppliers"]] == [150, 180]


def test_freight_counts_and_dead_costs_do_not(client, db):
    add(db, 1, cost=100, shipping_method="OCURRE", shipping_stage1_cost=5, shipping_stage4_cost=7)
    add_cost(db, 1, 60, is_active=False)
    add_cost(db, 1, 61, archived_at=datetime(2026, 1, 1))
    add_cost(db, 1, 0)
    assert one(client, 1)["cost"] == 112


def test_products_without_cost_are_counted_not_listed(client, db):
    add(db, 1, cost=None)
    data = client.get("/online-prices").json()["data"]
    assert data["items"] == [] and data["without_cost"] == 1
    assert one(client, 1) is None


# ── alerts ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "price,alert",
    [
        (None, None), (0, None),  # $0 = blank in this catalog
        (99, "below_cost"), (100, "below_margin"), (130, "below_margin"),
        (132, None),  # inside the 2% tolerance of 133.33
        (133.33, None), (30, "units"),
    ],
)
def test_sale_price_alerts(client, db, price, alert):
    add(db, 1, price=price)
    assert one(client, 1)["alert"] == alert


def test_alert_counts_and_endpoint(client, db):
    add(db, 1, price=99)
    add(db, 2, price=5)
    add(db, 3, price=200)
    assert client.get("/online-prices/alerts").json()["data"] == {
        "below_cost": 1, "units": 1, "below_margin": 0, "thin": 0,
    }


def test_metre_against_roll_gets_no_price_until_someone_picks(client, db):
    """Acolchado 465: LAMSA $1.09 the metre, Popusa $1,371 the roll."""
    add(db, 465, cost=1.09, price=None)
    roll = add_cost(db, 465, 1371, supplier_id=2)
    setup(client)
    i = one(client, 465)
    assert i["status"] == "units" and i["public_price"] is None
    client.put("/online-prices/products/465", json={"supplier_product_id": roll})
    i = one(client, 465)
    assert i["status"] == "ok" and i["cost"] == 1371 and i["alert"] is None


def test_confirmed_unit_expires_when_the_cost_jumps(client, db):
    add(db, 1, cost=100, price=20)
    setup(client)
    client.put("/online-prices/products/1", json={"confirmed_cost": 100})
    assert (one(client, 1)["status"], one(client, 1)["alert"]) == ("ok", "below_cost")
    db.query(SupplierProduct).update({"cost": 1000})
    db.commit()
    assert one(client, 1)["status"] == "units"


# ── exceptions ───────────────────────────────────────────────────────────────


def test_typed_price_shows_what_it_really_leaves(client, db):
    add(db, 1, cost=1000)
    setup(client)
    client.put("/online-prices/products/1", json={"public_price": 1200})
    i = one(client, 1)
    assert i["status"] == "manual" and i["thin"] and i["profit"] < 0
    assert i["suggested_public_price"] == 1716
    client.put("/online-prices/products/1", json={"public_price": 2000})
    assert not one(client, 1)["thin"]


def test_excluded_and_cleared(client, db):
    add(db, 1)
    setup(client)
    client.put("/online-prices/products/1", json={"excluded": True, "note": "no cabe"})
    i = one(client, 1)
    assert i["status"] == "excluded" and i["rule"] == {"excluded": True, "note": "no cabe"}
    client.put("/online-prices/products/1", json={})
    assert one(client, 1)["rule"] is None and one(client, 1)["status"] == "ok"


def test_two_products_keep_their_own_rules(client, db):
    add(db, 1)
    add(db, 2)
    client.put("/online-prices/products/1", json={"profit_pct": 0.3})
    client.put("/online-prices/products/2", json={"profit_pct": 0.1})
    assert (one(client, 1)["min_profit_pct"], one(client, 2)["min_profit_pct"]) == (0.3, 0.1)


@pytest.mark.parametrize(
    "body", [{"profit_pct": 1}, {"commission_pct": -0.1}, {"public_price": 0}, {"otro": 1}, {"supplier_product_id": 999}]
)
def test_bad_exceptions_are_refused(client, db, body):
    add(db, 1)
    assert client.put("/online-prices/products/1", json=body).status_code == 422


@pytest.mark.parametrize(
    "patch",
    [{"commission_pct": 15}, {"platform_name": "  "}, {"round_to": 7}, {"shipping_payer": "nadie"},
     {"commission_by_category": {"7": 2}}, {"xx": 1}],
)
def test_bad_settings_are_refused_and_nothing_is_saved(client, db, patch):
    assert client.put("/online-prices/settings", json=patch).status_code == 422
    assert db.query(AppSetting).count() == 0


def test_settings_merge_and_can_go_back_to_unset(client, db):
    setup(client, platform_name=" Mercado Libre ")
    data = client.put("/online-prices/settings", json={"min_profit_pct": 0.2}).json()["data"]
    assert data["settings"]["commission_pct"] == 0.15 and data["settings"]["platform_name"] == "Mercado Libre"
    data = client.put("/online-prices/settings", json={"commission_pct": None}).json()["data"]
    assert data["missing"] == ["commission"]


def test_unknown_product(client, db):
    assert client.get("/online-prices/products/9").status_code == 404
    assert client.put("/online-prices/products/9", json={}).status_code == 404
