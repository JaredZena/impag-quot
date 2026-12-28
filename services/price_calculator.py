"""
Calculated prices (cost ÷ (1 − margin)), always in Mexican pesos.

A supplier cost can be in dollars (SupplierProduct.currency). Every price the
app shows, quotes or publishes is in pesos, so the cost and its freight are
converted at today's rate before anything is compared or calculated.

product.calculated_price is filled by a database trigger that knows nothing
about currencies and still counts archived supplier rows: read it through
recalculated_prices(), which corrects the products where that matters.
"""

from decimal import Decimal
from typing import Optional

from sqlalchemy.orm import Session

from models import Product, SupplierProduct
from services.exchange_rate_service import exchange_rate_service


def to_mxn(amount, currency: Optional[str]) -> Optional[Decimal]:
    """`amount` in pesos; None when there is no dollar rate, because a dollar
    amount passed off as pesos is a price about 20 times too low."""
    value = Decimal(str(amount or 0))
    if (currency or "MXN").upper() != "USD":
        return value
    rate = exchange_rate_service.get_exchange_rate("USD", "MXN")
    return value * Decimal(str(rate)) if rate else None


def calculate_price_with_margin(cost: Decimal, margin: Decimal) -> Optional[Decimal]:
    """Price = cost ÷ (1 − margin): 100 at 25% is 133.33, and the profit is 25%
    of the price."""
    if not cost or not margin or margin >= 1:
        return None
    return round(cost / (Decimal("1") - margin), 2)


def _supplier_costs(db: Session, product_ids: list[int]) -> dict[int, list[tuple[Optional[Decimal], str]]]:
    """(cost + freight in pesos, original currency) of every live supplier row."""
    rows = (
        db.query(
            SupplierProduct.product_id,
            SupplierProduct.cost,
            SupplierProduct.currency,
            SupplierProduct.shipping_method,
            SupplierProduct.shipping_cost_direct,
            SupplierProduct.shipping_stage1_cost,
            SupplierProduct.shipping_stage2_cost,
            SupplierProduct.shipping_stage3_cost,
            SupplierProduct.shipping_stage4_cost,
        )
        .filter(
            SupplierProduct.product_id.in_(product_ids),
            SupplierProduct.is_active.is_(True),
            SupplierProduct.archived_at.is_(None),
            SupplierProduct.cost > 0,
        )
        .all()
    )
    by_product: dict[int, list[tuple[Optional[Decimal], str]]] = {}
    for product_id, cost, currency, method, direct, *stages in rows:
        freight = direct or 0 if method == "DIRECT" else sum(s or 0 for s in stages)
        currency = (currency or "MXN").upper()
        by_product.setdefault(product_id, []).append(
            (to_mxn(Decimal(str(cost)) + Decimal(str(freight)), currency), currency)
        )
    return by_product


def get_lowest_supplier_cost(product_id: int, db: Session) -> Optional[Decimal]:
    """Lowest live supplier cost, freight included, in pesos."""
    costs = [c for c, _ in _supplier_costs(db, [product_id]).get(product_id, []) if c is not None]
    return min(costs) if costs else None


def recalculated_prices(db: Session, products: list[Product]) -> dict[int, Optional[Decimal]]:
    """Calculated price in pesos of the products whose stored calculated_price
    can be wrong: a live dollar cost, or no typed price and an archived supplier
    row the trigger still counts. The rest are left out: with a typed price the
    stored value is only the store's cost floor, and raising it takes products
    off sale."""
    if not products:
        return {}
    ids = [p.id for p in products]
    costs = _supplier_costs(db, ids)
    archived = {
        pid
        for (pid,) in db.query(SupplierProduct.product_id).filter(
            SupplierProduct.product_id.in_(ids),
            SupplierProduct.is_active.is_(True),
            SupplierProduct.archived_at.isnot(None),
            SupplierProduct.cost > 0,
        )
    }
    prices: dict[int, Optional[Decimal]] = {}
    for p in products:
        rows = costs.get(p.id, [])
        if not (p.price is None and p.id in archived) and not any(currency == "USD" for _, currency in rows):
            continue
        known = [c for c, _ in rows if c is not None]
        prices[p.id] = (
            calculate_price_with_margin(min(known), Decimal(str(p.default_margin)))
            if known and p.default_margin is not None
            else None
        )
    return prices
