from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func, case, false, literal, select
from typing import Annotated, List, Literal, Optional, Any
from pydantic import (
    BaseModel,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from datetime import datetime, timezone
from models import get_db, Product, Supplier, SupplierProduct, ProductUnit
from services.store_text import normalize_store_text
from services.price_calculator import (
    enrich_products_with_calculated_prices,
    get_product_display_price,
    calculate_product_price_with_currency,
    get_lowest_supplier_cost_with_currency,
)
from routes.product_images import presigned_image_urls, primary_image_url
from auth import verify_google_token

router = APIRouter(
    prefix="/products", tags=["products"], dependencies=[Depends(verify_google_token)]
)


# Bombeo kits synced from JD's sheet (services/bombeo_sheet_sync.py): every
# publish rewrites their Product.price to the sheet cost ÷ (1 − 0.25), so a hand
# edit in the admin is silently lost a day later (Hernán, 12-08). The admin shows
# these prices read-only and PUT refuses to change them.
SHEET_KIT_PREFIX = "gsheet:kit:"
SHEET_PRICE_LOCKED = (
    "El precio de este kit de bombeo viene de la hoja de JD «Plantillas Villarreal "
    "Division Equipos» (costo ÷ 0.75) y se vuelve a poner cada vez que se publica. "
    "Cámbialo en la hoja; si el costo de la hoja está mal, avísale a JD."
)

SHEET_MARGIN_LOCKED = (
    "El margen de este kit de bombeo es fijo: 25% (costo de la hoja de JD ÷ 0.75) y "
    "se vuelve a poner cada vez que se publica."
)

# Text columns the product form fills, with their size in Postgres: longer text
# was a bare 500 (Hernán pasted a whole description into «Nombre», 12-18).
PRODUCT_TEXT_LIMITS = {
    "name": ("El nombre", 255),
    "sku": ("El código (SKU)", 100),
    "base_sku": ("El SKU base", 50),
}
PRODUCT_PRICE_MAX = 99_999_999.99  # numeric(10, 2)


def check_product_limits(fields: dict) -> None:
    """400 in plain Spanish for a value the product table can't hold."""
    for key, (label, limit) in PRODUCT_TEXT_LIMITS.items():
        value = fields.get(key)
        if value and len(value) > limit:
            hint = (
                " Deja aquí solo el nombre y pega lo demás en Descripción."
                if key == "name"
                else ""
            )
            raise HTTPException(
                status_code=400,
                detail=f"{label} es muy largo ({len(value):,} letras, máximo {limit}).{hint}",
            )
    price = fields.get("price")
    if price is not None and not (0 <= price <= PRODUCT_PRICE_MAX):
        raise HTTPException(
            status_code=400, detail="El precio no es válido. Revisa la cantidad."
        )


def sheet_priced_ids(db: Session, product_ids) -> set:
    """Ids among product_ids whose price comes from the bombeo sheet sync."""
    ids = [i for i in product_ids if i is not None]
    if not ids:
        return set()
    rows = (
        db.query(SupplierProduct.product_id)
        .filter(
            SupplierProduct.product_id.in_(ids),
            SupplierProduct.supplier_sku.like(f"{SHEET_KIT_PREFIX}%"),
            SupplierProduct.archived_at.is_(None),
        )
        .distinct()
        .all()
    )
    return {r[0] for r in rows}


# Pydantic models for request/response
def _unit_upper(value):
    # "caja " and "Caja" are CAJA: the enum values are uppercase.
    return value.strip().upper() if isinstance(value, str) else value


class ProductBase(BaseModel):
    name: str
    description: Optional[str] = None
    category_id: Optional[int] = None
    base_sku: Optional[str] = None
    iva: Optional[bool] = True
    unit: Optional[ProductUnit] = ProductUnit.PIEZA
    package_size: Optional[int] = None
    # New fields from flattened variant
    sku: str
    price: Optional[float] = None
    stock: Optional[int] = 0
    specifications: Optional[Any] = None
    default_margin: Optional[float] = None
    is_active: Optional[bool] = True

    _normalize_unit = field_validator("unit", mode="before")(_unit_upper)


class ProductCreate(ProductBase):
    pass


# Longest store description today is under 2,000 characters.
STOREFRONT_DESCRIPTION_MAX = 10000


class ProductUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    category_id: Optional[int] = None
    base_sku: Optional[str] = None
    iva: Optional[bool] = None
    unit: Optional[ProductUnit] = None
    package_size: Optional[int] = None
    sku: Optional[str] = None
    price: Optional[float] = None
    stock: Optional[int] = None
    specifications: Optional[Any] = None
    default_margin: Optional[float] = None
    is_active: Optional[bool] = None
    archived_at: Optional[datetime] = None
    storefront_title: Optional[str] = None
    # One row of the product page per line; see store_description().
    storefront_description: Optional[str] = Field(
        None, max_length=STOREFRONT_DESCRIPTION_MAX
    )

    _normalize_unit = field_validator("unit", mode="before")(_unit_upper)


def store_description(value: str) -> Optional[str]:
    """Normalize the "Especificaciones en la página" text: spaces collapsed
    inside each line, at most one blank line in a row, pasted Markdown and
    headings without a colon put in the page's format. Blank clears it so the
    page keeps its own description."""
    return normalize_store_text(value) or None


# "Vender en línea" switch for todoparaelcampo.com.mx. The storefront sync
# reads it from GET /storefront/products; saved whole (no merge).
OnlineSaleDelivery = Literal["recoger", "paqueteria", "flete"]


class OnlineSaleUpdate(BaseModel):
    enabled: bool
    unit_label: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)
    ]
    delivery: List[OnlineSaleDelivery] = Field(min_length=1)
    min_qty: int = Field(ge=1, le=9999)
    max_qty: int = Field(ge=1, le=9999)
    stock_status: Literal["in_stock", "backorder"]

    @field_validator("delivery")
    @classmethod
    def _unique_delivery(cls, v):
        if len(set(v)) != len(v):
            raise ValueError("delivery options must be unique")
        return v

    @model_validator(mode="after")
    def _min_le_max(self):
        if self.min_qty > self.max_qty:
            raise ValueError("min_qty must be <= max_qty")
        return self


class ProductResponse(ProductBase):
    id: int
    archived_at: Optional[datetime] = None
    created_at: datetime
    last_updated: Optional[datetime] = None

    class Config:
        from_attributes = True


