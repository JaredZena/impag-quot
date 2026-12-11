from sqlalchemy import (
    Column,
    Integer,
    SmallInteger,
    String,
    DateTime,
    Float,
    ForeignKey,
    create_engine,
    Boolean,
    Text,
    Numeric,
    JSON,
    Enum,
    Date,
    Index,
    UniqueConstraint,
    text,
)
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, relationship
from datetime import datetime
from config import database_url
from urllib.parse import urlparse, parse_qs, urlencode
from sqlalchemy.sql import func
from pgvector.sqlalchemy import Vector
import enum
import os

Base = declarative_base()


class ProductUnit(enum.Enum):
    PIEZA = "PIEZA"
    ROLLO = "ROLLO"
    METRO = "METRO"
    KG = "KG"
    PAQUETE = "PAQUETE"
    KIT = "KIT"
    CAJA = "CAJA"


class Supplier(Base):
    __tablename__ = "supplier"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, index=True)
    common_name = Column(
        String, nullable=True
    )  # Common name or trading name of the supplier
    legal_name = Column(String, nullable=True)  # Legal/registered name of the supplier
    rfc = Column(
        String, index=True, nullable=True
    )  # RFC is optional and indexed for faster lookups
    description = Column(Text, nullable=True)
    contact_name = Column(String, nullable=True)  # Full name of the contact person
    contact_common_name = Column(
        String, nullable=True
    )  # Common name/nickname of the contact person
    email = Column(String, nullable=True)
    phone = Column(String, nullable=True)
    address = Column(String, nullable=True)
    website_url = Column(String, nullable=True)  # Website URL of the supplier
    embedded = Column(
        Boolean, default=False, nullable=False
    )  # Whether this supplier has been embedded to embeddings database
    embedding = Column(Vector(1536))  # Embedding vector for semantic search
    archived_at = Column(
        DateTime(timezone=True), nullable=True
    )  # Soft delete timestamp
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    last_updated = Column(DateTime(timezone=True), onupdate=func.now())

    products = relationship("SupplierProduct", back_populates="supplier")


class ProductCategory(Base):
    __tablename__ = "product_category"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    slug = Column(String(100), unique=True, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    last_updated = Column(DateTime(timezone=True), onupdate=func.now())

    products = relationship("Product", back_populates="category")


class Product(Base):
    __tablename__ = "product"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, index=True)
    description = Column(Text, nullable=True)
    base_sku = Column(String(50), nullable=True)
    category_id = Column(Integer, ForeignKey("product_category.id"))
    # Prod's column type is `product_unit`; a stray `productunit` type also
    # exists but no column uses it. New units go into product_unit.
    unit = Column(
        Enum(ProductUnit, name="product_unit"),
        nullable=False,
        default=ProductUnit.PIEZA,
    )
    package_size = Column(
        Integer, nullable=True
    )  # Number of units in a package (e.g., 1000 pieces per package)
    iva = Column(Boolean, default=True)
    # New columns from ProductVariant
    sku = Column(String(100), unique=True, nullable=False)
    price = Column(Numeric(10, 2), nullable=True)
    stock = Column(Integer, default=0)
    specifications = Column(JSON, nullable=True)
    images = Column(
        JSON, nullable=True
    )  # list of R2 object keys, display order, first = primary
    storefront_title = Column(
        String(200), nullable=True
    )  # Customer-facing name on todoparaelcampo.com.mx; NULL keeps the store's own title
    storefront_description = Column(
        Text, nullable=True
    )  # "Especificaciones en la página": one page row per line (Título:, Clave: valor, - viñeta); NULL keeps the page's own description
    online_sale = Column(
        JSON, nullable=True
    )  # "Vender en línea" switch set in the admin; NULL = never configured (storefront sync uses its own config)
    default_margin = Column(
        Numeric(5, 4), nullable=True
    )  # Default margin as decimal (0.25 = 25%)
    calculated_price = Column(
        Numeric(10, 2), nullable=True
    )  # Cached calculated price for performance
    calculated_price_updated_at = Column(
        DateTime(timezone=True), nullable=True
    )  # When calculated price was last updated
    embedded = Column(
        Boolean, default=False, nullable=False
    )  # Whether this product has been embedded to embeddings database
    is_active = Column(Boolean, default=True, nullable=False)
    archived_at = Column(
        DateTime(timezone=True), nullable=True
    )  # Soft delete timestamp
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    last_updated = Column(DateTime(timezone=True), onupdate=func.now())

    category = relationship("ProductCategory", back_populates="products")
    supplier_products = relationship("SupplierProduct", back_populates="product")


