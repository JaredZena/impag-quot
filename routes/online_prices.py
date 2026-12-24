"""Precios en línea: e-commerce price of every product, from its live cost.

- GET    /online-prices                   rules + every product with a cost
- GET    /online-prices/alerts            counts of sale prices under cost (for /hoy)
- PUT    /online-prices/settings          general rules (merge: send only what changed)
- GET    /online-prices/products/{id}     one product
- PUT    /online-prices/products/{id}     replace that product's exceptions ({} clears them)

Nothing here changes a product's own price or the store. Logic and formula:
services/online_pricing.py.
"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import ValidationError
from sqlalchemy.orm import Session

from auth import verify_google_token
from models import Product, SupplierProduct, get_db
from services import app_settings
from services.online_pricing import (
    SETTINGS_KEY,
    OnlinePricingSettings,
    ProductRule,
    alert_counts,
    price_list,
    write_rule,
)

router = APIRouter(prefix="/online-prices", tags=["online-prices"])


def _payload(db: Session) -> dict:
    data = price_list(db)
    return {
        **data,
        "alerts": alert_counts(data["items"]),
        "updated": app_settings.updated_info(db, SETTINGS_KEY),
    }


@router.get("")
def get_online_prices(db: Session = Depends(get_db), user: dict = Depends(verify_google_token)):
    return {"success": True, "data": _payload(db)}


@router.get("/alerts")
def get_alerts(db: Session = Depends(get_db), user: dict = Depends(verify_google_token)):
    return {"success": True, "data": alert_counts(price_list(db)["items"])}


@router.put("/settings")
def put_settings(
    patch: dict, db: Session = Depends(get_db), user: dict = Depends(verify_google_token)
):
    unknown = set(patch) - set(OnlinePricingSettings.model_fields)
    if unknown:
        raise HTTPException(422, f"Campos desconocidos: {', '.join(sorted(unknown))}")
    try:
        app_settings.write(db, SETTINGS_KEY, OnlinePricingSettings, patch, user.get("email"))
    except ValidationError as err:
        raise HTTPException(422, "Revisa los números: " + err.errors()[0]["msg"]) from err
    return {"success": True, "data": _payload(db)}


def _one(db: Session, product_id: int) -> dict | None:
    data = price_list(db, [product_id])
    return {
        "item": data["items"][0] if data["items"] else None,
        "settings": data["settings"],
        "missing": data["missing"],
    }


def _require_product(db: Session, product_id: int) -> None:
    if db.get(Product, product_id) is None:
        raise HTTPException(404, "Producto no encontrado")


@router.get("/products/{product_id}")
def get_product_price(
    product_id: int, db: Session = Depends(get_db), user: dict = Depends(verify_google_token)
):
    _require_product(db, product_id)
    return {"success": True, "data": _one(db, product_id)}


@router.put("/products/{product_id}")
def put_product_rule(
    product_id: int,
    rule: ProductRule,
    db: Session = Depends(get_db),
    user: dict = Depends(verify_google_token),
):
    _require_product(db, product_id)
    if rule.supplier_product_id is not None:
        sp = db.get(SupplierProduct, rule.supplier_product_id)
        if sp is None or sp.product_id != product_id:
            raise HTTPException(422, "Ese costo no es de este producto")
    write_rule(db, product_id, rule, user.get("email"))
    return {"success": True, "data": _one(db, product_id)}