class SupplierProductBase(BaseModel):
    # Supplier relationship
    supplier_id: int
    product_id: Optional[int] = None  # Keep for now (will be removed in Phase 2)

    # Product fields (NEW - SupplierProduct is now standalone)
    name: Optional[str] = None
    description: Optional[str] = None
    base_sku: Optional[str] = None
    sku: Optional[str] = None
    category_id: Optional[int] = None
    unit: Optional[str] = None
    package_size: Optional[int] = None
    iva: Optional[bool] = True
    specifications: Optional[dict] = None
    default_margin: Optional[float] = None

    # Supplier-specific fields
    supplier_sku: Optional[str] = None
    cost: Optional[float] = None
    default_margin: Optional[float] = None  # Margin percentage (e.g., 30.0 = 30%)
    currency: Optional[str] = "MXN"  # Currency of cost (MXN or USD)
    stock: Optional[int] = 0
    lead_time_days: Optional[int] = None
    shipping_cost: Optional[float] = None  # Legacy field (deprecated)
    shipping_cost_direct: Optional[float] = 0.00
    shipping_method: Optional[str] = "DIRECT"
    shipping_stage1_cost: Optional[float] = 0.00
    shipping_stage2_cost: Optional[float] = 0.00
    shipping_stage3_cost: Optional[float] = 0.00
    shipping_stage4_cost: Optional[float] = 0.00
    shipping_notes: Optional[str] = None
    is_active: Optional[bool] = True
    notes: Optional[str] = None


class SupplierProductCreate(SupplierProductBase):
    pass


class SupplierProductUpdate(BaseModel):
    # Supplier-specific fields
    supplier_id: Optional[int] = None
    supplier_sku: Optional[str] = None
    cost: Optional[float] = None
    default_margin: Optional[float] = None  # Margin percentage (e.g., 30.0 = 30%)
    currency: Optional[str] = None  # Currency of cost (MXN or USD)
    stock: Optional[int] = None
    lead_time_days: Optional[int] = None
    shipping_cost: Optional[float] = None  # Legacy field (deprecated)
    shipping_cost_direct: Optional[float] = None
    shipping_method: Optional[str] = None
    shipping_stage1_cost: Optional[float] = None
    shipping_stage2_cost: Optional[float] = None
    shipping_stage3_cost: Optional[float] = None
    shipping_stage4_cost: Optional[float] = None
    shipping_notes: Optional[str] = None
    is_active: Optional[bool] = None
    notes: Optional[str] = None
    archived_at: Optional[datetime] = None

    # Product fields (NEW - now editable in SupplierProduct)
    name: Optional[str] = None
    description: Optional[str] = None
    base_sku: Optional[str] = None
    sku: Optional[str] = None
    category_id: Optional[int] = None
    unit: Optional[str] = None
    package_size: Optional[int] = None
    iva: Optional[bool] = None
    specifications: Optional[dict] = None
    default_margin: Optional[float] = None
    currency: Optional[str] = None


class SupplierProductResponse(SupplierProductBase):
    id: int
    archived_at: Optional[datetime] = None
    created_at: datetime
    last_updated: Optional[datetime] = None

    class Config:
        from_attributes = True