class StorefrontPageVisibility(Base):
    """«Mostrar en la tienda» switch set in the admin, one row per page of
    todoparaelcampo.com.mx (its storefront handle). Only the store knows its
    pages, so a handle may have no backend product at all. hidden=True drops
    the page from the store on the next publish; no row (or hidden=False) =
    shown. Read by the storefront sync through GET /storefront/visibility."""

    __tablename__ = "storefront_page_visibility"

    handle = Column(String(255), primary_key=True)
    hidden = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    note = Column(Text, nullable=True)  # why it was hidden ("ya no lo manejamos")
    updated_by = Column(String(255), nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class StorefrontPageLink(Base):
    """«Ligar producto» set in the admin: which backend product prices a page of
    todoparaelcampo.com.mx (its storefront handle). Wins over the storefront's
    name-matched scripts/product-mapping.json on the next publish.
    product_id NULL = the admin says the page has no product in the system
    (a wrong automatic match removed). No row = the mapping file decides.
    Read by the storefront sync through GET /storefront/links."""

    __tablename__ = "storefront_page_link"

    handle = Column(String(255), primary_key=True)
    product_id = Column(
        Integer, ForeignKey("product.id", ondelete="CASCADE"), nullable=True
    )
    updated_by = Column(String(255), nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    product = relationship("Product")


class StorefrontNewPage(Base):
    """«Nueva página» created in the admin: a page of todoparaelcampo.com.mx
    made from a backend product (its photo, price, name and description). The
    storefront sync adds the page on the next publish and keeps it while the
    row exists; deleting the row takes the page off on the next publish.
    Read by the sync through GET /storefront/new-pages."""

    __tablename__ = "storefront_new_page"

    handle = Column(String(255), primary_key=True)
    product_id = Column(
        Integer, ForeignKey("product.id", ondelete="CASCADE"), nullable=False
    )
    category_slug = Column(String(100), nullable=False)
    created_by = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    product = relationship("Product")


class StorefrontPageCategory(Base):
    """«Colección» picked in the admin for an existing page of
    todoparaelcampo.com.mx (Hernán 11-26: a page filed in the wrong
    collection needed a developer to move it). The storefront sync re-files
    the page on the next publish. Pages made with «Nueva página» keep their
    collection in storefront_new_page instead. Read by the sync through
    GET /storefront/page-categories."""

    __tablename__ = "storefront_page_category"

    handle = Column(String(255), primary_key=True)
    category_slug = Column(String(100), nullable=False)
    updated_by = Column(String(255), nullable=True)
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SupplierProduct(Base):
    __tablename__ = "supplier_product"

    # Mirrors the unique partial index that already exists in the production DB;
    # the SKU-uniquify logic in quotation_processor relies on it as a backstop.
    __table_args__ = (
        Index(
            "idx_supplier_product_supplier_sku",
            "supplier_id",
            "sku",
            unique=True,
            postgresql_where=text("sku IS NOT NULL AND archived_at IS NULL"),
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    supplier_id = Column(Integer, ForeignKey("supplier.id"))
    product_id = Column(
        Integer, ForeignKey("product.id", ondelete="CASCADE")
    )  # Keep for now, will be removed later

    # ===== Product columns (NEW - copied from Product table) =====
    name = Column(String, index=True, nullable=True)
    description = Column(Text, nullable=True)
    base_sku = Column(String(50), nullable=True)
    sku = Column(String(100), nullable=True)
    category_id = Column(Integer, ForeignKey("product_category.id"), nullable=True)
    unit = Column(String(50), nullable=True)  # Store as string for flexibility
    package_size = Column(Integer, nullable=True)
    iva = Column(Boolean, default=True, nullable=True)
    specifications = Column(JSON, nullable=True)
    # Note: No calculated_price columns - we'll calculate dynamically

    # ===== Supplier-specific columns (existing) =====
    supplier_sku = Column(String(100), nullable=True)
    cost = Column(Numeric(10, 2), nullable=True)
    default_margin = Column(
        Numeric(5, 4), nullable=True
    )  # Margin as decimal (0.25 = 25%). Formula: price = cost / (1 - margin)
    currency = Column(
        String(3), default="MXN", nullable=False
    )  # Currency of cost and shipping costs (MXN or USD)
    stock = Column(Integer, default=0)
    lead_time_days = Column(Integer, nullable=True)
    shipping_cost = Column(
        Numeric(10, 2), nullable=True
    )  # Legacy shipping cost (deprecated)
    shipping_cost_direct = Column(
        Numeric(10, 2), default=0.00, nullable=False
    )  # Direct shipping cost per unit
    shipping_method = Column(
        String(20), default="DIRECT", nullable=False
    )  # DIRECT or OCURRE shipping method
    shipping_stage1_cost = Column(Numeric(10, 2), default=0.00)  # Stage 1 shipping cost
    shipping_stage2_cost = Column(Numeric(10, 2), default=0.00)  # Stage 2 shipping cost
    shipping_stage3_cost = Column(Numeric(10, 2), default=0.00)  # Stage 3 shipping cost
    shipping_stage4_cost = Column(Numeric(10, 2), default=0.00)  # Stage 4 shipping cost
    shipping_notes = Column(Text, nullable=True)  # Shipping logistics notes
    embedded = Column(
        Boolean, default=False, nullable=False
    )  # Whether this supplier product has been embedded to embeddings database
    embedding = Column(Vector(1536))  # Embedding vector for semantic search
    is_active = Column(Boolean, default=True)
    notes = Column(Text, nullable=True)
    archived_at = Column(
        DateTime(timezone=True), nullable=True
    )  # Soft delete timestamp
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    last_updated = Column(DateTime(timezone=True), onupdate=func.now())

    supplier = relationship("Supplier", back_populates="products")
    product = relationship("Product", back_populates="supplier_products")
    category = relationship("ProductCategory", foreign_keys=[category_id])


class Kit(Base):
    __tablename__ = "kit"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(200), nullable=False)
    description = Column(Text, nullable=True)
    sku = Column(String(100), unique=True, nullable=False)
    price = Column(Numeric(10, 2), nullable=True)
    margin = Column(Numeric(5, 4), nullable=True)  # Margin as decimal (0.25 = 25%)
    is_active = Column(Boolean, default=True, nullable=False)
    archived_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    last_updated = Column(DateTime(timezone=True), onupdate=func.now())

    # Relationship to kit items
    items = relationship("KitItem", back_populates="kit", cascade="all, delete-orphan")


class KitItem(Base):
    __tablename__ = "kit_item"

    id = Column(Integer, primary_key=True, index=True)
    kit_id = Column(Integer, ForeignKey("kit.id", ondelete="CASCADE"))
    product_id = Column(
        Integer, ForeignKey("product.id", ondelete="CASCADE")
    )  # Keep for backward compatibility
    supplier_product_id = Column(
        Integer, ForeignKey("supplier_product.id", ondelete="CASCADE")
    )  # NEW - primary reference
    quantity = Column(Integer, nullable=False, default=1)
    unit_price = Column(Numeric(10, 2), nullable=True)  # Optional override price
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    kit = relationship("Kit", back_populates="items")
    product = relationship("Product")  # Keep for backward compatibility
    supplier_product = relationship("SupplierProduct")  # NEW - primary relationship


class Balance(Base):
    __tablename__ = "balance"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(200), nullable=False)
    description = Column(Text, nullable=True)
    balance_type = Column(
        String(20), default="QUOTATION", nullable=False
    )  # QUOTATION, COMPARISON, ANALYSIS
    total_amount = Column(Numeric(12, 2), nullable=True)
    currency = Column(String(3), default="MXN", nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    archived_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    last_updated = Column(DateTime(timezone=True), onupdate=func.now())

    # Relationship to balance items
    items = relationship(
        "BalanceItem", back_populates="balance", cascade="all, delete-orphan"
    )


class BalanceItem(Base):
    __tablename__ = "balance_item"

    id = Column(Integer, primary_key=True, index=True)
    balance_id = Column(Integer, ForeignKey("balance.id", ondelete="CASCADE"))
    product_id = Column(
        Integer, ForeignKey("product.id", ondelete="CASCADE")
    )  # Keep for backward compatibility
    supplier_id = Column(
        Integer, ForeignKey("supplier.id", ondelete="CASCADE")
    )  # Keep for backward compatibility
    supplier_product_id = Column(
        Integer, ForeignKey("supplier_product.id", ondelete="CASCADE")
    )  # NEW - primary reference
    quantity = Column(Integer, nullable=False, default=1)
    unit_price = Column(Numeric(10, 2), nullable=False)
    total_cost = Column(
        Numeric(10, 2), nullable=False
    )  # (unit_price + calculated_shipping) * quantity
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    balance = relationship("Balance", back_populates="items")
    product = relationship("Product")  # Keep for backward compatibility
    supplier = relationship("Supplier")  # Keep for backward compatibility
    supplier_product = relationship("SupplierProduct")  # NEW - primary relationship


# RAG Query tracking model
class Query(Base):
    __tablename__ = "query"

    id = Column(Integer, primary_key=True, index=True)
    query_text = Column(Text, nullable=False)
    response_text = Column(Text, nullable=False)
    complexity_tier = Column(String(20), nullable=True)
    user_email = Column(String(255), nullable=True)
    retrieved_chunk_ids = Column(
        JSON, nullable=True
    )  # Pinecone vector ids injected into the prompt
    latency_ms = Column(Integer, nullable=True)
    feedback = Column(SmallInteger, nullable=True)  # 1 = útil, -1 = no útil
    feedback_text = Column(Text, nullable=True)
    feedback_by = Column(String(255), nullable=True)
    feedback_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


# ── WhatsApp sales agent (human-in-the-loop) ─────────────────────────────────


class WAConversation(Base):
    __tablename__ = "wa_conversation"

    id = Column(Integer, primary_key=True, index=True)
    customer_phone = Column(
        String(20), nullable=False, unique=True, index=True
    )  # E.164
    customer_name = Column(String(200), nullable=True)  # from WhatsApp profile
    customer_id = Column(
        Integer,
        ForeignKey("customer.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    status = Column(String(20), default="active")  # active, archived
    last_message_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    messages = relationship(
        "WAMessage",
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="WAMessage.created_at",
    )


class WAMessage(Base):
    __tablename__ = "wa_message"

    id = Column(Integer, primary_key=True, index=True)
    conversation_id = Column(
        Integer,
        ForeignKey("wa_conversation.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    wa_message_id = Column(
        String(128), unique=True, nullable=True
    )  # WhatsApp's id (dedup inbound)
    direction = Column(String(10), nullable=False)  # inbound | outbound
    content = Column(Text, nullable=False)
    message_type = Column(
        String(20), default="text"
    )  # text, image, document, audio, template
    media_url = Column(String(500), nullable=True)
    status = Column(
        String(20), default="received"
    )  # received, draft, approved, sent, delivered, read, failed
    drafted_by = Column(String(20), nullable=True)  # ai | human
    approved_by = Column(String(255), nullable=True)  # operator email
    sent_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    conversation = relationship("WAConversation", back_populates="messages")


class WADraft(Base):
    __tablename__ = "wa_draft"

    id = Column(Integer, primary_key=True, index=True)
    conversation_id = Column(
        Integer,
        ForeignKey("wa_conversation.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    trigger_message_id = Column(
        Integer, ForeignKey("wa_message.id", ondelete="SET NULL"), nullable=True
    )
    draft_text = Column(Text, nullable=False)
    edited_text = Column(Text, nullable=True)  # operator's edit before sending
    ai_context = Column(
        Text, nullable=True
    )  # product context used (operator visibility)
    status = Column(
        String(20), default="pending", index=True
    )  # pending, approved, edited, rejected, sent, failed
    reviewed_by = Column(String(255), nullable=True)  # operator email
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


# ── Customer / lead master (phone-keyed spine) ───────────────────────────────


class Customer(Base):
    __tablename__ = "customer"

    id = Column(Integer, primary_key=True, index=True)
    display_name = Column(String(200), nullable=True)
    name_normalized = Column(
        String(200), nullable=True, index=True
    )  # fuzzy-merge key (future)
    phone_e164 = Column(String(20), unique=True, index=True)  # the clean machine key
    email = Column(String(255), nullable=True)
    rfc = Column(String(20), nullable=True)
    location = Column(String(300), nullable=True)
    source = Column(String(20), nullable=True)  # whatsapp | quote | manual
    first_seen_at = Column(DateTime(timezone=True), nullable=True)
    last_activity_at = Column(DateTime(timezone=True), nullable=True)
    has_purchased = Column(Boolean, default=False)
    tags = Column(
        JSON, nullable=True
    )  # list of lowercase slug strings, e.g. ["sembrando-vida"]
    created_at = Column(DateTime(timezone=True), server_default=func.now())


# ── Sales ledger (mirror of the VENTAS Google Sheet) ─────────────────────────


class Sale(Base):
    """One row of the VENTAS spreadsheet (operational snapshot, NOT accounting).

    Synced by services/sales_sync.py; keyed by (sheet_tab, source_row) so
    re-syncs upsert in place. Rows that fail parsing are kept but flagged
    quarantined=True with a quarantine_reason instead of being dropped.
    """

    __tablename__ = "sale"

    id = Column(Integer, primary_key=True, index=True)
    sheet_tab = Column(String(20), nullable=False)  # e.g. "VENTAS 2026"
    source_row = Column(Integer, nullable=False)  # 0-based row index in the tab
    sale_date = Column(Date, nullable=True, index=True)
    month_label = Column(String(20), nullable=True)  # raw "Mes" cell
    customer_name = Column(String(200), nullable=True)
    customer_id = Column(
        Integer,
        ForeignKey("customer.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    description = Column(Text, nullable=True)
    unit = Column(String(30), nullable=True)
    quantity = Column(Numeric(12, 2), nullable=True)
    unit_price = Column(Numeric(12, 2), nullable=True)
    amount = Column(Numeric(12, 2), nullable=True)  # IMPORTE
    concept = Column(String(100), nullable=True)  # 2025/2026 only
    # normalized lowercase: efectivo|transferencia|deposito|terminal|shopify
    payment_method = Column(String(30), nullable=True)
    delivery_place = Column(String(200), nullable=True)
    reference = Column(String(200), nullable=True)
    # NOTA DE COMPRA folio, normalized ("NOT-IMPAG-121225DGO-..." -> "121225DGO")
    folio = Column(String(40), nullable=True, index=True)
    delivery_status = Column(String(30), nullable=True)  # entregado|pendiente
    requires_invoice = Column(Boolean, nullable=True)  # SI=True NO=False N/A=None
    registered = Column(Boolean, nullable=True)  # same mapping
    quarantined = Column(Boolean, default=False, nullable=False)
    quarantine_reason = Column(String(200), nullable=True)
    imported_at = Column(DateTime(timezone=True), server_default=func.now())
    # ── *Venta* captured from WhatsApp (sheet_tab='WHATSAPP'; NULL elsewhere) ──
    paid_amount = Column(Numeric(12, 2), nullable=True)  # Σ anticipos/pagos
    pending_amount = Column(Numeric(12, 2), nullable=True)  # lo que aún debe
    # [{"label": "Anticipo 1", "amount": "40.00", "date": "2026-10-01", "method": "efectivo"}]
    payments = Column(JSON, nullable=True)
    quote_id = Column(
        Integer, ForeignKey("quote.id", ondelete="SET NULL"), nullable=True, index=True
    )  # the quote this sale closes
    notes = Column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint("sheet_tab", "source_row", name="uq_sale_tab_row"),
    )


class FollowupContact(Base):
    """One WhatsApp follow-up sent from the "Seguimiento del día" list on Hoy
    (services/seguimiento.py): who, why (open quote / last season's buyer /
    inactive customer) and how it went. Keyed by the folded customer name so
    the same person is not messaged twice from different lists."""

    __tablename__ = "followup_contact"

    id = Column(Integer, primary_key=True, index=True)
    contact_key = Column(String(200), nullable=False, index=True)
    customer_name = Column(String(200), nullable=False)
    phone = Column(String(30), nullable=True)
    kind = Column(String(20), nullable=False)  # cotizacion | temporada | inactivo
    quote_id = Column(
        Integer, ForeignKey("quote.id", ondelete="SET NULL"), nullable=True
    )
    # enviado | respondio | venta | no_interesa
    outcome = Column(String(20), nullable=False, default="enviado")
    message = Column(Text, nullable=True)
    created_by = Column(String(255), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at = Column(DateTime(timezone=True), nullable=True)


class SaleBalance(Base):
    """One tab of the BALANCES DE VENTA spreadsheet (per-sale cost breakdown).

    Synced by services/balance_sync.py; keyed by tab_title so re-syncs upsert
    in place. Revenue truth comes from joining the tab's folios against the
    sale ledger at sync time (the sheet's own "P. Venta" cells are sometimes
    stale); the sheet-side totals are kept for reconciliation display.
    """

    __tablename__ = "sale_balance"

    id = Column(Integer, primary_key=True, index=True)
    tab_title = Column(String(120), nullable=False, unique=True)
    folios = Column(JSON, nullable=True)  # normalized folio tokens from the title
    folio_month = Column(Date, nullable=True, index=True)  # 1st of the folio's MMYY
    customer_name = Column(String(200), nullable=True)
    item_count = Column(Integer, nullable=False, default=0)
    cost_subtotal = Column(Numeric(14, 2), nullable=True)  # supplier importe
    shipping_total = Column(Numeric(14, 2), nullable=True)
    cost_total = Column(Numeric(14, 2), nullable=True)  # authoritative cost
    sheet_sale_total = Column(Numeric(14, 2), nullable=True)
    sheet_profit = Column(Numeric(14, 2), nullable=True)
    ledger_revenue = Column(Numeric(14, 2), nullable=True)  # matched sale rows sum
    margin_amount = Column(Numeric(14, 2), nullable=True)  # ledger_revenue - cost
    margin_pct = Column(Numeric(7, 2), nullable=True)
    # reconciled | unverified | mismatch | no_ledger_match | orphan | duplicate
    match_status = Column(String(20), nullable=False, default="orphan", index=True)
    recon_delta = Column(Numeric(14, 2), nullable=True)  # sheet total - ledger
    items = Column(JSON, nullable=True)  # per-item cost/sale detail
    synced_at = Column(DateTime(timezone=True), server_default=func.now())


# ── Punto de Venta (POS) ──────────────────────────────────────────────────────


class PosSale(Base):
    """A point-of-sale ticket captured in the app (Punto de Venta).

    Source of truth for POS sales. Each item is ALSO projected as one row in
    the `sale` ledger (sheet_tab='POS', source_row=pos_sale_item.id) so the
    existing Ventas dashboard picks it up with zero frontend changes.
    """

    __tablename__ = "pos_sale"

    id = Column(Integer, primary_key=True, index=True)
    # NN + MMYY + BRANCH (e.g. "100826DGO"). Non-unique to match the ledger,
    # but the server-side counter guarantees uniqueness in practice.
    folio = Column(String(40), nullable=False, index=True)
    branch = Column(String(4), nullable=False, default="DGO")
    sale_date = Column(Date, nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    created_by = Column(String(120), nullable=True)  # user email
    # who made the sale (email); defaults to created_by at insert when not given
    vendedor = Column(String(120), nullable=True)
    customer_id = Column(
        Integer,
        ForeignKey("customer.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    customer_name = Column(String(200), nullable=True)  # snapshot at sale time
    customer_phone = Column(String(20), nullable=True)
    # canonical lowercase: efectivo|transferencia|deposito|terminal
    payment_method = Column(String(30), nullable=False)
    amount_tendered = Column(Numeric(12, 2), nullable=True)  # efectivo only
    change_given = Column(Numeric(12, 2), nullable=True)
    subtotal = Column(Numeric(12, 2), nullable=False)  # sum of pre-IVA bases
    iva_amount = Column(Numeric(12, 2), nullable=False)
    total = Column(Numeric(12, 2), nullable=False)  # IVA-included grand total
    # ── Cost snapshot / margin (admin-only; NEVER printed on the ticket) ──
    # Σ line_cost_mxn over lines with known cost (NULL when none known)
    cost_total = Column(Numeric(12, 2), nullable=True)
    # total - cost_total, ONLY set when cost_complete
    margin_amount = Column(Numeric(12, 2), nullable=True)
    # True iff EVERY line has a known MXN cost
    cost_complete = Column(Boolean, nullable=False, default=False)
    requires_invoice = Column(Boolean, nullable=False, default=False)
    # ── Factura (CFDI) details — free-form capture, no CFDI generation ──
    rfc = Column(String(20), nullable=True)
    razon_social = Column(String(200), nullable=True)
    uso_cfdi = Column(String(10), nullable=True)  # e.g. G01, G03, S01, P01
    cfdi_email = Column(String(255), nullable=True)
    delivery_place = Column(String(200), nullable=True)
    notes = Column(Text, nullable=True)
    # completada | cancelada
    status = Column(String(20), nullable=False, default="completada")
    cancelled_at = Column(DateTime(timezone=True), nullable=True)
    cancelled_by = Column(String(120), nullable=True)
    cancel_reason = Column(String(300), nullable=True)
    cash_session_id = Column(
        Integer,
        ForeignKey("cash_session.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Quote this ticket closes (venta cierra cotización) — optional link;
    # completing the sale marks an open (sent/viewed) quote accepted.
    quote_id = Column(
        Integer,
        ForeignKey("quote.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    items = relationship(
        "PosSaleItem",
        back_populates="pos_sale",
        cascade="all, delete-orphan",
        order_by="PosSaleItem.id",
    )
    quote = relationship("Quote", foreign_keys=[quote_id])


class PosSaleItem(Base):
    __tablename__ = "pos_sale_item"

    id = Column(Integer, primary_key=True, index=True)
    pos_sale_id = Column(
        Integer,
        ForeignKey("pos_sale.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    product_id = Column(
        Integer, ForeignKey("product.id", ondelete="SET NULL"), nullable=True
    )  # null for freeform items
    description = Column(Text, nullable=False)
    unit = Column(String(30), nullable=True)
    quantity = Column(Numeric(12, 2), nullable=False)
    # FINAL price per unit (IVA-included when iva=True)
    unit_price = Column(Numeric(12, 2), nullable=False)
    iva = Column(Boolean, nullable=False, default=True)
    line_total = Column(Numeric(12, 2), nullable=False)  # quantity * unit_price
    # ── Cost snapshot at sale time (cheapest active supplier; admin-only) ──
    supplier_product_id = Column(
        Integer,
        ForeignKey("supplier_product.id", ondelete="SET NULL"),
        nullable=True,
    )
    supplier_name = Column(String(200), nullable=True)  # denormalized Supplier.name
    # raw per-unit cost+shipping in cost_currency
    unit_cost = Column(Numeric(12, 2), nullable=True)
    cost_currency = Column(String(3), nullable=True)  # 'MXN' | 'USD'
    # USD→MXN rate used (1.0000 for MXN); NULL when rate unavailable
    exchange_rate = Column(Numeric(10, 4), nullable=True)
    # quantity * unit_cost * rate, quantized; NULL when cost unknown
    line_cost_mxn = Column(Numeric(12, 2), nullable=True)

    pos_sale = relationship("PosSale", back_populates="items")


class CashSession(Base):
    """One cash-drawer shift (caja). At most one open session per branch."""

    __tablename__ = "cash_session"

    id = Column(Integer, primary_key=True, index=True)
    branch = Column(String(4), nullable=False, default="DGO")
    status = Column(String(10), nullable=False, default="abierta")  # abierta|cerrada
    opened_at = Column(DateTime(timezone=True), server_default=func.now())
    opened_by = Column(String(120), nullable=True)  # user email
    opening_float = Column(Numeric(12, 2), nullable=False, default=0)
    closed_at = Column(DateTime(timezone=True), nullable=True)
    closed_by = Column(String(120), nullable=True)
    # expected = opening_float + ventas efectivo + entradas - salidas - cancelaciones
    expected_cash = Column(Numeric(12, 2), nullable=True)
    counted_cash = Column(Numeric(12, 2), nullable=True)
    difference = Column(Numeric(12, 2), nullable=True)  # counted - expected
    notes = Column(Text, nullable=True)

    movements = relationship(
        "CashMovement",
        back_populates="cash_session",
        cascade="all, delete-orphan",
        order_by="CashMovement.id",
    )


class CashMovement(Base):
    __tablename__ = "cash_movement"

    id = Column(Integer, primary_key=True, index=True)
    cash_session_id = Column(
        Integer,
        ForeignKey("cash_session.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # venta|entrada|salida|cancelacion — amount is always positive; the sign is
    # implied by kind (venta/entrada add, salida/cancelacion subtract)
    kind = Column(String(15), nullable=False)
    amount = Column(Numeric(12, 2), nullable=False)
    description = Column(String(300), nullable=True)
    pos_sale_id = Column(
        Integer, ForeignKey("pos_sale.id", ondelete="SET NULL"), nullable=True
    )
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    created_by = Column(String(120), nullable=True)  # user email

    cash_session = relationship("CashSession", back_populates="movements")


class StockMovement(Base):
    __tablename__ = "stock_movement"

    id = Column(Integer, primary_key=True, index=True)
    product_id = Column(
        Integer,
        ForeignKey("product.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    delta = Column(Integer, nullable=False)  # negative = stock out
    reason = Column(String(20), nullable=False)  # venta|cancelacion|ajuste
    pos_sale_id = Column(
        Integer, ForeignKey("pos_sale.id", ondelete="SET NULL"), nullable=True
    )
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    created_by = Column(String(120), nullable=True)  # user email


class PosFolioCounter(Base):
    """Per-month-per-branch folio sequence, locked with SELECT ... FOR UPDATE."""

    __tablename__ = "pos_folio_counter"

    id = Column(Integer, primary_key=True, index=True)
    month_year = Column(String(4), nullable=False)  # MMYY, e.g. "0826"
    branch = Column(String(4), nullable=False)
    last_seq = Column(Integer, nullable=False, default=0)

    __table_args__ = (
        UniqueConstraint("month_year", "branch", name="uq_pos_folio_counter"),
    )


# ── In-app roadmap / progress tracker ────────────────────────────────────────


class RoadmapItem(Base):
    __tablename__ = "roadmap_item"

    id = Column(Integer, primary_key=True, index=True)
    phase = Column(
        Integer, nullable=False, default=0
    )  # 0 = already shipped, 1..5 = roadmap phases
    title = Column(String(200), nullable=False)
    description = Column(Text, nullable=True)
    need = Column(String(100), nullable=True)  # which business need it serves
    effort = Column(String(20), nullable=True)  # days | weeks | months
    impact = Column(String(20), nullable=True)  # high | medium | low
    status = Column(
        String(20), default="planned", index=True
    )  # planned | in_progress | done | deferred
    notes = Column(Text, nullable=True)  # free-text progress notes
    sort_order = Column(Integer, default=0)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Conversation(Base):
    __tablename__ = "conversation"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(200), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    user_id = Column(Integer, nullable=True)  # For future user tracking
    is_active = Column(Boolean, default=True)

    messages = relationship(
        "ConversationMessage",
        back_populates="conversation",
        cascade="all, delete-orphan",
    )


class ConversationMessage(Base):
    __tablename__ = "conversation_message"

    id = Column(Integer, primary_key=True, index=True)
    conversation_id = Column(Integer, ForeignKey("conversation.id", ondelete="CASCADE"))
    role = Column(String(20), nullable=False)  # 'user' or 'assistant'
    content = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    conversation = relationship("Conversation", back_populates="messages")


class Quotation(Base):
    __tablename__ = "quotation"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(String, nullable=False, index=True)  # Google user ID (sub)
    user_email = Column(
        String, nullable=False, index=True
    )  # User email for easier querying
    user_query = Column(
        Text, nullable=False
    )  # Original query that generated the quotation
    title = Column(String(500), nullable=True)  # Optional title (can be auto-generated)
    customer_name = Column(String(200), nullable=True)  # Customer name
    customer_location = Column(String(200), nullable=True)  # Customer location
    quotation_id = Column(String(50), nullable=True)  # Generated quotation ID
    internal_quotation = Column(Text, nullable=False)  # Internal quotation markdown
    customer_quotation = Column(
        Text, nullable=False
    )  # Customer-facing quotation markdown
    raw_response = Column(Text, nullable=True)  # Full raw response from AI
    archived_at = Column(
        DateTime(timezone=True), nullable=True
    )  # Soft delete timestamp
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SocialPost(Base):
    __tablename__ = "social_post"

    id = Column(Integer, primary_key=True, index=True)
    date_for = Column(
        Date, nullable=False
    )  # Target date (migrated from VARCHAR to DATE)
    caption = Column(Text, nullable=False)
    image_prompt = Column(Text, nullable=True)
    post_type = Column(String(50), nullable=True)
    content_tone = Column(
        String(50), nullable=True, index=True
    )  # Content tone: Motivational, Technical, Humor, Educational, Inspirational, etc.
    status = Column(String(20), default="planned")  # planned, posted, archived
    selected_product_id = Column(String, nullable=True)
    formatted_content = Column(
        JSON, nullable=True
    )  # Full JSON response (migrated to JSONB in DB)
    external_id = Column(
        String(255), nullable=True, index=True
    )  # External ID for efficient lookups (e.g., from formatted_content.id)
    # Channel-specific fields
    channel = Column(String(50), nullable=True)  # wa-status, fb-post, tiktok, etc.
    carousel_slides = Column(
        JSON, nullable=True
    )  # Array of slide prompts for carousels (TikTok, FB/IG)
    needs_music = Column(
        Boolean, default=False
    )  # Whether this content needs background music
    user_feedback = Column(String(20), nullable=True)  # 'like', 'dislike', or None
    # Topic tracking fields (used for same-day duplicate detection)
    topic = Column(
        Text, nullable=False
    )  # Topic in format "Problema → Solución" (NOT NULL after migration)
    problem_identified = Column(
        Text, nullable=True
    )  # Problem description from strategy phase
    topic_hash = Column(
        String(64), nullable=False, index=True
    )  # SHA256 hash of normalized topic (NOT NULL after migration) - used to detect same topic on same date
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class FileMetadata(Base):
    __tablename__ = "file_metadata"

    id = Column(Integer, primary_key=True, index=True)
    file_key = Column(String(500), nullable=False, unique=True)
    original_filename = Column(String(500), nullable=False)
    content_type = Column(String(100), nullable=False)
    file_size_bytes = Column(Integer, nullable=False)

    category = Column(String(50), nullable=False)
    subtype = Column(String(50), nullable=True)
    document_date = Column(Date, nullable=True)
    description = Column(Text, nullable=True)
    tags = Column(String(500), nullable=True)

    supplier_id = Column(
        Integer, ForeignKey("supplier.id", ondelete="SET NULL"), nullable=True
    )
    quotation_id = Column(
        Integer, ForeignKey("quotation.id", ondelete="SET NULL"), nullable=True
    )
    task_id = Column(
        Integer, nullable=True
    )  # FK constraint added at DB level (task table is in impag-tasks)

    uploaded_by_email = Column(String(255), nullable=False)
    uploaded_by_name = Column(String(200), nullable=True)
    archived_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    last_updated = Column(DateTime(timezone=True), onupdate=func.now())

    # Document processing fields
    processing_status = Column(
        String(20), default="pending"
    )  # pending, processing, completed, failed, skipped
    extracted_text = Column(Text, nullable=True)
    chunk_count = Column(Integer, default=0)
    processing_error = Column(Text, nullable=True)
    processed_at = Column(DateTime(timezone=True), nullable=True)


class DocumentChunk(Base):
    __tablename__ = "document_chunk"

    id = Column(Integer, primary_key=True, index=True)
    file_id = Column(
        Integer, ForeignKey("file_metadata.id", ondelete="CASCADE"), nullable=False
    )
    chunk_index = Column(Integer, nullable=False)
    chunk_text = Column(Text, nullable=False)
    pinecone_vector_id = Column(String(200), nullable=False, unique=True)
    token_count = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class LogisticsMetadata(Base):
    __tablename__ = "logistics_metadata"

    id = Column(Integer, primary_key=True, index=True)
    file_id = Column(
        Integer, ForeignKey("file_metadata.id", ondelete="CASCADE"), nullable=False
    )

    product_name = Column(String(300), nullable=True)
    quantity = Column(Integer, nullable=True)
    package_size = Column(String(100), nullable=True)
    package_type = Column(String(100), nullable=True)
    weight_kg = Column(Numeric(10, 2), nullable=True)
    dimensions = Column(String(100), nullable=True)

    origin = Column(String(300), nullable=True)
    destination = Column(String(300), nullable=True)
    carrier = Column(String(200), nullable=True)
    tracking_number = Column(String(200), nullable=True)
    estimated_delivery = Column(Date, nullable=True)

    cost = Column(Numeric(12, 2), nullable=True)
    currency = Column(String(3), default="MXN")

    supplier_product_id = Column(
        Integer, ForeignKey("supplier_product.id", ondelete="SET NULL"), nullable=True
    )
    supplier_id = Column(
        Integer, ForeignKey("supplier.id", ondelete="SET NULL"), nullable=True
    )

    extraction_confidence = Column(String(20), default="medium")
    raw_extraction = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    last_updated = Column(DateTime(timezone=True), onupdate=func.now())


# --- Task Management Models ---


class TaskUser(Base):
    __tablename__ = "task_user"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String(255), unique=True, nullable=False)
    display_name = Column(String(100), nullable=False)
    avatar_url = Column(String(500), nullable=True)
    role = Column(String(20), default="member", nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    last_updated = Column(DateTime(timezone=True), onupdate=func.now())

    tasks_created = relationship(
        "Task", foreign_keys="Task.created_by", back_populates="creator"
    )
    tasks_assigned = relationship(
        "Task", foreign_keys="Task.assigned_to", back_populates="assignee"
    )
    comments = relationship("TaskComment", back_populates="user")
    categories_created = relationship("TaskCategory", back_populates="creator")


class TaskCategory(Base):
    __tablename__ = "task_category"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    color = Column(String(7), default="#6366f1", nullable=False)
    icon = Column(String(50), nullable=True)
    created_by = Column(Integer, ForeignKey("task_user.id"), nullable=False)
    sort_order = Column(Integer, default=0, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    last_updated = Column(DateTime(timezone=True), onupdate=func.now())

    creator = relationship("TaskUser", back_populates="categories_created")
    tasks = relationship("Task", back_populates="category")


class Task(Base):
    __tablename__ = "task"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(300), nullable=False)
    description = Column(Text, nullable=True)
    status = Column(String(20), default="pending", nullable=False, index=True)
    priority = Column(String(10), default="medium", nullable=False)
    due_date = Column(Date, nullable=True)
    # Explicit index name: the auto-generated one (ix_task_category_id) collides
    # with task_category.id's index, breaking create_all on fresh databases.
    category_id = Column(Integer, ForeignKey("task_category.id"), nullable=True)
    __table_args__ = (Index("ix_task_category_fk", "category_id"),)
    created_by = Column(Integer, ForeignKey("task_user.id"), nullable=False, index=True)
    assigned_to = Column(Integer, ForeignKey("task_user.id"), nullable=True, index=True)
    task_number = Column(SmallInteger, nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    archived_at = Column(DateTime(timezone=True), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    last_updated = Column(DateTime(timezone=True), onupdate=func.now())

    creator = relationship(
        "TaskUser", foreign_keys=[created_by], back_populates="tasks_created"
    )
    assignee = relationship(
        "TaskUser", foreign_keys=[assigned_to], back_populates="tasks_assigned"
    )
    category = relationship("TaskCategory", back_populates="tasks")
    comments = relationship(
        "TaskComment",
        back_populates="task",
        cascade="all, delete-orphan",
        order_by="TaskComment.created_at.asc()",
    )


class TaskComment(Base):
    __tablename__ = "task_comment"

    id = Column(Integer, primary_key=True, index=True)
    task_id = Column(
        Integer, ForeignKey("task.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id = Column(Integer, ForeignKey("task_user.id"), nullable=False)
    content = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    last_updated = Column(DateTime(timezone=True), onupdate=func.now())

    task = relationship("Task", back_populates="comments")
    user = relationship("TaskUser", back_populates="comments")


def get_current_task_user(db, email: str):
    """Get the TaskUser record for the given email."""
    return (
        db.query(TaskUser)
        .filter(TaskUser.email == email, TaskUser.is_active == True)
        .first()
    )


def get_next_task_number(db):
    """Find the lowest available task_number (1-based) not used by any active task."""
    used = {
        r[0]
        for r in db.query(Task.task_number).filter(Task.task_number.isnot(None)).all()
    }
    n = 1
    while n in used:
        n += 1
    return n


# ── Campaign planner ("Campañas") ────────────────────────────────────────────


class Campaign(Base):
    __tablename__ = "campaign"

    id = Column(Integer, primary_key=True, index=True)
    topic = Column(Text, nullable=False)  # raw user input
    title = Column(String, nullable=False)
    objective = Column(Text, nullable=True)
    audience = Column(Text, nullable=True)
    size = Column(String, nullable=False, default="mediana")  # chica | mediana | grande
    status = Column(
        String, nullable=False, default="draft"
    )  # draft | active | completed | archived
    start_date = Column(Date, nullable=True)
    end_date = Column(Date, nullable=True)
    goals = Column(JSON, nullable=True)  # [{goal, metric, target}]
    key_messages = Column(JSON, nullable=True)  # [str]
    channel_plan = Column(
        JSON, nullable=True
    )  # {channels: [...], whatsapp_notify, whatsapp_rationale}
    research = Column(
        JSON, nullable=True
    )  # {seasonality_notes, market_context, important_dates, product_focus}
    notes = Column(Text, nullable=True)
    generation_model = Column(String, nullable=True)
    created_by = Column(String, nullable=True)  # email
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class CampaignPhase(Base):
    __tablename__ = "campaign_phase"

    id = Column(Integer, primary_key=True, index=True)
    campaign_id = Column(
        Integer,
        ForeignKey("campaign.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    goal = Column(Text, nullable=True)
    start_date = Column(Date, nullable=True)
    end_date = Column(Date, nullable=True)
    sort_order = Column(Integer, nullable=False, default=0)
    status = Column(
        String, nullable=False, default="pending"
    )  # pending | in_progress | done
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class CampaignItem(Base):
    __tablename__ = "campaign_item"

    id = Column(Integer, primary_key=True, index=True)
    campaign_id = Column(
        Integer,
        ForeignKey("campaign.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    phase_id = Column(
        Integer,
        ForeignKey("campaign_phase.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    kind = Column(String, nullable=False)  # post | whatsapp | task | research
    channel = Column(String, nullable=True)  # social channel id for post/whatsapp kinds
    scheduled_date = Column(Date, nullable=True)
    title = Column(String, nullable=False)
    description = Column(Text, nullable=True)  # content brief / instructions
    content = Column(
        Text, nullable=True
    )  # generated copy (e.g. WA broadcast message text)
    status = Column(
        String, nullable=False, default="planned"
    )  # planned | ready | done | skipped
    task_id = Column(
        Integer, nullable=True
    )  # loose ref to task.id (no FK, like Task itself)
    social_post_id = Column(Integer, nullable=True)  # loose ref to social_post.id
    sort_order = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


# ==================== Quote Commerce Models ====================


class Quote(Base):
    __tablename__ = "quote"

    id = Column(Integer, primary_key=True, index=True)
    # Format: TEC-2026-0001 or COT-IMPAG-NNMMYY[EDO]; a folio reused for
    # another customer gets a suffix (COT-IMPAG-320926CDMX-2).
    quote_number = Column(String(30), unique=True, nullable=False)

    # Status: draft, sent, viewed, accepted, rejected, expired
    status = Column(String(20), nullable=False, default="draft")

    # Customer info
    customer_name = Column(String(200), nullable=False)
    customer_phone = Column(String(30), nullable=False)
    customer_email = Column(String(255), nullable=True)
    customer_location = Column(String(300), nullable=True)
    customer_id = Column(
        Integer,
        ForeignKey("customer.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # Quote content
    notes = Column(Text, nullable=True)
    validity_days = Column(Integer, nullable=False, default=15)
    subtotal = Column(Numeric(12, 2), nullable=False, default=0)
    iva_amount = Column(Numeric(12, 2), nullable=False, default=0)
    total = Column(Numeric(12, 2), nullable=False, default=0)

    # Lifecycle timestamps
    sent_at = Column(DateTime(timezone=True), nullable=True)
    viewed_at = Column(DateTime(timezone=True), nullable=True)
    accepted_at = Column(DateTime(timezone=True), nullable=True)
    expired_at = Column(DateTime(timezone=True), nullable=True)

    # Follow-up automation (stalled-quote nudge sweep). last_followup_at is the
    # idempotency guard (don't re-nudge within the reminder interval); followup_count
    # caps total nudges so we never spam a customer.
    last_followup_at = Column(DateTime(timezone=True), nullable=True)
    followup_count = Column(Integer, nullable=False, server_default="0", default=0)

    # Siguiente paso: what the team does next on this quote, who (a first name:
    # "Hernán", "JD", ...) and by when. NULL next_action = nothing pending.
    next_action = Column(String(200), nullable=True)
    next_action_owner = Column(String(50), nullable=True)
    next_action_due = Column(Date, nullable=True, index=True)

    # Ownership
    created_by = Column(String(255), nullable=False)  # engineer email
    assigned_to = Column(String(255), nullable=True)  # engineer email

    # Public access
    access_token = Column(
        String(36), unique=True, nullable=True
    )  # UUID v4, generated on send

    # Future-proofing (Phase 3 payment)
    payment_status = Column(String(20), nullable=True)
    payment_method = Column(String(50), nullable=True)
    payment_reference = Column(String(255), nullable=True)

    # Timestamps
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    # Relationships
    items = relationship(
        "QuoteItem",
        back_populates="quote",
        cascade="all, delete-orphan",
        order_by="QuoteItem.sort_order",
    )


class QuoteItem(Base):
    __tablename__ = "quote_item"

    id = Column(Integer, primary_key=True, index=True)
    quote_id = Column(
        Integer, ForeignKey("quote.id", ondelete="CASCADE"), nullable=False
    )
    product_id = Column(
        Integer, ForeignKey("product.id"), nullable=True
    )  # null for freeform items
    supplier_product_id = Column(
        Integer, ForeignKey("supplier_product.id"), nullable=True
    )

    description = Column(
        String(500), nullable=False
    )  # product name or freeform description
    sku = Column(String(100), nullable=True)
    quantity = Column(Numeric(10, 2), nullable=False)
    unit = Column(String(50), nullable=True)
    unit_price = Column(Numeric(12, 2), nullable=False)
    iva_applicable = Column(Boolean, default=True)
    discount_percent = Column(
        Numeric(5, 2), nullable=True
    )  # Future: line-item discount
    discount_amount = Column(
        Numeric(12, 2), nullable=True
    )  # Future: line-item discount
    notes = Column(Text, nullable=True)
    sort_order = Column(Integer, default=0)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    # Relationships
    quote = relationship("Quote", back_populates="items")


class Notification(Base):
    __tablename__ = "notification"

    id = Column(Integer, primary_key=True, index=True)
    recipient_email = Column(String(255), nullable=False, index=True)  # engineer email
    quote_id = Column(
        Integer, ForeignKey("quote.id", ondelete="CASCADE"), nullable=False
    )
    event_type = Column(String(30), nullable=False)  # quote_viewed, quote_accepted
    message = Column(Text, nullable=False)
    is_read = Column(Boolean, default=False)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


def get_next_quote_number(db):
    """Generate the next quote number in format TEC-{YEAR}-{XXXX}."""
    import datetime

    year = datetime.datetime.now().year
    prefix = f"TEC-{year}-"
    last = (
        db.query(Quote)
        .filter(Quote.quote_number.like(f"{prefix}%"))
        .order_by(Quote.quote_number.desc())
        .first()
    )
    if last:
        last_num = int(last.quote_number.split("-")[-1])
        return f"{prefix}{last_num + 1:04d}"
    return f"{prefix}0001"


class Tool(Base):
    """Herramienta o consumible de uso interno — NOT part of the sale catalog.

    Kept apart from product/supplier_product on purpose so tools never show up
    in POS, quotes or the storefront feed. Replaces the HERRAMIENTAS tab of the
    Operaciones_Comerciales_IMPAG sheet; rows imported from it carry sheet_no
    (the tab's NO column) so scripts/import_tools_from_sheet.py is idempotent.

    Status changes go through POST /tools/{id}/movements, so tool_movement is
    the complete lifecycle trail (compra, salida a obra, regreso, baja...).
    """

    __tablename__ = "tool"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    kind = Column(
        String(20), nullable=False, default="herramienta", server_default="herramienta"
    )  # herramienta | consumible
    quantity = Column(Numeric(12, 2), nullable=False, default=1, server_default="1")
    unit = Column(String(20), nullable=False, default="PIEZA", server_default="PIEZA")
    unit_cost = Column(Numeric(12, 2), nullable=True)  # MXN per unit
    purchase_date = Column(Date, nullable=True)
    supplier_name = Column(String(200), nullable=True)
    invoice_ref = Column(String(120), nullable=True)
    # pendiente_entrega | en_local | en_obra | con_cliente | baja
    status = Column(
        String(30),
        nullable=False,
        default="en_local",
        server_default="en_local",
        index=True,
    )
    location = Column(String(60), nullable=True)  # Nuevo Ideal | Texcoco | ...
    holder = Column(String(200), nullable=True)  # obra / cliente / persona
    notes = Column(Text, nullable=True)
    images = Column(JSON, nullable=True)  # R2 keys (private bucket), first = portada
    retired_at = Column(DateTime(timezone=True), nullable=True)
    retired_reason = Column(String(300), nullable=True)
    sheet_no = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    created_by = Column(String(120), nullable=True)  # user email

    movements = relationship(
        "ToolMovement",
        back_populates="tool",
        cascade="all, delete-orphan",
        order_by="ToolMovement.id",
    )

    __table_args__ = (UniqueConstraint("sheet_no", name="uq_tool_sheet_no"),)


class ToolMovement(Base):
    """One lifecycle event of a tool (compra, salida, regreso, baja, ...)."""

    __tablename__ = "tool_movement"

    id = Column(Integer, primary_key=True, index=True)
    tool_id = Column(
        Integer,
        ForeignKey("tool.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # compra | alta | recibida | salida | regreso | baja | reactivar | ajuste
    kind = Column(String(20), nullable=False)
    from_status = Column(String(30), nullable=True)
    to_status = Column(String(30), nullable=True)
    holder = Column(String(200), nullable=True)
    note = Column(Text, nullable=True)
    occurred_on = Column(Date, nullable=True)  # business date of the event
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    created_by = Column(String(120), nullable=True)  # user email

    tool = relationship("Tool", back_populates="movements")


class ExpenseConcept(Base):
    """A recurring monthly expense (renta, sueldos, camioneta...) — the template
    each month's expense list is opened from on the Punto de equilibrio page.

    category drives the break-even scenarios:
      operativo       — cost of keeping the doors open (renta, sueldos, luz...)
      financiamiento  — debt payments (camioneta); scenario 2 adds these
      otro            — one-off / variable spend, shown but kept out of the
                        fixed-cost break-even
    """

    __tablename__ = "expense_concept"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(120), nullable=False, unique=True)
    category = Column(
        String(20), nullable=False, default="operativo", server_default="operativo"
    )
    default_amount = Column(
        Numeric(12, 2), nullable=False, default=0, server_default="0"
    )  # MXN per month
    active = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    sort_order = Column(Integer, nullable=False, default=0, server_default="0")
    notes = Column(Text, nullable=True)  # where the number came from
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class MonthlyExpense(Base):
    """One expense line of one month. Opening a month copies every active
    concept (last month's amount, else the concept default); one-off lines have
    concept_id NULL. paid=False on a past month is an adeudo (e.g. a salary not
    paid yet) and feeds the "ponerse al corriente" scenario."""

    __tablename__ = "monthly_expense"
    __table_args__ = (
        UniqueConstraint(
            "month", "concept_id", name="uq_monthly_expense_month_concept"
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    month = Column(Date, nullable=False, index=True)  # 1st of the month
    concept_id = Column(
        Integer,
        ForeignKey("expense_concept.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    name = Column(String(120), nullable=False)
    category = Column(
        String(20), nullable=False, default="operativo", server_default="operativo"
    )
    amount = Column(Numeric(12, 2), nullable=False, default=0, server_default="0")
    paid = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    paid_on = Column(Date, nullable=True)
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    created_by = Column(String(120), nullable=True)  # user email


class TaxDeclaration(Base):
    """Total a pagar of the SAT monthly declaration(s) for one periodo (the
    accountant's acuses: ISR + IVA + retenciones, complementarias included).
    Taxes scale with sales, so the break-even treats them as a % of sales
    measured from these rows, not as a fixed cost."""

    __tablename__ = "tax_declaration"

    id = Column(Integer, primary_key=True, index=True)
    month = Column(Date, nullable=False, unique=True)  # 1st of the periodo
    amount = Column(Numeric(12, 2), nullable=False, default=0, server_default="0")
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class BusinessMetric(Base):
    """One number from outside the app, for the "Cómo vamos" panel on /hoy
    (services/business_metrics.py). Google's monthly Business Profile report
    (period="month": profile_views, calls, directions, website_clicks,
    chat_clicks, interactions), each Google review (source="gbp_review",
    period="event", value=stars, label=author, ref=Gmail message id) and
    Search Console per day (source="gsc", period="day": clicks, impressions).
    Re-syncs upsert on (source, metric, period, period_start, ref)."""

    __tablename__ = "business_metric"
    __table_args__ = (
        UniqueConstraint(
            "source",
            "metric",
            "period",
            "period_start",
            "ref",
            name="uq_business_metric_key",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    source = Column(String(20), nullable=False, index=True)
    metric = Column(String(40), nullable=False)
    period = Column(String(10), nullable=False)  # day | month | event
    period_start = Column(Date, nullable=False, index=True)
    value = Column(Numeric(14, 2), nullable=False, default=0, server_default="0")
    label = Column(String(200), nullable=True)
    ref = Column(String(120), nullable=False, default="", server_default="")
    fetched_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


# ── Admin-editable settings (services/app_settings.py) ───────────────────────


class AppSetting(Base):
    """One JSON document of admin-editable settings per feature (key), e.g.
    "apoyos" or "agroproyectos". Each feature validates its own document with
    a pydantic model and merges it over code defaults, so a missing or partial
    row always reads back as a complete, valid configuration."""

    __tablename__ = "app_setting"

    key = Column(String(60), primary_key=True)
    value = Column(JSON, nullable=False, default=dict)
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    updated_by = Column(String(255), nullable=True)  # admin email


# ── AI usage and cost ledger (services/ai_usage.py) ──────────────────────────


class AIUsage(Base):
    """One Claude request: tokens, server-tool calls and its list-price cost in
    USD. Written for every storefront AI tool (Agroproyectos, Apoyos discovery,
    Cotizador solar) so the admin can track usage and spend per feature."""

    __tablename__ = "ai_usage"

    id = Column(Integer, primary_key=True, index=True)
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    feature = Column(String(60), nullable=False, index=True)  # e.g. agroproyectos.plan
    model = Column(String(60), nullable=True)  # the model that served the request
    requested_model = Column(String(60), nullable=True)
    input_tokens = Column(Integer, nullable=False, default=0)
    output_tokens = Column(Integer, nullable=False, default=0)
    cache_creation_input_tokens = Column(Integer, nullable=False, default=0)
    cache_read_input_tokens = Column(Integer, nullable=False, default=0)
    web_search_requests = Column(Integer, nullable=False, default=0)
    web_fetch_requests = Column(Integer, nullable=False, default=0)
    cost_usd = Column(Numeric(12, 6), nullable=False, default=0)
    duration_ms = Column(Integer, nullable=True)
    status = Column(String(20), nullable=False, default="ok")  # ok | error | refusal | max_tokens | timeout
    error_code = Column(String(60), nullable=True)
    ref_type = Column(String(30), nullable=True)  # agro_project | apoyo_run | quote
    ref_id = Column(Integer, nullable=True, index=True)


# ── Apoyos gubernamentales (services/apoyos.py) ──────────────────────────────


class Apoyo(Base):
    """A government support program (subsidio, crédito, seguro…) for
    producers, found by the discovery job (services/apoyos_discovery.py) or
    added by hand. Only status="published" rows reach the storefront
    (/apoyos), through GET /storefront/apoyos and the storefront's
    apoyos workflow."""

    __tablename__ = "apoyo"

    id = Column(Integer, primary_key=True, index=True)
    slug = Column(String(160), nullable=False, unique=True, index=True)
    # draft (AI found it, staff have not reviewed) | published | rejected | archived
    status = Column(String(20), nullable=False, default="draft", index=True)
    title = Column(String(300), nullable=False)
    program = Column(String(300), nullable=True)  # parent program, e.g. "Producción para el Bienestar"
    organism = Column(String(200), nullable=True)  # SADER, SEDRAD Durango, FIRA, CONAFOR…
    level = Column(String(20), nullable=True)  # federal | estatal | municipal | financiera | otro
    states = Column(JSON, nullable=True)  # ["nacional"] or state slugs ["durango", …]
    sectors = Column(JSON, nullable=True)  # agricultura, ganaderia, forestal, …
    support_types = Column(JSON, nullable=True)  # subsidio, credito, seguro, …
    summary = Column(Text, nullable=True)
    description = Column(Text, nullable=True)
    beneficiaries = Column(Text, nullable=True)
    amount_text = Column(String(500), nullable=True)
    amount_max_mxn = Column(Numeric(14, 2), nullable=True)
    requirements = Column(JSON, nullable=True)  # list of strings
    how_to_apply = Column(JSON, nullable=True)  # list of steps
    opens_at = Column(Date, nullable=True)
    closes_at = Column(Date, nullable=True)
    deadline_text = Column(String(300), nullable=True)
    permanent = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    year = Column(Integer, nullable=True)
    source_url = Column(String(1000), nullable=True)
    sources = Column(JSON, nullable=True)  # [{url, title}]
    category_slugs = Column(JSON, nullable=True)  # storefront categories this can buy
    confidence = Column(String(10), nullable=True)  # alta | media | baja
    ai_notes = Column(Text, nullable=True)
    fingerprint = Column(String(200), nullable=True, index=True)
    featured = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    discovered_run_id = Column(Integer, nullable=True)
    first_seen_at = Column(DateTime(timezone=True), nullable=True)
    last_seen_at = Column(DateTime(timezone=True), nullable=True)
    verified_at = Column(DateTime(timezone=True), nullable=True)
    verified_by = Column(String(255), nullable=True)
    published_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    updated_by = Column(String(255), nullable=True)


class ApoyoRun(Base):
    """One discovery run: a list of search topics processed one /jobs step
    at a time (App Runner caps a request at 120 s)."""

    __tablename__ = "apoyo_run"

    id = Column(Integer, primary_key=True, index=True)
    trigger = Column(String(20), nullable=False, default="schedule")  # schedule | manual
    # queued | running | done | failed | cancelled
    status = Column(String(20), nullable=False, default="queued", index=True)
    topics = Column(JSON, nullable=True)  # [{key, label, query, status, found, new, updated, error, cost_usd}]
    found_count = Column(Integer, nullable=False, default=0)
    new_count = Column(Integer, nullable=False, default=0)
    updated_count = Column(Integer, nullable=False, default=0)
    closed_count = Column(Integer, nullable=False, default=0)
    cost_usd = Column(Numeric(12, 6), nullable=False, default=0)
    web_searches = Column(Integer, nullable=False, default=0)
    error = Column(Text, nullable=True)
    triggered_by = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    started_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)


# ── Agroproyectos: AI project designer (services/agroproyectos.py) ───────────


class AgroProject(Base):
    """One project a storefront visitor designed at /agroproyectos: their
    idea, situation and budget, the AI plan, product picks and irrigation
    design, and the staff follow-up pipeline. Unauthenticated buyer input:
    it never creates or fills Customer rows (see web_orders._link_customer)."""

    __tablename__ = "agro_project"

    id = Column(Integer, primary_key=True, index=True)
    token = Column(String(36), nullable=False, unique=True, index=True)  # public access
    ref = Column(String(30), nullable=False, unique=True)  # AGR-YYMMDD-XXXX
    # pending → plan → productos → listo (generation progress) | error
    status = Column(String(20), nullable=False, default="pending", index=True)
    # nuevo | contactado | en_seguimiento | cotizado | ganado | perdido | descartado
    lead_status = Column(String(20), nullable=False, default="nuevo", index=True)
    producer_type = Column(String(20), nullable=True)  # nuevo | mejorar | diversificar
    idea = Column(Text, nullable=False)
    current_operation = Column(Text, nullable=True)
    inputs = Column(JSON, nullable=True)  # the whole validated form
    contact_name = Column(String(200), nullable=True)
    contact_phone = Column(String(30), nullable=True, index=True)
    contact_email = Column(String(255), nullable=True)
    state = Column(String(60), nullable=True, index=True)
    municipio = Column(String(120), nullable=True)
    budget_mxn = Column(Numeric(14, 2), nullable=True)
    budget_unknown = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    wants_financing = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    project_kind = Column(String(60), nullable=True, index=True)  # AI-classified slug
    sector = Column(String(30), nullable=True, index=True)
    title = Column(String(300), nullable=True)
    investment_min_mxn = Column(Numeric(14, 2), nullable=True)
    investment_max_mxn = Column(Numeric(14, 2), nullable=True)
    plan = Column(JSON, nullable=True)
    products = Column(JSON, nullable=True)
    irrigation = Column(JSON, nullable=True)
    error = Column(String(120), nullable=True)
    quote_id = Column(Integer, ForeignKey("quote.id", ondelete="SET NULL"), nullable=True)
    questions_count = Column(Integer, nullable=False, default=0)
    events = Column(JSON, nullable=True)  # {"whatsapp_click": iso, "print": iso, …}
    contact_requested_at = Column(DateTime(timezone=True), nullable=True)
    contact_request = Column(JSON, nullable=True)  # {preferred, best_time, message}
    cost_usd = Column(Numeric(12, 6), nullable=False, default=0)
    generation_ms = Column(Integer, nullable=True)
    model = Column(String(60), nullable=True)
    utm = Column(JSON, nullable=True)  # {source, medium, campaign, referrer, apoyo}
    staff_notes = Column(Text, nullable=True)
    assigned_to = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class AgroProjectMessage(Base):
    """A follow-up question about a project and the AI's answer."""

    __tablename__ = "agro_project_message"

    id = Column(Integer, primary_key=True, index=True)
    project_id = Column(
        Integer,
        ForeignKey("agro_project.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    role = Column(String(10), nullable=False)  # user | assistant
    content = Column(Text, nullable=False)
    cost_usd = Column(Numeric(12, 6), nullable=False, default=0)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


# ==================== Actividad: audit log, errors, session replay ====================
# Written by services/audit.py (middleware + SQLAlchemy flush hook) and
# routes/audit.py. Recordings themselves live in R2 (replays/...), never here.
# Plan and retention: docs/AUDIT_LOG_PLAN.md.


class AuditRequest(Base):
    """One mutating API request, or one failed request (>= 400) from a known
    person or job. Body, response detail and traceback only when it failed."""

    __tablename__ = "audit_request"

    id = Column(Integer, primary_key=True)
    request_key = Column(String(36), nullable=False, unique=True)
    at = Column(DateTime(timezone=True), nullable=False, index=True)
    actor = Column(String(255), nullable=True, index=True)
    actor_kind = Column(String(10), nullable=False)  # user | job | public
    method = Column(String(8), nullable=False)
    path = Column(String(500), nullable=False)
    query = Column(String(1000), nullable=True)
    status = Column(SmallInteger, nullable=False)
    duration_ms = Column(Integer, nullable=True)
    replay_session_id = Column(String(36), nullable=True, index=True)
    client_request_id = Column(String(36), nullable=True, index=True)
    ip = Column(String(64), nullable=True)
    user_agent = Column(String(400), nullable=True)
    request_body = Column(Text, nullable=True)
    error_detail = Column(Text, nullable=True)
    traceback = Column(Text, nullable=True)


class AuditChange(Base):
    """One row inserted/updated/deleted (or one bulk UPDATE/DELETE statement),
    with only the columns that changed: {"price": [old, new]}."""

    __tablename__ = "audit_change"

    id = Column(Integer, primary_key=True)
    at = Column(DateTime(timezone=True), nullable=False, index=True)
    request_key = Column(String(36), nullable=True, index=True)
    replay_session_id = Column(String(36), nullable=True, index=True)
    actor = Column(String(255), nullable=True, index=True)
    actor_kind = Column(String(10), nullable=False)  # user | job | public | script
    table_name = Column(String(80), nullable=False, index=True)
    row_id = Column(String(120), nullable=True)
    action = Column(String(12), nullable=False)  # insert | update | delete | bulk_update | bulk_delete
    label = Column(String(300), nullable=True)
    search_text = Column(String(400), nullable=True)  # lowercase, no accents
    changes = Column(JSON, nullable=True)

    __table_args__ = (Index("ix_audit_change_table_row", "table_name", "row_id"),)


class ClientEvent(Base):
    """An error the person saw in the admin: API error (the exact message),
    JS error, crashed screen, error toast, alert(), expired session."""

    __tablename__ = "client_event"

    id = Column(Integer, primary_key=True)
    at = Column(DateTime(timezone=True), nullable=False, index=True)
    client_ts = Column(Float, nullable=True)  # ms since epoch, browser clock (seek in replay)
    actor = Column(String(255), nullable=True, index=True)
    replay_session_id = Column(String(36), nullable=True, index=True)
    kind = Column(String(24), nullable=False)
    message = Column(Text, nullable=False)
    fingerprint = Column(String(40), nullable=False, index=True)
    search_text = Column(Text, nullable=True)  # lowercase, no accents
    page_url = Column(String(1000), nullable=True)
    client_request_id = Column(String(36), nullable=True)
    status = Column(SmallInteger, nullable=True)
    method = Column(String(8), nullable=True)
    endpoint = Column(String(500), nullable=True)
    detail = Column(JSON, nullable=True)
    user_agent = Column(String(400), nullable=True)


class ReplaySession(Base):
    """A browser-tab recording. Chunks: R2 replays/<started day>/<id>/<seq>.json.gz."""

    __tablename__ = "replay_session"

    id = Column(String(36), primary_key=True)
    actor = Column(String(255), nullable=True, index=True)
    started_at = Column(DateTime(timezone=True), nullable=False, index=True)
    last_seen_at = Column(DateTime(timezone=True), nullable=False)
    first_ts = Column(Float, nullable=True)  # first rrweb event, ms epoch (browser clock)
    last_ts = Column(Float, nullable=True)
    chunk_count = Column(Integer, nullable=False, default=0)
    bytes = Column(Integer, nullable=False, default=0)
    error_count = Column(Integer, nullable=False, default=0)
    first_url = Column(String(1000), nullable=True)
    last_url = Column(String(1000), nullable=True)
    user_agent = Column(String(400), nullable=True)
    ip = Column(String(64), nullable=True)
    storage_prefix = Column(String(200), nullable=False)


if database_url.startswith("sqlite"):
    # Tests point DATABASE_URL at sqlite — the Neon endpoint-option rewrite
    # below is postgres-only (a sqlite URL has no hostname) and the pg pool
    # options / application_name aren't valid for the sqlite driver.
    engine = create_engine(database_url, connect_args={"check_same_thread": False})
else:
    # Parse the database URL to get the endpoint ID
    parsed_url = urlparse(database_url)
    endpoint_id = parsed_url.hostname.split(".")[
        0
    ]  # Get the endpoint ID from the hostname

    # Add the endpoint ID to the connection options (Neon only: a local
    # Postgres, e.g. a pg_dump copy for testing, rejects the option).
    query_params = parse_qs(parsed_url.query)
    if (parsed_url.hostname or "").endswith("neon.tech"):
        query_params["options"] = [f"endpoint={endpoint_id}"]
    new_query = urlencode(query_params, doseq=True)

    # Reconstruct the URL with the new query parameters and explicit psycopg2 driver
    modified_url = parsed_url._replace(query=new_query).geturl()
    if not modified_url.startswith("postgresql+psycopg2://"):
        modified_url = modified_url.replace("postgresql://", "postgresql+psycopg2://")

    # Database setup with explicit driver configuration
    engine = create_engine(
        modified_url,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=10,
        connect_args={"application_name": "impag-quot"},
    )
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Create tables. Skipped when Alembic is importing this module (env.py sets
# ALEMBIC_RUNNING) so autogenerate can detect new tables instead of create_all
# silently making them first. App startup behavior is unchanged.
# NOTE: Alembic is now the source of truth for schema changes — add tables/
# columns via `alembic revision --autogenerate` + review + `alembic upgrade head`,
# not by hand. This create_all remains only as a transitional backstop.
if os.getenv("ALEMBIC_RUNNING") != "1":
    Base.metadata.create_all(bind=engine)


# Dependency to get DB session
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# Audit log: every Session (app, scripts, tests) records who changed what in
# audit_change. Never raises; see services/audit.py.
from services.audit import install_hooks as _install_audit_hooks  # noqa: E402

_install_audit_hooks()
