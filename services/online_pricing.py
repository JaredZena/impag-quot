"""
Precios en línea: the e-commerce (marketplace) price of every product with a
supplier cost, recalculated from the live cost on every read, so it follows
cost changes with no job and no stored copy that can go stale.

    precio sin IVA = (costo + envío + cuota fija) / (1 - utilidad - comisión x (1 + IVA))

The platform charges its commission on what the buyer pays (IVA included),
while IMPAG's costs, prices and margins are before IVA; the utilidad is a share
of the price before IVA, like every other margin in the app
(services/price_calculator.py). The public price is that amount plus IVA,
rounded up.

No price is given while the answer would be a guess: the commission or who pays
the shipping is not set, or the product's own numbers look like two different
units (suppliers 3x apart, or a sale price under a third of the cost).

Everything lives in app_setting: SETTINGS_KEY holds the general rules and
PRODUCTS_KEY the per-product exceptions, keyed by product id.
"""

from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.orm import Session, load_only

from models import AppSetting, Product, ProductCategory, Supplier, SupplierProduct
from services import app_settings
from services.exchange_rate_service import exchange_rate_service

SETTINGS_KEY = "online_pricing"
PRODUCTS_KEY = "online_pricing_products"

IVA_RATE = Decimal("0.16")
# Costs this far apart, or a sale price this far under the cost, are almost
# always a metre against a roll or a piece against a box.
UNIT_SPREAD = Decimal(3)
CENT = Decimal("0.01")
# Same tolerance the store sync uses for the cost + margin floor.
FLOOR_TOLERANCE = Decimal("0.98")