# GET /supplier-products - List all supplier-product relationships
@router.get("/supplier-products")
def get_all_supplier_products(
    skip: int = Query(0, ge=0),
    limit: int = Query(1000, le=1000),
    supplier_id: Optional[int] = Query(None),
    product_id: Optional[int] = Query(None),
    is_active: Optional[bool] = Query(None),
    include_archived: bool = Query(False),
    search: Optional[str] = Query(
        None,
        description="Search across product name, description, SKU, supplier SKU, and supplier name",
    ),
    db: Session = Depends(get_db),
):
    """Get all supplier-product relationships"""
    try:
        query = db.query(SupplierProduct).options(
            joinedload(SupplierProduct.supplier), joinedload(SupplierProduct.product)
        )

        # Filter archived
        if not include_archived:
            query = query.filter(SupplierProduct.archived_at.is_(None))

        # Apply filters
        if supplier_id:
            query = query.filter(SupplierProduct.supplier_id == supplier_id)
        if product_id:
            query = query.filter(SupplierProduct.product_id == product_id)
        if is_active is not None:
            query = query.filter(SupplierProduct.is_active == is_active)

        # Apply search filter
        if search:
            # Normalize spaces for better fuzzy matching
            normalized_search = func.regexp_replace(
                func.unaccent(search), r"\s+", "", "g"
            )

            # Normalize fields (handle NULL with COALESCE)
            normalized_name = func.regexp_replace(
                func.unaccent(func.coalesce(SupplierProduct.name, "")), r"\s+", "", "g"
            )
            normalized_description = func.regexp_replace(
                func.unaccent(func.coalesce(SupplierProduct.description, "")),
                r"\s+",
                "",
                "g",
            )
            normalized_sku = func.regexp_replace(
                func.unaccent(func.coalesce(SupplierProduct.sku, "")), r"\s+", "", "g"
            )
            normalized_supplier_sku = func.regexp_replace(
                func.unaccent(func.coalesce(SupplierProduct.supplier_sku, "")),
                r"\s+",
                "",
                "g",
            )
            normalized_supplier_name = func.regexp_replace(
                func.unaccent(func.coalesce(Supplier.name, "")), r"\s+", "", "g"
            )

            # Exact matches (handle NULL with COALESCE)
            name_exact = func.unaccent(func.coalesce(SupplierProduct.name, "")).ilike(
                func.unaccent(f"%{search}%")
            )
            description_exact = func.unaccent(
                func.coalesce(SupplierProduct.description, "")
            ).ilike(func.unaccent(f"%{search}%"))
            sku_exact = func.unaccent(func.coalesce(SupplierProduct.sku, "")).ilike(
                func.unaccent(f"%{search}%")
            )
            supplier_sku_exact = func.unaccent(
                func.coalesce(SupplierProduct.supplier_sku, "")
            ).ilike(func.unaccent(f"%{search}%"))
            supplier_name_exact = func.unaccent(func.coalesce(Supplier.name, "")).ilike(
                func.unaccent(f"%{search}%")
            )

            # Fuzzy matches with space normalization - Increased threshold for stricter matching
            name_fuzzy = func.similarity(normalized_name, normalized_search) > 0.5
            description_fuzzy = (
                func.similarity(normalized_description, normalized_search) > 0.5
            )
            sku_fuzzy = func.similarity(normalized_sku, normalized_search) > 0.5
            supplier_sku_fuzzy = (
                func.similarity(normalized_supplier_sku, normalized_search) > 0.5
            )
            supplier_name_fuzzy = (
                func.similarity(normalized_supplier_name, normalized_search) > 0.5
            )

            # Word similarity matches - Increased threshold for stricter matching
            name_word = func.word_similarity(normalized_search, normalized_name) > 0.5
            description_word = (
                func.word_similarity(normalized_search, normalized_description) > 0.5
            )
            sku_word = func.word_similarity(normalized_search, normalized_sku) > 0.5
            supplier_sku_word = (
                func.word_similarity(normalized_search, normalized_supplier_sku) > 0.5
            )
            supplier_name_word = (
                func.word_similarity(normalized_search, normalized_supplier_name) > 0.5
            )

            # Combine all search conditions
            # Join Supplier using the relationship (SQLAlchemy will handle duplicate joins)

            # Semantic search with embeddings
            try:
                from rag_system_moved.embeddings import generate_embeddings

                query_embedding = generate_embeddings([search])[0]
                # Cosine distance is 0 for identical, 1 for opposite. We want similarity (1 for identical).
                # 1 - distance = similarity
                vector_similarity = 1 - SupplierProduct.embedding.cosine_distance(
                    query_embedding
                )
                vector_match = vector_similarity > 0.90  # Threshold for semantic match
            except Exception as e:
                print(f"Embedding generation failed: {e}")
                vector_similarity = literal(0)
                vector_match = false()

            query = query.join(SupplierProduct.supplier).filter(
                name_exact
                | description_exact
                | sku_exact
                | supplier_sku_exact
                | supplier_name_exact
                | name_fuzzy
                | description_fuzzy
                | sku_fuzzy
                | supplier_sku_fuzzy
                | supplier_name_fuzzy
                | name_word
                | description_word
                | sku_word
                | supplier_sku_word
                | supplier_name_word
                | vector_match
            )

            # Order by best similarity score (prioritize exact matches)
            similarity_score = func.greatest(
                case(
                    (name_exact, 1.0),
                    else_=func.similarity(normalized_name, normalized_search),
                ),
                case(
                    (description_exact, 1.0),
                    else_=func.similarity(normalized_description, normalized_search),
                ),
                case(
                    (sku_exact, 1.0),
                    else_=func.similarity(normalized_sku, normalized_search),
                ),
                case(
                    (supplier_sku_exact, 1.0),
                    else_=func.similarity(normalized_supplier_sku, normalized_search),
                ),
                case(
                    (supplier_name_exact, 1.0),
                    else_=func.similarity(normalized_supplier_name, normalized_search),
                ),
                vector_similarity,
            )
            query = query.order_by(similarity_score.desc())
        else:
            # Deterministic order for browse mode: without this, offset/limit pagination is
            # nondeterministic and newly created products can never surface reliably.
            # Newest first so recently uploaded products appear at the top.
            query = query.order_by(
                SupplierProduct.created_at.desc(), SupplierProduct.id.desc()
            )

        # Calculate total count BEFORE pagination
        total_count = query.count()

        # Apply pagination
        supplier_products = query.offset(skip).limit(limit).all()

        # Build response
        result = []
        for sp in supplier_products:
            try:
                # Calculate total shipping cost
                if hasattr(sp, "shipping_method") and sp.shipping_method == "DIRECT":
                    total_shipping = float(getattr(sp, "shipping_cost_direct", 0) or 0)
                else:
                    total_shipping = float(
                        (getattr(sp, "shipping_stage1_cost", 0) or 0)
                        + (getattr(sp, "shipping_stage2_cost", 0) or 0)
                        + (getattr(sp, "shipping_stage3_cost", 0) or 0)
                        + (getattr(sp, "shipping_stage4_cost", 0) or 0)
                    )

                item = {
                    "id": sp.id,
                    "supplier_id": sp.supplier_id,
                    "supplier_name": sp.supplier.name if sp.supplier else "Unknown",
                    "product_id": sp.product_id,
                    # Use SupplierProduct fields directly (new standalone structure)
                    "product_name": sp.name
                    or (sp.product.name if sp.product else "Unknown"),
                    "product_sku": sp.sku
                    or (sp.product.sku if sp.product else "Unknown"),
                    "name": sp.name,  # Add direct name field
                    "sku": sp.sku,  # Add direct sku field
                    "description": sp.description,
                    "category_id": sp.category_id,
                    "unit": sp.unit,
                    "package_size": sp.package_size,
                    "iva": sp.iva,
                    "specifications": sp.specifications,
                    "default_margin": (
                        float(sp.default_margin) if sp.default_margin else None
                    ),
                    "supplier_sku": sp.supplier_sku or "",
                    "cost": float(sp.cost) if sp.cost else None,
                    "currency": sp.currency or "MXN",  # Include currency information
                    "shipping_cost": total_shipping,
                    "total_cost": float(sp.cost or 0) + total_shipping,
                    "shipping_method": getattr(sp, "shipping_method", "OCURRE"),
                    "stock": sp.stock or 0,
                    "lead_time_days": sp.lead_time_days or 0,
                    "is_active": sp.is_active,
                    "created_at": sp.created_at,
                    "last_updated": sp.last_updated,
                }
                result.append(item)
            except Exception as e:
                # Skip problematic items but log the issue
                print(f"Error processing supplier product {sp.id}: {str(e)}")
                continue

        return {
            "success": True,
            "data": {"supplier_products": result, "total": total_count},
        }
    except Exception as e:
        from fastapi import HTTPException

        raise HTTPException(
            status_code=500, detail=f"Error fetching supplier products: {str(e)}"
        )


