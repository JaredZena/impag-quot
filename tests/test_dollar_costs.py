"""
Hermetic tests: a supplier cost in dollars is priced in pesos everywhere.
Rows mirror production: price blank, and calculated_price filled by the
database trigger, which ignores the currency (383.93 / 0.75 = 511.91).

Run: venv/bin/python -m pytest tests/test_dollar_costs.py -q
"""

import os
import tempfile
from datetime import datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from auth import verify_google_token
from main import app
from models import Base, Product, ProductUnit, Supplier, SupplierProduct, get_db
from services import price_calculator as pc

engine = create_engine(
    f"sqlite:///{os.path.join(tempfile.mkdtemp(prefix='dollar_tests_'), 'd.db')}",
    connect_args={"check_same_thread": False},
)
Base.metadata.create_all(bind=engine)
Session = sessionmaker(bind=engine, autoflush=False)
client = TestClient(app)
PUMP, MIXED, PESOS, TYPED, NO_COST, OLD_ROW, FLOOR = 1, 2, 3, 4, 5, 6, 7
PUMP_MXN = 9213.0  # 383.93 x 18 / 0.75, to within a peso


def _db():
    db = Session()
    try:
        yield db
    finally:
        db.close()


def setup_module(module):
    with Session() as db:
        db.add(Supplier(id=1, name="VDE"))
        for pid, name, price, calc in (
            (PUMP, "Bomba Altamira", None, "511.91"),
            (MIXED, "Cable solar", None, "1.79"),
            (PESOS, "Codo", None, "133.33"),
            (TYPED, "Variador", "15000", "990.67"),
            (NO_COST, "Sin costo", None, None),
            (OLD_ROW, "Conector MC4", None, "1.35"),
            (FLOOR, "Malla sombra", "120", "100"),
        ):
            db.add(Product(
                id=pid, name=name, sku=f"D{pid}", unit=ProductUnit.PIEZA, iva=True, is_active=True, stock=1,
                price=Decimal(price) if price else None, default_margin=Decimal("0.25"),
                calculated_price=Decimal(calc) if calc else None,
            ))

        def cost(pid, amount, currency, **kw):
            db.add(SupplierProduct(
                product_id=pid, supplier_id=1, name=f"Proveedor {pid}", sku=f"P{pid}-{currency}{amount}", cost=Decimal(amount),
                currency=currency, is_active=True, shipping_method="DIRECT", default_margin=Decimal("0.25"),
                stock=1, iva=True, unit="PIEZA", **kw,
            ))

        cost(PUMP, "383.93", "USD")
        cost(MIXED, "1.39", "USD")
        cost(MIXED, "1.34", "MXN", archived_at=datetime(2025, 9, 1))
        cost(PESOS, "100", "MXN")
        cost(TYPED, "743", "USD")
        cost(FLOOR, "105", "MXN")
        cost(FLOOR, "75", "MXN", archived_at=datetime(2025, 9, 1))
        cost(OLD_ROW, "20.96", "MXN")
        cost(OLD_ROW, "1.01", "MXN", archived_at=datetime(2025, 9, 1))
        db.commit()


@pytest.fixture(autouse=True)
def wired(monkeypatch):
    monkeypatch.setenv("STOREFRONT_FEED_API_KEY", "")
    monkeypatch.setattr(pc.exchange_rate_service, "get_exchange_rate", lambda a, b: 18.0)
    saved = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[verify_google_token] = lambda: {"email": "h@example.com"}
    yield
    app.dependency_overrides.clear()
    app.dependency_overrides.update(saved)


def listed():
    return {p["id"]: p for p in client.get("/products", params={"limit": 50}).json()["data"]}


def test_product_list_and_detail_convert_the_dollar_cost():
    rows = listed()
    for row in (rows[PUMP], client.get(f"/products/{PUMP}").json()["data"]):
        assert row["price"] == row["calculated_price"] == pytest.approx(PUMP_MXN, abs=2)
        assert row["currency"] == "MXN" and row["is_calculated_price"]


def test_an_archived_supplier_row_does_not_set_the_price():
    assert listed()[MIXED]["price"] == 33.36  # 1.39 x 18 / 0.75
    assert listed()[OLD_ROW]["price"] == 27.95  # 20.96 / 0.75, not 1.01 / 0.75


def test_peso_costs_typed_prices_and_blanks_are_untouched():
    rows = listed()
    assert (rows[PESOS]["price"], rows[PESOS]["currency"]) == (133.33, "MXN")
    assert (rows[TYPED]["price"], rows[TYPED]["currency"], rows[TYPED]["is_calculated_price"]) == (15000, "MXN", False)
    assert (rows[NO_COST]["price"], rows[NO_COST]["currency"]) == (None, None)


def test_store_feed(monkeypatch):
    import routes.storefront as sf

    monkeypatch.setattr(sf, "_require_feed_key", lambda key: None)
    rows = {p["id"]: p for p in client.get("/storefront/products").json()["data"]}
    assert rows[PUMP]["price"] == pytest.approx(PUMP_MXN, abs=2) and rows[PUMP]["currency"] == "MXN"
    assert rows[TYPED]["calculated_price"] == 17832.0  # the store's cost floor is in pesos too


def test_a_typed_price_keeps_its_store_floor(monkeypatch):
    import routes.storefront as sf

    monkeypatch.setattr(sf, "_require_feed_key", lambda key: None)
    rows = {p["id"]: p for p in client.get("/storefront/products").json()["data"]}
    assert (rows[FLOOR]["price"], rows[FLOOR]["calculated_price"]) == (120, 100)


def test_register_and_quote_search():
    item = client.get("/pos/products", params={"q": "altamira"}).json()["items"][0]
    assert item["price"] == pytest.approx(PUMP_MXN, abs=2) and item["currency"] == "MXN"
    row = client.get("/quotes/product-search/query", params={"q": "altamira"}).json()["data"][0]
    assert row["display_price"] == pytest.approx(PUMP_MXN, abs=2)


def test_supplier_comparison_is_in_pesos():
    rows = client.get(f"/balance/compare/{PUMP}").json()["suppliers"]
    assert rows[0]["total_unit_cost"] == pytest.approx(6910.74)


def test_without_a_rate_there_is_no_price(monkeypatch):
    monkeypatch.setattr(pc.exchange_rate_service, "get_exchange_rate", lambda a, b: None)
    rows = listed()
    assert rows[PUMP]["price"] is None and rows[PESOS]["price"] == 133.33
    assert client.get("/quotes/product-search/query", params={"q": "altamira"}).json()["data"] == []


def test_cotizador():
    from tests.test_quote_product_search import _import_cotizador

    rag = _import_cotizador()
    with Session() as db:
        sp = db.query(SupplierProduct).filter_by(product_id=PUMP).one()
        price, basis, *_ = rag._compute_final_price(sp, 30.0)
    assert price == pytest.approx(PUMP_MXN, abs=2) and basis == pytest.approx(6910.74)