_COST_COLUMNS = (
    SupplierProduct.id,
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
_PRODUCT_COLUMNS = (
    Product.id,
    Product.name,
    Product.sku,
    Product.unit,
    Product.category_id,
    Product.iva,
    Product.price,
    Product.default_margin,
)

ALERT_KINDS = ("below_cost", "units", "below_margin")


class OnlinePricingSettings(BaseModel):
    platform_name: str = Field(default="Plataforma en línea", min_length=1, max_length=60)
    # Shares as fractions (0.15 = 15%). None = nobody has said yet.
    commission_pct: float | None = Field(default=None, ge=0, le=0.6)
    commission_by_category: dict[str, float] = Field(default_factory=dict)
    fixed_fee: float = Field(default=0, ge=0, le=100_000)
    shipping_payer: Literal["cliente", "impag"] | None = None
    shipping_cost: float | None = Field(default=None, ge=0, le=1_000_000)
    min_profit_pct: float = Field(default=0.15, ge=0, le=0.8)
    round_to: Literal[1, 5, 10, 50, 100] = 1

    @field_validator("platform_name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Escribe el nombre de la plataforma")
        return v

    @field_validator("commission_by_category")
    @classmethod
    def _categories(cls, v: dict[str, float]) -> dict[str, float]:
        for key, pct in v.items():
            if not key.isdigit() or not 0 <= pct <= 0.6:
                raise ValueError("La comisión por categoría va de 0% a 60%")
        return v


class ProductRule(BaseModel):
    """One product's exceptions. A field left out keeps the general rule."""

    model_config = ConfigDict(extra="forbid")

    excluded: bool = False  # not sold on the platform
    commission_pct: float | None = Field(default=None, ge=0, le=0.6)
    profit_pct: float | None = Field(default=None, ge=0, le=0.8)
    shipping_cost: float | None = Field(default=None, ge=0, le=1_000_000)
    public_price: float | None = Field(default=None, gt=0, le=99_999_999)  # typed, with IVA
    supplier_product_id: int | None = None  # which supplier's cost to use
    confirmed_cost: float | None = Field(default=None, gt=0)  # "the unit is right" at this cost
    note: str | None = Field(default=None, max_length=300)


def _d(value) -> Decimal:
    return Decimal(str(value or 0))


def _money(value: Decimal | None) -> float | None:
    return None if value is None else float(value.quantize(CENT, rounding=ROUND_HALF_UP))


def missing_settings(s: OnlinePricingSettings) -> list[str]:
    missing = []
    if s.commission_pct is None:
        missing.append("commission")
    if s.shipping_payer is None:
        missing.append("shipping_payer")
    return missing


def breakdown(
    public_price: Decimal, cost: Decimal, iva: Decimal, commission: Decimal, shipping: Decimal, fee: Decimal
) -> dict:
    """What is left of a public price (with IVA) after everything is paid."""
    net = public_price / (1 + iva)
    commission_amount = public_price * commission
    profit = net - commission_amount - shipping - fee - cost
    return {
        "public_price": _money(public_price),
        "price": _money(net),
        "commission_amount": _money(commission_amount),
        "shipping_amount": _money(shipping),
        "fee_amount": _money(fee),
        "profit": _money(profit),
        "profit_pct": float((profit / net).quantize(Decimal("0.0001"))),
    }


def public_price_for(
    cost: Decimal, iva: Decimal, commission: Decimal, profit: Decimal, shipping: Decimal, fee: Decimal, round_to: int
) -> Decimal | None:
    """Lowest public price that leaves `profit`; None when commission and
    profit together eat the whole price."""
    share = 1 - profit - commission * (1 + iva)
    if share <= Decimal("0.02"):
        return None
    public = (cost + shipping + fee) / share * (1 + iva)
    # Quantize first, or a price that is exactly 116 rounds up to 117 on dust.
    public = public.quantize(Decimal("0.0001"))
    # Rounding never adds more than 5%: a $1.57 metre is not sold at $2.
    for step in (Decimal(round_to), Decimal(10), Decimal(5), Decimal(1), Decimal("0.1")):
        rounded = (public / step).to_integral_value(rounding=ROUND_CEILING) * step
        if step <= round_to and rounded <= public * Decimal("1.05"):
            return rounded
    return public.quantize(CENT, rounding=ROUND_CEILING)


def _costs(db: Session, product_ids: list[int] | None) -> tuple[dict[int, list[dict]], float | None]:
    """Every active supplier cost in MXN (freight to the store included),
    cheapest first, by product."""
    query = (
        db.query(SupplierProduct, Supplier.name)
        .options(load_only(*_COST_COLUMNS))  # never the embedding: 1,536 floats a row
        .outerjoin(Supplier, Supplier.id == SupplierProduct.supplier_id)
        .filter(
            SupplierProduct.product_id.isnot(None),
            SupplierProduct.is_active.is_(True),
            SupplierProduct.archived_at.is_(None),
            SupplierProduct.cost > 0,
        )
    )
    if product_ids is not None:
        query = query.filter(SupplierProduct.product_id.in_(product_ids))
    rate: float | None = None
    by_product: dict[int, list[dict]] = {}
    for sp, supplier in query.all():
        if sp.shipping_method == "DIRECT":
            freight = _d(sp.shipping_cost_direct)
        else:
            freight = sum(
                (_d(getattr(sp, f"shipping_stage{i}_cost")) for i in range(1, 5)), Decimal(0)
            )
        cost = _d(sp.cost) + freight
        currency = (sp.currency or "MXN").upper()
        if currency == "USD":
            if rate is None:
                rate = exchange_rate_service.get_exchange_rate("USD", "MXN")
            if not rate:
                continue  # an unconverted USD cost would price at a 20th
            cost *= _d(rate)
        by_product.setdefault(sp.product_id, []).append(
            {"id": sp.id, "supplier": supplier or "Sin proveedor", "cost": cost, "currency": currency}
        )
    for rows in by_product.values():
        rows.sort(key=lambda r: (r["cost"], r["id"]))
    return by_product, rate


def read_rules(db: Session) -> dict[int, ProductRule]:
    row = db.get(AppSetting, PRODUCTS_KEY)
    stored = row.value if row is not None and isinstance(row.value, dict) else {}
    rules = {}
    for key, value in stored.items():
        try:
            rules[int(key)] = ProductRule.model_validate(value)
        except ValueError:
            continue  # one bad entry never takes the page down
    return rules


def write_rule(db: Session, product_id: int, rule: ProductRule | None, user: str | None) -> None:
    """Replace one product's exceptions. The row is locked, so two people
    saving different products at once can't lose each other's change."""
    row = db.query(AppSetting).filter(AppSetting.key == PRODUCTS_KEY).with_for_update().first()
    if row is None:
        row = AppSetting(key=PRODUCTS_KEY, value={})
        db.add(row)
    value = dict(row.value or {})
    data = rule.model_dump(mode="json", exclude_defaults=True) if rule else {}
    if data:
        value[str(product_id)] = data
    else:
        value.pop(str(product_id), None)
    row.value = value
    row.updated_by = (user or "")[:255] or None
    db.commit()


def _evaluate(
    product: Product, category: str | None, costs: list[dict], s: OnlinePricingSettings, rule: ProductRule
) -> dict:
    chosen = next((c for c in costs if c["id"] == rule.supplier_product_id), None)
    source = chosen or costs[0]
    cost = source["cost"]
    iva = IVA_RATE if product.iva is not False else Decimal(0)
    sale = _d(product.price) if product.price else None  # $0 means blank in this catalog

    spread = chosen is None and costs[-1]["cost"] > cost * UNIT_SPREAD
    sale_far = sale is not None and sale * UNIT_SPREAD < cost
    confirmed = (
        rule.confirmed_cost is not None
        and cost / UNIT_SPREAD <= _d(rule.confirmed_cost) <= cost * UNIT_SPREAD
    )
    unit_doubt = (spread or sale_far) and not confirmed

    margin = _d(product.default_margin)
    floor = cost / (1 - margin) if 0 < margin < 1 else None
    alert = None
    if unit_doubt:
        alert = "units"
    elif sale is not None and sale < cost.quantize(CENT, rounding=ROUND_HALF_UP):
        alert = "below_cost"
    elif sale is not None and floor is not None and sale < floor * FLOOR_TOLERANCE:
        alert = "below_margin"

    category_pct = s.commission_by_category.get(str(product.category_id))
    commission_pct = next(
        (c for c in (rule.commission_pct, category_pct, s.commission_pct) if c is not None), None
    )
    profit_pct = rule.profit_pct if rule.profit_pct is not None else s.min_profit_pct
    if s.shipping_payer == "impag":
        shipping = rule.shipping_cost if rule.shipping_cost is not None else s.shipping_cost
    else:
        shipping = 0.0

    item = {
        "id": product.id,
        "name": product.name,
        "sku": product.sku,
        "unit": product.unit.value if hasattr(product.unit, "value") else product.unit,
        "category_id": product.category_id,
        "category": category,
        "iva": iva > 0,
        "cost": _money(cost),
        "cost_supplier": source["supplier"],
        "cost_currency": source["currency"],
        "suppliers": [
            {"id": c["id"], "supplier": c["supplier"], "cost": _money(c["cost"])} for c in costs
        ]
        if len(costs) > 1
        else [],
        "sale_price": _money(sale),
        "sale_floor": _money(floor),
        "alert": alert,
        "commission_pct": commission_pct,
        "min_profit_pct": profit_pct,
        "rule": rule.model_dump(mode="json", exclude_defaults=True) or None,
        "public_price": None,
        "price": None,
        "commission_amount": None,
        "shipping_amount": None,
        "fee_amount": None,
        "profit": None,
        "profit_pct": None,
        "suggested_public_price": None,
        "status": "ok",
        "thin": False,
    }
    if rule.excluded:
        item["status"] = "excluded"
    elif commission_pct is None or s.shipping_payer is None:
        item["status"] = "setup"
    elif shipping is None:
        item["status"] = "shipping"
    elif unit_doubt:
        item["status"] = "units"
    else:
        args = (cost, iva, _d(commission_pct))
        extras = (_d(shipping), _d(s.fixed_fee))
        suggested = public_price_for(*args, _d(profit_pct), *extras, s.round_to)
        item["suggested_public_price"] = _money(suggested)
        public = _d(rule.public_price) if rule.public_price else suggested
        if public is None:
            item["status"] = "impossible"
        else:
            item.update(breakdown(public, *args, *extras))
            item["status"] = "manual" if rule.public_price else "ok"
            # Only a typed price can fall short of the profit asked for.
            item["thin"] = bool(rule.public_price) and suggested is not None and public < suggested
    return item


def price_list(db: Session, product_ids: list[int] | None = None) -> dict:
    settings = app_settings.read(db, SETTINGS_KEY, OnlinePricingSettings)
    rules = read_rules(db)
    costs, rate = _costs(db, product_ids)
    query = (
        db.query(Product, ProductCategory.name)
        .options(load_only(*_PRODUCT_COLUMNS))
        .outerjoin(ProductCategory, ProductCategory.id == Product.category_id)
        .filter(Product.is_active.is_(True), Product.archived_at.is_(None))
    )
    if product_ids is not None:
        query = query.filter(Product.id.in_(product_ids))
    items, without_cost = [], 0
    for product, category in query.order_by(Product.name, Product.id).all():
        rows = costs.get(product.id)
        if not rows:
            without_cost += 1
            continue
        items.append(
            _evaluate(product, category, rows, settings, rules.get(product.id) or ProductRule())
        )
    return {
        "settings": settings.model_dump(mode="json"),
        "missing": missing_settings(settings),
        "items": items,
        "without_cost": without_cost,
        "usd_mxn": rate,
    }


def alert_counts(items: list[dict]) -> dict:
    counts = {kind: sum(1 for i in items if i["alert"] == kind) for kind in ALERT_KINDS}
    counts["thin"] = sum(1 for i in items if i["thin"])
    return counts