# GET /products with advanced filtering and JSON wrapper - PUBLIC for quotation web app
# DEPRECATED: This endpoint queries the old Product table. New implementations should use /supplier-products
# Kept for backward compatibility with existing production app
@router.get("/")
@router.get("")  # Handle both /products and /products/ explicitly
def get_products(
    id: Optional[int] = Query(None),
    name: Optional[str] = Query(None),
    sku: Optional[str] = Query(None),
    category_id: Optional[int] = Query(None),
    supplier_id: Optional[int] = Query(None),
    is_active: Optional[bool] = Query(None),
    min_stock: Optional[int] = Query(None, description="Minimum stock level"),
    max_stock: Optional[int] = Query(None, description="Maximum stock level"),
    currency: Optional[str] = Query(
        None, description="Filter by currency (MXN, USD, EUR)"
    ),
    include_archived: bool = False,
    skip: int = 0,
    limit: int = 100,
    sort_by: Optional[str] = Query(None),
    sort_order: Optional[str] = Query("asc"),
    db: Session = Depends(get_db),
):
    query = db.query(Product)

    # Filter out archived records by default
    if not include_archived:
        query = query.filter(Product.archived_at.is_(None))
    if id:
        query = query.filter(Product.id == id)
    if name:
        # Normalize spaces for better fuzzy matching
        normalized_search = func.regexp_replace(
            func.unaccent(name), r"\s+", "", "g"
        )  # Remove all spaces
        normalized_product = func.regexp_replace(
            func.unaccent(Product.name), r"\s+", "", "g"
        )

        # First try exact match with unaccent and space handling
        exact_match = func.unaccent(Product.name).ilike(func.unaccent(f"%{name}%"))

        # Fuzzy matching with space normalization and lower threshold
        fuzzy_match = func.similarity(normalized_product, normalized_search) > 0.2

        # Also try word similarity (handles "malla sombra" vs "mallasombra")
        word_match = func.word_similarity(normalized_search, normalized_product) > 0.2

        query = query.filter(exact_match | fuzzy_match | word_match)

        # Order by best similarity score
        similarity_score = func.similarity(normalized_product, normalized_search)
        word_similarity_score = func.word_similarity(
            normalized_search, normalized_product
        )
        best_score = func.greatest(similarity_score, word_similarity_score)

        exact_score = case((exact_match, 1.0), else_=best_score)
        query = query.order_by(exact_score.desc())
    if sku:
        like_pattern = f"%{sku}%"
        # Filter by either base_sku or sku
        query = query.filter(
            (Product.base_sku.ilike(like_pattern)) | (Product.sku.ilike(like_pattern))
        )
    if category_id:
        query = query.filter(Product.category_id == category_id)
    if is_active is not None:
        query = query.filter(Product.is_active == is_active)
    if supplier_id:
        query = query.join(Product.supplier_products).filter(
            SupplierProduct.supplier_id == supplier_id
        )
    if min_stock is not None or max_stock is not None:
        # Same stock the list shows: the sum over the product's supplier rows.
        stock_sum = (
            select(func.coalesce(func.sum(SupplierProduct.stock), 0))
            .where(
                SupplierProduct.product_id == Product.id,
                SupplierProduct.archived_at.is_(None),
            )
            .correlate(Product)
            .scalar_subquery()
        )
        if min_stock is not None:
            query = query.filter(stock_sum >= min_stock)
        if max_stock is not None:
            query = query.filter(stock_sum <= max_stock)

    # Currency filter - temporarily disabled due to complex subquery issues
    # TODO: Implement simpler currency filtering logic
    if currency:
        # For now, just log that currency filtering was requested
        print(f"Currency filter requested: {currency} (not implemented yet)")
        # TODO: Implement proper currency filtering

    # Add sorting - default sort by name if no sort_by provided
    if not sort_by:
        sort_by = "name"

    if sort_by == "name":
        query = query.order_by(
            Product.name.asc() if sort_order == "asc" else Product.name.desc()
        )
    elif sort_by == "price":
        query = query.order_by(
            Product.price.asc() if sort_order == "asc" else Product.price.desc()
        )
    elif sort_by == "created_at":
        query = query.order_by(
            Product.created_at.asc()
            if sort_order == "asc"
            else Product.created_at.desc()
        )
    elif sort_by == "last_updated":
        query = query.order_by(
            Product.last_updated.asc()
            if sort_order == "asc"
            else Product.last_updated.desc()
        )
    elif sort_by == "category_name":
        # Join with ProductCategory to sort by category name
        from models import ProductCategory

        query = query.join(
            ProductCategory, Product.category_id == ProductCategory.id, isouter=True
        )
        query = query.order_by(
            ProductCategory.name.asc()
            if sort_order == "asc"
            else ProductCategory.name.desc()
        )
    else:
        # Default fallback to name sorting
        query = query.order_by(Product.name.asc())

    products = query.offset(skip).limit(limit).all()
    data = []

    # The stock the team keeps (Stock page) lives on the supplier rows, not on
    # Product.stock; one grouped query for the whole page.
    supplier_stock = (
        dict(
            db.query(
                SupplierProduct.product_id,
                func.coalesce(func.sum(SupplierProduct.stock), 0),
            )
            .filter(
                SupplierProduct.product_id.in_([p.id for p in products]),
                SupplierProduct.archived_at.is_(None),
            )
            .group_by(SupplierProduct.product_id)
            .all()
        )
        if products
        else {}
    )

    from_sheet = sheet_priced_ids(db, [p.id for p in products])

    for p in products:
        # Get currency for calculated prices or check supplier currencies for manual prices
        calculated_currency = None
        if p.price is None and p.calculated_price is not None:
            # Try to get currency for calculated price
            price_currency = calculate_product_price_with_currency(p, db)
            if price_currency:
                _, calculated_currency = price_currency
        elif p.price is not None:
            # For manual prices, check if there are suppliers with different currencies
            # Get the currency of the lowest-cost supplier
            lowest_cost_currency = get_lowest_supplier_cost_with_currency(p.id, db)
            if lowest_cost_currency:
                _, calculated_currency = lowest_cost_currency
            else:
                # If no suppliers, default to MXN
                calculated_currency = "MXN"

        product_data = {
            "id": p.id,
            "name": p.name,
            "description": p.description,
            "category_id": p.category_id,
            "base_sku": p.base_sku,
            "iva": p.iva,
            "unit": p.unit.value if p.unit else None,
            "package_size": p.package_size,
            "sku": p.sku,
            "price": (
                float(p.price)
                if p.price is not None
                else (
                    float(p.calculated_price)
                    if p.calculated_price is not None
                    else None
                )
            ),
            "stock": p.stock,
            "supplier_stock": int(supplier_stock.get(p.id, 0)),
            "specifications": p.specifications,
            # Images: count + primary only — do NOT presign every image of every row
            "storefront_title": p.storefront_title,
            "online_sale": p.online_sale,
            "images_count": len(p.images or []),
            "primary_image_url": primary_image_url(p.images),
            "default_margin": (
                float(p.default_margin) if p.default_margin is not None else None
            ),
            "calculated_price": (
                float(p.calculated_price) if p.calculated_price is not None else None
            ),
            "is_calculated_price": p.price is None and p.calculated_price is not None,
            "price_from_sheet": p.id in from_sheet,
            "currency": calculated_currency,  # Currency of the calculated price
            "embedded": p.embedded,
            "is_active": p.is_active,
            "archived_at": p.archived_at,
            "created_at": p.created_at,
            "last_updated": p.last_updated,
        }
        data.append(product_data)

    return {"success": True, "data": data, "error": None, "message": None}


# GET /products/stock - Get supplier products in stock (must be before /{product_id})
@router.get("/stock")
def get_products_in_stock(
    db: Session = Depends(get_db),
    min_stock: int = Query(default=1, description="Minimum stock level to include"),
    include_zero_stock: bool = Query(
        default=False, description="Include products with zero stock"
    ),
    limit: int = Query(default=100, le=1000),
    offset: int = Query(default=0, ge=0),
    sort_by: Optional[str] = Query(
        default="name",
        description="Column to sort by: stock, cost, total_value, last_updated, name, supplier",
    ),
    sort_order: Optional[str] = Query(
        default="asc", description="Sort order: asc or desc"
    ),
):
    """Get supplier products that are currently in stock (now using SupplierProduct table)"""
    # Query SupplierProduct directly with supplier relationship
    query = (
        db.query(SupplierProduct)
        .join(Supplier)
        .filter(
            SupplierProduct.archived_at.is_(None),
            SupplierProduct.name.isnot(
                None
            ),  # Only include products with populated name
        )
    )

    if include_zero_stock:
        query = query.filter(SupplierProduct.stock >= 0)
    else:
        query = query.filter(SupplierProduct.stock >= min_stock)

    # Add sorting
    if sort_by == "stock":
        order_field = SupplierProduct.stock
    elif sort_by == "cost":
        order_field = SupplierProduct.cost
    elif sort_by == "last_updated":
        order_field = SupplierProduct.last_updated
    elif sort_by == "name":
        order_field = SupplierProduct.name
    elif sort_by == "supplier":
        order_field = Supplier.name
    elif sort_by == "total_value":
        # For total_value, calculate stock * cost
        order_field = SupplierProduct.stock * SupplierProduct.cost
    else:
        order_field = SupplierProduct.name  # Default fallback

    # Apply sort direction
    if sort_order.lower() == "desc":
        query = query.order_by(order_field.desc())
    else:
        query = query.order_by(order_field.asc())

    total = query.count()
    supplier_products = query.offset(offset).limit(limit).all()

    stock_data = []
    for sp in supplier_products:
        total_value = None
        if sp.stock and sp.cost:
            total_value = float(sp.stock * sp.cost)

        stock_data.append(
            {
                "id": sp.id,  # supplier_product id (for updates)
                "name": sp.name,
                "sku": sp.sku,
                "supplier_id": sp.supplier_id,
                "supplier_name": sp.supplier.name if sp.supplier else "Unknown",
                "unit": sp.unit or "PIEZA",
                "stock": sp.stock,
                "price": (
                    float(sp.cost) if sp.cost else None
                ),  # Using cost as price for now
                "currency": sp.currency or "MXN",
                "total_value": total_value,
                "last_updated": sp.last_updated,
            }
        )

    return {
        "success": True,
        "data": {
            "products": stock_data,
            "total": total,
            "offset": offset,
            "limit": limit,
        },
        "error": None,
        "message": None,
    }


# GET /products/{product_id} - PUBLIC for quotation web app
@router.get("/{product_id}")
def get_product(
    product_id: int, include_archived: bool = False, db: Session = Depends(get_db)
):
    query = db.query(Product).filter(Product.id == product_id)

    # Filter out archived records by default
    if not include_archived:
        query = query.filter(Product.archived_at.is_(None))

    product = query.first()
    if product is None:
        return {
            "success": False,
            "data": None,
            "error": "Product not found",
            "message": None,
        }

    # Get currency for calculated prices or check supplier currencies for manual prices
    calculated_currency = None
    if product.price is None and product.calculated_price is not None:
        # Try to get currency for calculated price
        price_currency = calculate_product_price_with_currency(product, db)
        if price_currency:
            _, calculated_currency = price_currency
    elif product.price is not None:
        # For manual prices, check if there are suppliers with different currencies
        # Get the currency of the lowest-cost supplier
        lowest_cost_currency = get_lowest_supplier_cost_with_currency(product.id, db)
        if lowest_cost_currency:
            _, calculated_currency = lowest_cost_currency
        else:
            # If no suppliers, default to MXN
            calculated_currency = "MXN"

    data = {
        "id": product.id,
        "name": product.name,
        "description": product.description,
        "category_id": product.category_id,
        "base_sku": product.base_sku,
        "iva": product.iva,
        "unit": product.unit.value if product.unit else None,
        "package_size": product.package_size,
        "sku": product.sku,
        "price": (
            float(product.price)
            if product.price is not None
            else (
                float(product.calculated_price)
                if product.calculated_price is not None
                else None
            )
        ),
        "stock": product.stock,
        "specifications": product.specifications,
        "images": presigned_image_urls(product.images),
        "storefront_title": product.storefront_title,
        "storefront_description": product.storefront_description,
        "online_sale": product.online_sale,
        "default_margin": (
            float(product.default_margin)
            if product.default_margin is not None
            else None
        ),
        "calculated_price": (
            float(product.calculated_price)
            if product.calculated_price is not None
            else None
        ),
        "is_calculated_price": product.price is None
        and product.calculated_price is not None,
        "price_from_sheet": bool(sheet_priced_ids(db, [product.id])),
        "currency": calculated_currency,  # Currency of the calculated price
        "embedded": product.embedded,
        "is_active": product.is_active,
        "archived_at": product.archived_at,
        "created_at": product.created_at,
        "last_updated": product.last_updated,
    }

    return {"success": True, "data": data, "error": None, "message": None}


# POST /products - REQUIRES AUTHENTICATION for admin operations
# DEPRECATED: This endpoint creates records in the old Product table. New implementations should use POST /supplier-products
# Kept for backward compatibility with existing production app
@router.post("/")
@router.post("")  # Handle both /products and /products/ explicitly
def create_product(
    product: ProductCreate,
    db: Session = Depends(get_db),
    user: dict = Depends(verify_google_token),
):
    check_product_limits(product.model_dump())

    # Check for duplicate SKU
    existing = db.query(Product).filter(Product.sku == product.sku).first()
    if existing:
        return {
            "success": False,
            "data": None,
            "error": "Product with this SKU already exists",
            "message": None,
        }

    db_product = Product(**product.model_dump())
    db.add(db_product)
    db.commit()
    db.refresh(db_product)

    data = {
        "id": db_product.id,
        "name": db_product.name,
        "description": db_product.description,
        "category_id": db_product.category_id,
        "base_sku": db_product.base_sku,
        "iva": db_product.iva,
        "unit": db_product.unit.value if db_product.unit else None,
        "package_size": db_product.package_size,
        "sku": db_product.sku,
        "price": float(db_product.price) if db_product.price is not None else None,
        "stock": db_product.stock,
        "specifications": db_product.specifications,
        "default_margin": (
            float(db_product.default_margin)
            if db_product.default_margin is not None
            else None
        ),
        "is_active": db_product.is_active,
        "archived_at": db_product.archived_at,
        "created_at": db_product.created_at,
        "last_updated": db_product.last_updated,
    }
    return {"success": True, "data": data, "error": None, "message": None}


# PUT /products/{product_id} - REQUIRES AUTHENTICATION for admin operations
# DEPRECATED: This endpoint updates records in the old Product table. New implementations should use PUT /supplier-products/{id}
# Kept for backward compatibility with existing production app
@router.put("/{product_id}")
def update_product(
    product_id: int,
    product: ProductUpdate,
    db: Session = Depends(get_db),
    user: dict = Depends(verify_google_token),
):
    db_product = db.query(Product).filter(Product.id == product_id).first()
    if db_product is None:
        return {
            "success": False,
            "data": None,
            "error": "Product not found",
            "message": None,
        }

    # Check for duplicate SKU if sku is being updated
    if product.sku and product.sku != db_product.sku:
        existing = db.query(Product).filter(Product.sku == product.sku).first()
        if existing:
            return {
                "success": False,
                "data": None,
                "error": "Product with this SKU already exists",
                "message": None,
            }

    changes = product.model_dump(exclude_unset=True)
    check_product_limits(changes)
    sheet_priced = bool({"price", "default_margin"} & changes.keys()) and bool(
        sheet_priced_ids(db, [db_product.id])
    )
    if sheet_priced and changes.get("default_margin") is not None:
        margin = float(db_product.default_margin or 0)
        if abs(float(changes["default_margin"]) - margin) >= 0.00005:
            raise HTTPException(status_code=409, detail=SHEET_MARGIN_LOCKED)
    if "price" in changes and sheet_priced:
        current = float(db_product.price) if db_product.price is not None else None
        new = changes["price"]
        # The full edit form re-sends the unchanged price: only a real change is refused.
        if new is None or current is None or abs(float(new) - current) >= 0.005:
            raise HTTPException(status_code=409, detail=SHEET_PRICE_LOCKED)

    for key, value in changes.items():
        if key == "storefront_title" and value is not None:
            # Blank clears the override so the store keeps its own title.
            value = " ".join(value.split())[:200] or None
        if key == "storefront_description" and value is not None:
            value = store_description(value)
        setattr(db_product, key, value)

    db.commit()
    db.refresh(db_product)

    data = {
        "id": db_product.id,
        "name": db_product.name,
        "description": db_product.description,
        "category_id": db_product.category_id,
        "base_sku": db_product.base_sku,
        "iva": db_product.iva,
        "unit": db_product.unit.value if db_product.unit else None,
        "package_size": db_product.package_size,
        "sku": db_product.sku,
        "price": float(db_product.price) if db_product.price is not None else None,
        "stock": db_product.stock,
        "specifications": db_product.specifications,
        "default_margin": (
            float(db_product.default_margin)
            if db_product.default_margin is not None
            else None
        ),
        "is_active": db_product.is_active,
        "archived_at": db_product.archived_at,
        "created_at": db_product.created_at,
        "last_updated": db_product.last_updated,
        "storefront_title": db_product.storefront_title,
        "storefront_description": db_product.storefront_description,
        "online_sale": db_product.online_sale,
    }
    return {"success": True, "data": data, "error": None, "message": None}


def _live_product_or_404(product_id: int, db: Session) -> Product:
    db_product = (
        db.query(Product)
        .filter(Product.id == product_id, Product.archived_at.is_(None))
        .first()
    )
    if db_product is None:
        raise HTTPException(status_code=404, detail="Product not found")
    return db_product


# PUT /products/{product_id}/online-sale - "Vender en línea" on todoparaelcampo.com.mx
@router.put("/{product_id}/online-sale")
def update_product_online_sale(
    product_id: int,
    online_sale: OnlineSaleUpdate,
    db: Session = Depends(get_db),
    user: dict = Depends(verify_google_token),
):
    db_product = _live_product_or_404(product_id, db)
    # Replace the whole object (a new dict, so SQLAlchemy sees the JSON change),
    # but keep the «Confirmar precio» answer: it belongs to a price, not to these
    # settings.
    confirmed = (db_product.online_sale or {}).get("confirmed_price")
    db_product.online_sale = {
        **online_sale.model_dump(),
        **({"confirmed_price": confirmed} if confirmed is not None else {}),
        "updated_by": (user or {}).get("email"),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    db.commit()
    db.refresh(db_product)
    return {"id": db_product.id, "online_sale": db_product.online_sale}


class ConfirmPrice(BaseModel):
    price: float
    # What the price is for. Optional only so an admin tab opened before
    # 2026-12-24 gets told to reload instead of a bare 422.
    unit_label: Optional[
        Annotated[
            str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)
        ]
    ] = None
    min_qty: Optional[int] = Field(default=None, ge=1, le=9999)
    max_qty: Optional[int] = Field(default=None, ge=1, le=9999)


# PUT /products/{product_id}/confirm-price - «Confirmar precio»: the store sync
# holds a price more than 5x away from the published one until someone says yes
# to that exact price (online_sale.confirmed_price). A later price needs its own.
# The yes includes the unit: a jump that big is usually a box or roll price on a
# page that sells by the piece or metre (8 of the 9 held on 2026-12-24).
@router.put("/{product_id}/confirm-price")
def confirm_product_price(
    product_id: int,
    body: ConfirmPrice,
    db: Session = Depends(get_db),
    user: dict = Depends(verify_google_token),
):
    db_product = _live_product_or_404(product_id, db)
    if not db_product.online_sale:
        raise HTTPException(
            status_code=409, detail="Primero prende «Vender en línea» en este producto."
        )
    current = float(db_product.price) if db_product.price is not None else None
    if current is None or abs(current - body.price) >= 0.005:
        raise HTTPException(
            status_code=409,
            detail="El precio cambió desde que abriste la página. Recárgala y revísalo.",
        )
    if body.unit_label is None:
        raise HTTPException(
            status_code=409,
            detail="Recarga la página: ahora se elige si el precio es por pieza, caja o rollo antes de confirmarlo.",
        )
    sale = db_product.online_sale
    min_qty = body.min_qty if body.min_qty is not None else sale.get("min_qty")
    max_qty = body.max_qty if body.max_qty is not None else sale.get("max_qty")
    if min_qty is not None and max_qty is not None and min_qty > max_qty:
        raise HTTPException(
            status_code=400,
            detail="La cantidad mínima no puede ser mayor que la máxima.",
        )
    email = (user or {}).get("email")
    db_product.online_sale = {
        **sale,
        "unit_label": body.unit_label,
        "min_qty": min_qty,
        "max_qty": max_qty,
        "confirmed_price": current,
        "confirmed_by": email,
        "updated_by": email,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    db.commit()
    db.refresh(db_product)
    return {"id": db_product.id, "online_sale": db_product.online_sale}


# DELETE /products/{product_id}/online-sale - back to "never configured" (NULL),
# so the storefront sync falls back to its own config for this product.
@router.delete("/{product_id}/online-sale")
def clear_product_online_sale(
    product_id: int,
    db: Session = Depends(get_db),
    user: dict = Depends(verify_google_token),
):
    db_product = _live_product_or_404(product_id, db)
    db_product.online_sale = None
    db.commit()
    db.refresh(db_product)
    return {"id": db_product.id, "online_sale": None}


# SupplierProduct endpoints - ALL REQUIRE AUTHENTICATION for admin operations
@router.post("/supplier-product/", response_model=SupplierProductResponse)
@router.post(
    "/supplier-products", response_model=SupplierProductResponse
)  # Add plural endpoint for frontend compatibility
def create_supplier_product(
    supplier_product: SupplierProductCreate,
    db: Session = Depends(get_db),
    user: dict = Depends(verify_google_token),
):
    # Verify supplier and product exist
    supplier = (
        db.query(Supplier).filter(Supplier.id == supplier_product.supplier_id).first()
    )
    product = (
        db.query(Product).filter(Product.id == supplier_product.product_id).first()
    )

    if not supplier or not product:
        raise HTTPException(status_code=404, detail="Supplier or Product not found")

    db_supplier_product = SupplierProduct(**supplier_product.model_dump())
    db.add(db_supplier_product)
    db.commit()
    db.refresh(db_supplier_product)
    return db_supplier_product


@router.get("/supplier-product/debug")
def debug_supplier_products(db: Session = Depends(get_db)):
    """Debug endpoint to check supplier-product relationships"""
    supplier_products = db.query(SupplierProduct).all()
    products = db.query(Product).all()
    suppliers = db.query(Supplier).all()

    return {
        "total_supplier_products": len(supplier_products),
        "total_products": len(products),
        "total_suppliers": len(suppliers),
        "supplier_products": [
            {
                "id": sp.id,
                "supplier_id": sp.supplier_id,
                "product_id": sp.product_id,
                "cost": float(sp.cost) if sp.cost else None,
                "stock": sp.stock,
                "lead_time_days": sp.lead_time_days,
                "is_active": sp.is_active,
            }
            for sp in supplier_products
        ],
        "products_sample": [
            {
                "id": p.id,
                "name": p.name,
                "sku": p.sku,
                "price": float(p.price) if p.price else None,
            }
            for p in products[:5]  # First 5 products
        ],
        "suppliers_sample": [
            {"id": s.id, "name": s.name} for s in suppliers[:5]  # First 5 suppliers
        ],
    }


@router.get("/supplier-product/")
def get_supplier_products(
    include_archived: bool = False,
    skip: int = 0,
    limit: int = 100,
    db: Session = Depends(get_db),
):
    query = db.query(SupplierProduct)

    # Filter out archived records by default
    if not include_archived:
        query = query.filter(SupplierProduct.archived_at.is_(None))

    supplier_products = query.offset(skip).limit(limit).all()

    # Convert to the same format as other endpoints
    data = [
        {
            "id": sp.id,
            "supplier_id": sp.supplier_id,
            "product_id": sp.product_id,
            "supplier_sku": sp.supplier_sku,
            "cost": float(sp.cost) if sp.cost is not None else None,
            "stock": sp.stock,
            "lead_time_days": sp.lead_time_days,
            "is_active": sp.is_active,
            "notes": sp.notes,
            "archived_at": sp.archived_at,
            "created_at": sp.created_at,
            "last_updated": sp.last_updated,
        }
        for sp in supplier_products
    ]
    return data


@router.get(
    "/{product_id}/supplier-products", response_model=List[SupplierProductResponse]
)
def get_supplier_products_by_product(
    product_id: int, include_archived: bool = False, db: Session = Depends(get_db)
):
    """Get all supplier-product relationships for a specific product"""
    # Verify product exists
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    query = db.query(SupplierProduct).filter(SupplierProduct.product_id == product_id)

    # Filter out archived records by default
    if not include_archived:
        query = query.filter(SupplierProduct.archived_at.is_(None))

    supplier_products = query.all()
    return supplier_products


@router.get(
    "/supplier-product/{supplier_product_id}", response_model=SupplierProductResponse
)
def get_supplier_product(
    supplier_product_id: int,
    include_archived: bool = False,
    db: Session = Depends(get_db),
    user: dict = Depends(verify_google_token),
):
    query = db.query(SupplierProduct).filter(SupplierProduct.id == supplier_product_id)

    # Filter out archived records by default
    if not include_archived:
        query = query.filter(SupplierProduct.archived_at.is_(None))

    supplier_product = query.first()
    if supplier_product is None:
        raise HTTPException(status_code=404, detail="Supplier Product not found")
    return supplier_product


@router.put(
    "/supplier-product/{supplier_product_id}", response_model=SupplierProductResponse
)
def update_supplier_product(
    supplier_product_id: int,
    supplier_product: SupplierProductUpdate,
    db: Session = Depends(get_db),
    user: dict = Depends(verify_google_token),
):
    db_supplier_product = (
        db.query(SupplierProduct)
        .filter(SupplierProduct.id == supplier_product_id)
        .first()
    )
    if db_supplier_product is None:
        raise HTTPException(status_code=404, detail="Supplier Product not found")

    for key, value in supplier_product.model_dump(exclude_unset=True).items():
        setattr(db_supplier_product, key, value)

    db.commit()
    db.refresh(db_supplier_product)
    return db_supplier_product


# Update shipping info for supplier product (from balance page)
@router.patch(
    "/supplier-product/{supplier_product_id}/shipping",
    response_model=SupplierProductResponse,
)
def update_supplier_product_shipping(
    supplier_product_id: int,
    shipping_data: dict,
    db: Session = Depends(get_db),
    user: dict = Depends(verify_google_token),
):
    """Update shipping method and costs for a supplier product"""
    db_supplier_product = (
        db.query(SupplierProduct)
        .filter(SupplierProduct.id == supplier_product_id)
        .first()
    )
    if db_supplier_product is None:
        raise HTTPException(status_code=404, detail="Supplier Product not found")

    # Update shipping method
    if "shipping_method" in shipping_data:
        db_supplier_product.shipping_method = shipping_data["shipping_method"]

    # Update shipping costs based on method
    if shipping_data.get("shipping_method") == "DIRECT":
        if "shipping_cost_direct" in shipping_data:
            db_supplier_product.shipping_cost_direct = shipping_data[
                "shipping_cost_direct"
            ]
        # Reset stage costs when switching to DIRECT
        db_supplier_product.shipping_stage1_cost = 0.0
        db_supplier_product.shipping_stage2_cost = 0.0
        db_supplier_product.shipping_stage3_cost = 0.0
        db_supplier_product.shipping_stage4_cost = 0.0
    elif shipping_data.get("shipping_method") == "OCURRE":
        # Update stage costs
        if "shipping_stage1_cost" in shipping_data:
            db_supplier_product.shipping_stage1_cost = shipping_data[
                "shipping_stage1_cost"
            ]
        if "shipping_stage2_cost" in shipping_data:
            db_supplier_product.shipping_stage2_cost = shipping_data[
                "shipping_stage2_cost"
            ]
        if "shipping_stage3_cost" in shipping_data:
            db_supplier_product.shipping_stage3_cost = shipping_data[
                "shipping_stage3_cost"
            ]
        if "shipping_stage4_cost" in shipping_data:
            db_supplier_product.shipping_stage4_cost = shipping_data[
                "shipping_stage4_cost"
            ]
        # Reset direct cost when switching to OCURRE
        db_supplier_product.shipping_cost_direct = 0.0

    # Update shipping notes if provided
    if "shipping_notes" in shipping_data:
        db_supplier_product.shipping_notes = shipping_data["shipping_notes"]

    db.commit()
    db.refresh(db_supplier_product)
    return db_supplier_product


# Get supplier product by supplier_id and product_id
@router.get(
    "/supplier-product/by-relationship/{supplier_id}/{product_id}",
    response_model=SupplierProductResponse,
)
def get_supplier_product_by_relationship(
    supplier_id: int,
    product_id: int,
    db: Session = Depends(get_db),
    user: dict = Depends(verify_google_token),
):
    """Get supplier product by supplier_id and product_id"""
    supplier_product = (
        db.query(SupplierProduct)
        .filter(
            SupplierProduct.supplier_id == supplier_id,
            SupplierProduct.product_id == product_id,
            SupplierProduct.archived_at.is_(None),
        )
        .first()
    )

    if supplier_product is None:
        raise HTTPException(
            status_code=404, detail="Supplier Product relationship not found"
        )

    return supplier_product


# Archive/Unarchive endpoints for Products
# DEPRECATED: This endpoint archives records in the old Product table. New implementations should use PATCH /supplier-products/{id}/archive
# Kept for backward compatibility with existing production app
@router.patch("/{product_id}/archive")
def archive_product(
    product_id: int,
    db: Session = Depends(get_db),
    user: dict = Depends(verify_google_token),
):
    """Archive a product (soft delete) - DEPRECATED"""
    db_product = db.query(Product).filter(Product.id == product_id).first()
    if db_product is None:
        return {
            "success": False,
            "data": None,
            "error": "Product not found",
            "message": None,
        }

    db_product.archived_at = datetime.utcnow()
    db.commit()
    db.refresh(db_product)

    return {
        "success": True,
        "data": {"id": product_id, "archived_at": db_product.archived_at},
        "error": None,
        "message": "Product archived successfully",
    }


# DEPRECATED: This endpoint unarchives records in the old Product table. New implementations should use PATCH /supplier-products/{id}/unarchive
# Kept for backward compatibility with existing production app
@router.patch("/{product_id}/unarchive")
def unarchive_product(
    product_id: int,
    db: Session = Depends(get_db),
    user: dict = Depends(verify_google_token),
):
    """Unarchive a product (restore from soft delete) - DEPRECATED"""
    db_product = db.query(Product).filter(Product.id == product_id).first()
    if db_product is None:
        return {
            "success": False,
            "data": None,
            "error": "Product not found",
            "message": None,
        }

    db_product.archived_at = None
    db.commit()
    db.refresh(db_product)

    return {
        "success": True,
        "data": {"id": product_id, "archived_at": None},
        "error": None,
        "message": "Product restored successfully",
    }


# Archive/Unarchive endpoints for SupplierProducts
@router.patch("/supplier-product/{supplier_product_id}/archive")
def archive_supplier_product(
    supplier_product_id: int,
    db: Session = Depends(get_db),
    user: dict = Depends(verify_google_token),
):
    """Archive a supplier-product relationship (soft delete)"""
    db_supplier_product = (
        db.query(SupplierProduct)
        .filter(SupplierProduct.id == supplier_product_id)
        .first()
    )
    if db_supplier_product is None:
        raise HTTPException(status_code=404, detail="Supplier Product not found")

    db_supplier_product.archived_at = datetime.utcnow()
    db.commit()
    db.refresh(db_supplier_product)

    return {
        "success": True,
        "data": {
            "id": supplier_product_id,
            "archived_at": db_supplier_product.archived_at,
        },
        "error": None,
        "message": "Supplier Product archived successfully",
    }


@router.patch("/supplier-product/{supplier_product_id}/unarchive")
def unarchive_supplier_product(
    supplier_product_id: int,
    db: Session = Depends(get_db),
    user: dict = Depends(verify_google_token),
):
    """Unarchive a supplier-product relationship (restore from soft delete)"""
    db_supplier_product = (
        db.query(SupplierProduct)
        .filter(SupplierProduct.id == supplier_product_id)
        .first()
    )
    if db_supplier_product is None:
        raise HTTPException(status_code=404, detail="Supplier Product not found")

    db_supplier_product.archived_at = None
    db.commit()
    db.refresh(db_supplier_product)

    return {
        "success": True,
        "data": {"id": supplier_product_id, "archived_at": None},
        "error": None,
        "message": "Supplier Product restored successfully",
    }


# Stock Management Endpoints


class StockUpdateItem(BaseModel):
    product_id: int
    stock: int
    price: Optional[float] = None


class BulkStockUpdate(BaseModel):
    updates: List[StockUpdateItem]


class StockResponse(BaseModel):
    id: int
    name: str
    sku: str
    unit: str
    stock: int
    price: Optional[float]
    total_value: Optional[float]
    last_updated: Optional[datetime]


@router.patch("/{product_id}/stock")
def update_product_stock(
    product_id: int,
    stock: int,
    price: Optional[float] = None,
    db: Session = Depends(get_db),
    user: dict = Depends(verify_google_token),
):
    """Update stock level for a supplier product (product_id is now supplier_product.id)"""
    # Query SupplierProduct instead of Product
    db_supplier_product = (
        db.query(SupplierProduct).filter(SupplierProduct.id == product_id).first()
    )
    if db_supplier_product is None:
        return {
            "success": False,
            "data": None,
            "error": "Supplier product not found",
            "message": None,
        }

    db_supplier_product.stock = stock
    if price is not None:
        db_supplier_product.cost = price  # Update cost instead of price
    db_supplier_product.last_updated = datetime.utcnow()

    db.commit()
    db.refresh(db_supplier_product)

    total_value = None
    if db_supplier_product.stock and db_supplier_product.cost:
        total_value = float(db_supplier_product.stock * db_supplier_product.cost)

    return {
        "success": True,
        "data": {
            "id": db_supplier_product.id,
            "name": db_supplier_product.name,
            "sku": db_supplier_product.sku,
            "stock": db_supplier_product.stock,
            "price": (
                float(db_supplier_product.cost) if db_supplier_product.cost else None
            ),
            "total_value": total_value,
            "last_updated": db_supplier_product.last_updated,
        },
        "error": None,
        "message": "Stock updated successfully",
    }


@router.post("/stock/bulk-update")
def bulk_update_stock(
    bulk_update: BulkStockUpdate,
    db: Session = Depends(get_db),
    user: dict = Depends(verify_google_token),
):
    """Update stock levels for multiple supplier products"""
    updated_products = []
    errors = []

    for update_item in bulk_update.updates:
        try:
            # Query SupplierProduct instead of Product
            db_supplier_product = (
                db.query(SupplierProduct)
                .filter(SupplierProduct.id == update_item.product_id)
                .first()
            )
            if db_supplier_product is None:
                errors.append(
                    f"Supplier product with ID {update_item.product_id} not found"
                )
                continue

            db_supplier_product.stock = update_item.stock
            if update_item.price is not None:
                db_supplier_product.cost = (
                    update_item.price
                )  # Update cost instead of price
            db_supplier_product.last_updated = datetime.utcnow()

            updated_products.append(
                {
                    "id": db_supplier_product.id,
                    "name": db_supplier_product.name,
                    "sku": db_supplier_product.sku,
                    "stock": db_supplier_product.stock,
                    "price": (
                        float(db_supplier_product.cost)
                        if db_supplier_product.cost
                        else None
                    ),
                }
            )
        except Exception as e:
            errors.append(
                f"Error updating supplier product {update_item.product_id}: {str(e)}"
            )

    db.commit()

    return {
        "success": len(errors) == 0,
        "data": {
            "updated_products": updated_products,
            "updated_count": len(updated_products),
            "errors": errors,
        },
        "error": None if len(errors) == 0 else "Some updates failed",
        "message": f"Updated {len(updated_products)} supplier products successfully",
    }
