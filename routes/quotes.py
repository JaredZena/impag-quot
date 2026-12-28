from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    UploadFile,
)
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import desc, func, or_
from typing import List, Optional
from pydantic import BaseModel, Field, field_validator
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import uuid

from models import (
    get_db,
    Quote,
    QuoteItem,
    Notification,
    Product,
    SupplierProduct,
    get_next_quote_number,
)
from services.price_calculator import to_mxn
from services import web_quote_email
from services.quote_followup import STALE_DAYS as FOLLOWUP_STALE_DAYS
from services import quote_capture, quote_next_action, quote_pdf
from services.web_quotes import is_web_quote
from auth import verify_google_token

router = APIRouter(prefix="/quotes", tags=["quotes"])

IVA_RATE = Decimal("0.16")

# "Open" = delivered to the customer and still unresolved. Mirrors the lifecycle
# in this module (draft → sent → viewed → accepted | rejected | expired, plus
# needs_work = "por ajustar": the team owes a revised quote) and the candidate
# filter in services/quote_followup.find_stale_quotes. needs_work is NOT open:
# the follow-up sweep must not nudge a customer who is waiting on us.
OPEN_STATUSES = ("sent", "viewed")

# Statuses staff can set by hand from the admin (POST /quotes/{id}/status), with
# the label written into the audit line. rejected is shown as "Perdida".
MANUAL_STATUS_LABELS = {
    "sent": "Enviada",
    "needs_work": "Por ajustar",
    "accepted": "Aceptada",
    "rejected": "Perdida",
    "expired": "Expirada",
}
REASON_REQUIRED = ("needs_work", "rejected")

# Products can change while the quote is still being worked or waiting on the
# buyer. Once accepted, paid or closed, its lines are the record of the sale.
ITEM_EDITABLE_STATUSES = ("draft", "sent", "viewed", "needs_work")
UNPRICED_NOTE = " · SIN PRECIO: capturar antes de enviar"

# ==================== Pydantic Schemas ====================


class QuoteItemCreate(BaseModel):
    product_id: Optional[int] = None
    supplier_product_id: Optional[int] = None
    description: str = Field(min_length=1, max_length=500)
    sku: Optional[str] = None
    quantity: float = Field(gt=0)
    unit: Optional[str] = None
    unit_price: float = Field(ge=0)
    iva_applicable: bool = True
    notes: Optional[str] = None
    sort_order: int = 0


class QuoteItemUpdate(BaseModel):
    description: Optional[str] = Field(default=None, min_length=1, max_length=500)
    sku: Optional[str] = None
    quantity: Optional[float] = Field(default=None, gt=0)
    unit: Optional[str] = None
    unit_price: Optional[float] = Field(default=None, ge=0)
    iva_applicable: Optional[bool] = None
    notes: Optional[str] = None
    sort_order: Optional[int] = None


class QuoteCreate(BaseModel):
    customer_name: str
    customer_phone: str
    customer_email: Optional[str] = None
    customer_location: Optional[str] = None
    notes: Optional[str] = None
    validity_days: int = 15
    assigned_to: Optional[str] = None
    items: Optional[List[QuoteItemCreate]] = None


class QuoteUpdate(BaseModel):
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    customer_email: Optional[str] = None
    customer_location: Optional[str] = None
    notes: Optional[str] = None
    validity_days: Optional[int] = None
    assigned_to: Optional[str] = None
    status: Optional[str] = None
    # Only for quotes without line items (registered from the PDF/WhatsApp):
    # the PDF total, stored flat like scripts/backfill_open_quotes.py.
    total: Optional[float] = None


class QuoteCaptureRequest(BaseModel):
    text: str
    total: Optional[str] = None  # "$12,345.50" accepted
    customer_phone: Optional[str] = None
    sent_date: Optional[date] = None  # default today
    dry_run: bool = False


class QuoteStatusChange(BaseModel):
    status: str
    reason: Optional[str] = None


class QuoteNextActionUpdate(BaseModel):
    next_action: Optional[str] = None  # null or blank = "Hecho"
    owner: Optional[str] = None
    due: Optional[date] = None

    @field_validator("due", mode="before")
    @classmethod
    def _blank_due(cls, value):
        return None if isinstance(value, str) and not value.strip() else value


class QuoteItemResponse(BaseModel):
    id: int
    quote_id: int
    product_id: Optional[int] = None
    supplier_product_id: Optional[int] = None
    description: str
    sku: Optional[str] = None
    quantity: float
    unit: Optional[str] = None
    unit_price: float
    iva_applicable: bool
    discount_percent: Optional[float] = None
    discount_amount: Optional[float] = None
    notes: Optional[str] = None
    sort_order: int
    line_total: float = 0

    class Config:
        from_attributes = True


class QuoteResponse(BaseModel):
    id: int
    quote_number: str
    status: str
    customer_name: str
    customer_phone: str
    customer_email: Optional[str] = None
    customer_location: Optional[str] = None
    notes: Optional[str] = None
    validity_days: int
    subtotal: float
    iva_amount: float
    total: float
    sent_at: Optional[datetime] = None
    viewed_at: Optional[datetime] = None
    accepted_at: Optional[datetime] = None
    expired_at: Optional[datetime] = None
    created_by: str
    assigned_to: Optional[str] = None
    access_token: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    items: List[QuoteItemResponse] = []

    class Config:
        from_attributes = True


# ==================== Helper Functions ====================


def recalculate_totals(quote: Quote, db: Session):
    """Recalculate subtotal, IVA, and total from line items."""
    subtotal = Decimal("0")
    iva_total = Decimal("0")

    for item in quote.items:
        line_total = Decimal(str(item.quantity)) * Decimal(str(item.unit_price))
        subtotal += line_total
        if item.iva_applicable:
            iva_total += line_total * IVA_RATE

    quote.subtotal = subtotal
    quote.iva_amount = iva_total
    quote.total = subtotal + iva_total
    quote.updated_at = datetime.now(timezone.utc)
    db.commit()


def normalize_phone(phone: str) -> str:
    """Ensure phone has +52 prefix for Mexico."""
    phone = phone.strip().replace(" ", "").replace("-", "")
    if not phone.startswith("+"):
        if phone.startswith("52"):
            phone = "+" + phone
        else:
            phone = "+52" + phone
    return phone


def serialize_quote(quote: Quote) -> dict:
    """Serialize a quote with items for API response."""
    items = []
    for item in quote.items:
        line_total = float(item.quantity) * float(item.unit_price)
        items.append(
            {
                "id": item.id,
                "quote_id": item.quote_id,
                "product_id": item.product_id,
                "supplier_product_id": item.supplier_product_id,
                "description": item.description,
                "sku": item.sku,
                "quantity": float(item.quantity),
                "unit": item.unit,
                "unit_price": float(item.unit_price),
                "iva_applicable": item.iva_applicable,
                "discount_percent": (
                    float(item.discount_percent) if item.discount_percent else None
                ),
                "discount_amount": (
                    float(item.discount_amount) if item.discount_amount else None
                ),
                "notes": item.notes,
                "sort_order": item.sort_order,
                "line_total": line_total,
            }
        )

    return {
        "id": quote.id,
        "quote_number": quote.quote_number,
        "status": quote.status,
        "customer_name": quote.customer_name,
        "customer_phone": quote.customer_phone,
        "customer_email": quote.customer_email,
        "customer_location": quote.customer_location,
        "notes": quote.notes,
        "validity_days": quote.validity_days,
        "subtotal": float(quote.subtotal),
        "iva_amount": float(quote.iva_amount),
        "total": float(quote.total),
        "sent_at": quote.sent_at.isoformat() if quote.sent_at else None,
        "viewed_at": quote.viewed_at.isoformat() if quote.viewed_at else None,
        "accepted_at": quote.accepted_at.isoformat() if quote.accepted_at else None,
        "expired_at": quote.expired_at.isoformat() if quote.expired_at else None,
        "created_by": quote.created_by,
        "assigned_to": quote.assigned_to,
        "access_token": quote.access_token,
        "payment_status": quote.payment_status,
        "payment_method": quote.payment_method,
        "payment_reference": quote.payment_reference,
        "customer_id": quote.customer_id,
        "next_action": quote.next_action,
        "next_action_owner": quote.next_action_owner,
        "next_action_due": (
            quote.next_action_due.isoformat() if quote.next_action_due else None
        ),
        "created_at": quote.created_at.isoformat() if quote.created_at else None,
        "updated_at": quote.updated_at.isoformat() if quote.updated_at else None,
        "items": items,
    }


# ==================== Quote CRUD ====================


@router.post("")
def create_quote(
    data: QuoteCreate, db: Session = Depends(get_db), user=Depends(verify_google_token)
):
    """Create a new quote in draft status."""
    quote = Quote(
        quote_number=get_next_quote_number(db),
        status="draft",
        customer_name=data.customer_name,
        customer_phone=normalize_phone(data.customer_phone),
        customer_email=data.customer_email,
        customer_location=data.customer_location,
        notes=data.notes,
        validity_days=data.validity_days,
        created_by=user.get("email", "unknown"),
        assigned_to=data.assigned_to or user.get("email", "unknown"),
    )
    db.add(quote)
    db.flush()  # Get the ID

    # Add items if provided
    if data.items:
        for item_data in data.items:
            item = QuoteItem(
                quote_id=quote.id,
                product_id=item_data.product_id,
                supplier_product_id=item_data.supplier_product_id,
                description=item_data.description,
                sku=item_data.sku,
                quantity=item_data.quantity,
                unit=item_data.unit,
                unit_price=item_data.unit_price,
                iva_applicable=item_data.iva_applicable,
                notes=item_data.notes,
                sort_order=item_data.sort_order,
            )
            db.add(item)

    db.commit()
    db.refresh(quote)
    recalculate_totals(quote, db)
    db.refresh(quote)

    return {"success": True, "data": serialize_quote(quote)}


@router.get("")
def list_quotes(
    status: Optional[str] = None,
    engineer: Optional[str] = None,
    search: Optional[str] = None,
    next_action_due_to: Optional[date] = None,
    has_next_action: Optional[bool] = None,
    order: Optional[str] = None,
    limit: int = Query(default=100, le=500),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    user=Depends(verify_google_token),
):
    """List quotes with optional filters. next_action_due_to = quotes with a
    next step due on or before that day; order=next_action sorts by that due
    date (none last), then newest send."""
    query = db.query(Quote).options(joinedload(Quote.items))

    if status:
        query = query.filter(Quote.status == status)
    if engineer:
        query = query.filter(
            or_(Quote.created_by == engineer, Quote.assigned_to == engineer)
        )
    if search:
        search_term = f"%{search}%"
        query = query.filter(
            or_(
                Quote.customer_name.ilike(search_term),
                Quote.quote_number.ilike(search_term),
                Quote.customer_phone.ilike(search_term),
            )
        )
    if next_action_due_to is not None:
        query = query.filter(
            Quote.next_action.isnot(None), Quote.next_action_due <= next_action_due_to
        )
    if has_next_action is not None:
        query = query.filter(
            Quote.next_action.isnot(None)
            if has_next_action
            else Quote.next_action.is_(None)
        )

    total = query.count()
    # Newest send first: loaded/backfilled quotes are created long after they
    # went out, so created_at alone would float old quotes to the top.
    newest_sent = desc(func.coalesce(Quote.sent_at, Quote.created_at))
    if order == "next_action":
        ordering = (
            Quote.next_action_due.is_(None),
            Quote.next_action_due.asc(),
            newest_sent,
            desc(Quote.id),
        )
    else:
        ordering = (newest_sent, desc(Quote.id))
    quotes = query.order_by(*ordering).offset(offset).limit(limit).all()

    return {
        "success": True,
        "data": [serialize_quote(q) for q in quotes],
        "total": total,
    }


@router.get("/stats")
def quote_stats(db: Session = Depends(get_db), user=Depends(verify_google_token)):
    """Quick stats for the quote dashboard."""
    from sqlalchemy import func as sqlfunc
    import datetime

    now = datetime.datetime.now(timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    total_this_month = (
        db.query(Quote)
        .filter(sqlfunc.coalesce(Quote.sent_at, Quote.created_at) >= month_start)
        .count()
    )
    accepted_value = (
        db.query(sqlfunc.sum(Quote.total))
        .filter(
            Quote.status == "accepted",
            Quote.accepted_at >= month_start,
        )
        .scalar()
        or 0
    )
    sent_count = db.query(Quote).filter(Quote.status == "sent").count()
    requested_count = (
        db.query(Quote).filter(Quote.status == quote_capture.REQUEST_STATUS).count()
    )
    viewed_count = db.query(Quote).filter(Quote.status == "viewed").count()
    needs_work_count = db.query(Quote).filter(Quote.status == "needs_work").count()

    return {
        "success": True,
        "data": {
            "total_this_month": total_this_month,
            "accepted_value": float(accepted_value),
            "pending_sent": sent_count,
            "pending_viewed": viewed_count,
            "needs_work": needs_work_count,
            "requested": requested_count,
        },
    }


@router.get("/pipeline-summary")
def pipeline_summary(db: Session = Depends(get_db), user=Depends(verify_google_token)):
    """Aggregate pipeline view for the sales dashboard: open (sent/viewed) count
    and value, stale-followup pressure, per-status breakdown, and the biggest
    open quotes. Pure SQL aggregates — never loads full rows."""
    now = datetime.now(timezone.utc)
    stale_before = now - timedelta(days=FOLLOWUP_STALE_DAYS)

    # One grouped query gives the per-status breakdown; open_* derives from it.
    by_status_rows = (
        db.query(
            Quote.status,
            func.count(Quote.id),
            func.coalesce(func.sum(Quote.total), 0),
        )
        .group_by(Quote.status)
        .all()
    )
    by_status = {
        status: {"count": count, "total": float(total)}
        for status, count, total in by_status_rows
    }
    open_count = sum(v["count"] for s, v in by_status.items() if s in OPEN_STATUSES)
    open_total = sum(v["total"] for s, v in by_status.items() if s in OPEN_STATUSES)

    # Stale = open, delivered >= FOLLOWUP_STALE_DAYS ago, and not nudged within
    # that same window (the core predicate of services/quote_followup).
    stale_count = (
        db.query(func.count(Quote.id))
        .filter(
            Quote.status.in_(OPEN_STATUSES),
            Quote.sent_at.isnot(None),
            Quote.sent_at <= stale_before,
            or_(
                Quote.last_followup_at.is_(None),
                Quote.last_followup_at <= stale_before,
            ),
        )
        .scalar()
        or 0
    )

    oldest_sent_at = (
        db.query(func.min(Quote.sent_at))
        .filter(Quote.status.in_(OPEN_STATUSES), Quote.sent_at.isnot(None))
        .scalar()
    )

    top_rows = (
        db.query(
            Quote.id,
            Quote.quote_number,
            Quote.customer_name,
            Quote.total,
            Quote.sent_at,
            Quote.followup_count,
        )
        .filter(Quote.status.in_(OPEN_STATUSES))
        .order_by(desc(Quote.total))
        .limit(8)
        .all()
    )
    top_open = [
        {
            "id": row.id,
            "quote_number": row.quote_number,
            "customer_name": row.customer_name,
            "total": float(row.total),
            "sent_at": row.sent_at.isoformat() if row.sent_at else None,
            "followup_count": row.followup_count,
            "days_open": max(0, (now - row.sent_at).days) if row.sent_at else None,
        }
        for row in top_rows
    ]

    return {
        "success": True,
        "data": {
            "open_count": open_count,
            "open_total": open_total,
            "stale_count": stale_count,
            "oldest_sent_at": oldest_sent_at.isoformat() if oldest_sent_at else None,
            "by_status": by_status,
            "top_open": top_open,
        },
    }


@router.get("/{quote_id}")
def get_quote(
    quote_id: int, db: Session = Depends(get_db), user=Depends(verify_google_token)
):
    """Get a single quote with items."""
    quote = (
        db.query(Quote)
        .options(joinedload(Quote.items))
        .filter(Quote.id == quote_id)
        .first()
    )
    if not quote:
        raise HTTPException(status_code=404, detail="Quote not found")
    return {"success": True, "data": serialize_quote(quote)}


@router.put("/{quote_id}")
def update_quote(
    quote_id: int,
    data: QuoteUpdate,
    db: Session = Depends(get_db),
    user=Depends(verify_google_token),
):
    """Update quote metadata (not items)."""
    quote = db.query(Quote).filter(Quote.id == quote_id).first()
    if not quote:
        raise HTTPException(status_code=404, detail="Quote not found")

    changes = data.model_dump(exclude_unset=True)
    total = changes.pop("total", None)
    if total is not None:
        if quote.items:
            raise HTTPException(
                status_code=400,
                detail="El total sale de los productos; edita los productos.",
            )
        if total < 0:
            raise HTTPException(
                status_code=400, detail="El total no puede ser negativo"
            )
        quote.subtotal = Decimal(str(total))
        quote.iva_amount = Decimal("0")
        quote.total = Decimal(str(total))

    for field, value in changes.items():
        if field == "customer_phone" and value:
            value = normalize_phone(value)
        setattr(quote, field, value)

    quote.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(quote)
    return {"success": True, "data": serialize_quote(quote)}


@router.delete("/{quote_id}")
def delete_quote(
    quote_id: int, db: Session = Depends(get_db), user=Depends(verify_google_token)
):
    """Delete a draft quote."""
    quote = db.query(Quote).filter(Quote.id == quote_id).first()
    if not quote:
        raise HTTPException(status_code=404, detail="Quote not found")
    if quote.status != "draft":
        raise HTTPException(status_code=400, detail="Only draft quotes can be deleted")

    db.delete(quote)
    db.commit()
    return {"success": True, "message": "Quote deleted"}


@router.post("/{quote_id}/send")
def send_quote(
    quote_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    user=Depends(verify_google_token),
):
    """Mark quote as sent and generate access token."""
    quote = (
        db.query(Quote)
        .options(joinedload(Quote.items))
        .filter(Quote.id == quote_id)
        .first()
    )
    if not quote:
        raise HTTPException(status_code=404, detail="Quote not found")
    if not quote.items:
        raise HTTPException(status_code=400, detail="Cannot send a quote with no items")
    if not quote.customer_phone:
        raise HTTPException(
            status_code=400, detail="Customer phone is required to send a quote"
        )
    if is_web_quote(quote) and any(
        Decimal(str(i.unit_price or 0)) <= 0 for i in quote.items
    ):
        # The buyer would get a link they cannot pay (services/web_quotes.quote_checkout).
        raise HTTPException(
            status_code=400,
            detail="Captura el precio de todos los productos antes de enviar",
        )

    quote.status = "sent"
    quote.sent_at = datetime.now(timezone.utc)
    # Keep an existing link working: a storefront quote's buyer already holds
    # it (services/web_quotes.py), and so may anyone a quote was re-sent to.
    quote.access_token = quote.access_token or str(uuid.uuid4())
    quote.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(quote)
    # A storefront buyer waiting on a reviewed quote gets "lista para pagar".
    web_quote_email.queue_ready(quote, background_tasks)

    return {
        "success": True,
        "data": serialize_quote(quote),
        "quote_url": f"https://todoparaelcampo.com.mx/cotizacion/{quote.access_token}",
    }


# ==================== Capture & Status ====================


def _capture_preview(parsed, result) -> dict:
    existing = result["existing"]
    converted = result["action"] == "converted"
    return {
        "action": result["action"],
        "kind": parsed.kind,  # "quote" | "request" (Solicitud → Por cotizar)
        "request_number": result.get("request_number"),
        "phone": parsed.telefono,
        "datos": parsed.datos,
        "quote_number": (
            parsed.quote_number if converted or not existing else existing.quote_number
        ),
        "folio": parsed.folio,
        "tag": parsed.tag,
        "customer_name": parsed.cliente,
        "customer_location": parsed.ubicacion,
        "delivery": parsed.entrega,
        "material": parsed.material,
        "existing": (
            {
                "id": existing.id,
                "status": existing.status,
                "total": float(existing.total),
                "customer_name": existing.customer_name,
            }
            if existing
            else None
        ),
    }


@router.post("/capture")
def capture_quote(
    data: QuoteCaptureRequest,
    db: Session = Depends(get_db),
    user=Depends(verify_google_token),
):
    """Register a quote from the *Cotización Enviada* WhatsApp message (see
    services/quote_capture.py). A folio already registered is re-sent instead
    of duplicated. dry_run=true returns the preview without writing."""
    try:
        parsed = quote_capture.parse_message(data.text)
    except quote_capture.CaptureError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    total = None
    if data.total not in (None, ""):
        total = quote_capture.parse_money(data.total)
        if total is None:
            raise HTTPException(status_code=400, detail="No entendí el total.")

    result = quote_capture.apply_capture(
        db,
        parsed,
        user_email=user.get("email", "unknown"),
        total=total,
        phone=data.customer_phone,
        sent_date=data.sent_date,
        dry_run=data.dry_run,
    )
    return {
        "success": True,
        "data": {
            "preview": _capture_preview(parsed, result),
            "warnings": result["warnings"],
            "quote": serialize_quote(result["quote"]) if result["quote"] else None,
        },
    }


# ==================== Quote PDF ====================

MAX_PDF_BYTES = 15 * 1024 * 1024


async def _read_upload(file: UploadFile) -> bytes:
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="El PDF está vacío.")
    if len(content) > MAX_PDF_BYTES:
        raise HTTPException(status_code=400, detail="El PDF pesa más de 15 MB.")
    return content


def _serialize_file(row) -> dict:
    from services.r2_storage import generate_presigned_view_url

    return {
        "id": row.id,
        "filename": row.original_filename,
        "size": row.file_size_bytes,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "view_url": generate_presigned_view_url(
            row.file_key, "application/pdf", expires_in=3600
        ),
    }


def _index_pdf(background_tasks: BackgroundTasks, row) -> None:
    # Same RAG processing every other upload gets (routes/files.upload_file).
    from routes.files import _run_background_processing

    background_tasks.add_task(_run_background_processing, row.id)


@router.post("/capture-pdf")
async def capture_quote_pdf(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    text: Optional[str] = Form(None),
    customer_phone: Optional[str] = Form(None),
    sent_date: Optional[date] = Form(None),
    dry_run: bool = Form(False),
    db: Session = Depends(get_db),
    user=Depends(verify_google_token),
):
    """Register a quote from its PDF (services/quote_pdf.py): folio, client,
    place, date and total come from the PDF; a pasted *Cotización Enviada*
    message is optional and its labels win. The PDF is stored with the quote.
    Without sent_date the PDF's Fecha is the send date."""
    content = await _read_upload(file)
    try:
        pdf = quote_pdf.read_pdf(content, file.filename)
        parsed = (
            quote_pdf.merge_with_message(pdf, quote_capture.parse_single(text))
            if text and text.strip()
            else pdf.parsed
        )
    except quote_capture.CaptureError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    result = quote_capture.apply_capture(
        db,
        parsed,
        user_email=user.get("email", "unknown"),
        phone=customer_phone,
        sent_date=sent_date or pdf.fecha,
        dry_run=dry_run,
    )
    quote = result["quote"]
    if quote is not None:
        if result["action"] == "created" and pdf.contexto:
            quote_capture._append_note(quote, f"Contexto: {pdf.contexto}")
            db.commit()
        row = quote_pdf.attach_pdf(
            db, quote, content, file.filename, user=user, fecha=pdf.fecha
        )
        _index_pdf(background_tasks, row)
        db.refresh(quote)
    preview = _capture_preview(parsed, result)
    preview.update(
        total=float(parsed.total) if parsed.total is not None else None,
        pdf_date=pdf.fecha.isoformat() if pdf.fecha else None,
        contexto=pdf.contexto,
    )
    return {
        "success": True,
        "data": {
            "preview": preview,
            "warnings": result["warnings"],
            "quote": serialize_quote(quote) if quote else None,
        },
    }


@router.get("/{quote_id}/files")
def list_quote_files(
    quote_id: int, db: Session = Depends(get_db), user=Depends(verify_google_token)
):
    """The quote's PDFs (found by folio in file_metadata), newest first, each
    with a 1-hour inline view URL."""
    quote = db.query(Quote).filter(Quote.id == quote_id).first()
    if not quote:
        raise HTTPException(status_code=404, detail="Quote not found")
    return {
        "success": True,
        "data": [_serialize_file(f) for f in quote_pdf.quote_files(db, quote)],
    }


@router.post("/{quote_id}/files")
async def upload_quote_file(
    quote_id: int,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user=Depends(verify_google_token),
):
    """Attach the quote's PDF. A quote without products and still at $0 takes
    the PDF's TOTAL. On a pending request (Por cotizar) the PDF is the quote
    going out: the request takes its folio, total and date and becomes
    Enviada."""
    quote = db.query(Quote).filter(Quote.id == quote_id).first()
    if not quote:
        raise HTTPException(status_code=404, detail="Quote not found")
    is_request = quote.status == quote_capture.REQUEST_STATUS
    if not is_request and not (quote.quote_number or "").startswith(
        quote_capture.QUOTE_PREFIX
    ):
        raise HTTPException(
            status_code=400,
            detail="Solo las cotizaciones COT-IMPAG llevan PDF adjunto.",
        )
    content = await _read_upload(file)
    if is_request:
        try:
            pdf = quote_pdf.read_pdf(content, file.filename)
        except quote_capture.CaptureError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        taken = quote_capture.find_existing(db, pdf.parsed)
        if taken is not None and taken.id != quote.id:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"El folio {pdf.parsed.folio} ya es la cotización "
                    f"{taken.quote_number}: súbelo ahí."
                ),
            )
        request_number = quote.quote_number
        quote_capture.convert_request(
            db,
            quote,
            pdf.parsed,
            user_email=user.get("email", "unknown"),
            total=pdf.parsed.total,
            when=quote_capture.sent_at_for(pdf.fecha),
        )
        if pdf.contexto:
            quote_capture._append_note(quote, f"Contexto: {pdf.contexto}")
            db.commit()
        row = quote_pdf.attach_pdf(
            db, quote, content, file.filename, user=user, fecha=pdf.fecha
        )
        _index_pdf(background_tasks, row)
        db.refresh(quote)
        return {
            "success": True,
            "data": {
                "files": [_serialize_file(f) for f in quote_pdf.quote_files(db, quote)],
                "total_set": (
                    float(pdf.parsed.total) if pdf.parsed.total is not None else None
                ),
                "converted_from": request_number,
                "warnings": pdf.parsed.warnings,
                "quote": serialize_quote(quote),
            },
        }
    warnings = []
    try:
        pdf = quote_pdf.read_pdf(content, file.filename)
    except quote_capture.CaptureError as exc:
        pdf = None
        warnings.append(f"Se guardó el PDF pero no pude leerlo: {exc}")
    if pdf and pdf.parsed.digits != quote.quote_number[10:16]:
        warnings.append(
            f"El PDF es del folio {pdf.parsed.folio}, no de {quote.quote_number}."
        )
    total_set = None
    if (
        pdf
        and pdf.parsed.total is not None
        and not quote.items
        and Decimal(quote.total or 0) == 0
        and pdf.parsed.digits == quote.quote_number[10:16]
    ):
        quote_capture._set_flat_total(quote, pdf.parsed.total)
        quote_capture._append_note(
            quote,
            f"[Total] {quote_capture._stamp(datetime.now(timezone.utc))} "
            f"${pdf.parsed.total:,.2f} leído del PDF ({user.get('email', 'unknown')})",
        )
        quote.updated_at = datetime.now(timezone.utc)
        db.commit()
        total_set = float(pdf.parsed.total)
    row = quote_pdf.attach_pdf(
        db, quote, content, file.filename, user=user, fecha=pdf.fecha if pdf else None
    )
    _index_pdf(background_tasks, row)
    db.refresh(quote)
    return {
        "success": True,
        "data": {
            "files": [_serialize_file(f) for f in quote_pdf.quote_files(db, quote)],
            "total_set": total_set,
            "warnings": warnings,
            "quote": serialize_quote(quote),
        },
    }


@router.post("/{quote_id}/status")
def change_quote_status(
    quote_id: int,
    data: QuoteStatusChange,
    db: Session = Depends(get_db),
    user=Depends(verify_google_token),
):
    """Manual status change (Enviada / Por ajustar / Aceptada / Perdida /
    Expirada) with an audit line in the notes. Por ajustar and Perdida need a
    reason — that is the whole point of tracking them."""
    label = MANUAL_STATUS_LABELS.get(data.status)
    if label is None:
        raise HTTPException(status_code=400, detail="Estado no válido")
    reason = (data.reason or "").strip()
    if data.status in REASON_REQUIRED and not reason:
        raise HTTPException(status_code=400, detail=f"«{label}» necesita un motivo")
    if len(reason) > 300:
        raise HTTPException(status_code=400, detail="Motivo demasiado largo (máx. 300)")

    quote = db.query(Quote).filter(Quote.id == quote_id).first()
    if not quote:
        raise HTTPException(status_code=404, detail="Quote not found")
    if quote.status == "draft":
        raise HTTPException(
            status_code=400, detail="Envía el borrador antes de cambiar su estado"
        )
    if is_web_quote(quote):
        raise HTTPException(
            status_code=400,
            detail="Los pedidos web siguen su flujo de pago; no se cambian a mano",
        )
    if quote.status == "accepted" and data.status != "accepted":
        from models import PosSale

        live_sale = (
            db.query(PosSale.folio)
            .filter(PosSale.quote_id == quote.id, PosSale.status != "cancelada")
            .first()
        )
        if live_sale:
            raise HTTPException(
                status_code=409,
                detail=f"La cerró la venta {live_sale.folio}; cancela esa venta en el POS primero",
            )

    now = datetime.now(timezone.utc)
    quote.status = data.status
    if data.status == "accepted":
        quote.accepted_at = quote.accepted_at or now
    else:
        quote.accepted_at = None
    quote.expired_at = (quote.expired_at or now) if data.status == "expired" else None
    if data.status == "sent" and quote.sent_at is None:
        quote.sent_at = now

    stamp = quote_capture.sent_at_for(None).astimezone(quote_capture.BUSINESS_TZ)
    line = f"[Estado] {stamp:%d/%m/%Y} {label}"
    if reason:
        line += f" — {reason}"
    line += f" ({user.get('email', 'unknown')})"
    quote.notes = f"{quote.notes}\n{line}" if quote.notes else line
    quote.updated_at = now
    db.commit()
    db.refresh(quote)
    return {"success": True, "data": serialize_quote(quote)}


@router.put("/{quote_id}/next-action")
def set_quote_next_action(
    quote_id: int,
    data: QuoteNextActionUpdate,
    db: Session = Depends(get_db),
    user=Depends(verify_google_token),
):
    """Siguiente paso: what to do next, who and by when, with an audit line in
    the notes. A null or blank next_action marks it done and clears owner and
    due."""
    next_action = quote_next_action.clean(data.next_action)
    owner = quote_next_action.clean(data.owner)
    if next_action and len(next_action) > quote_next_action.MAX_ACTION:
        raise HTTPException(
            status_code=422,
            detail=f"El siguiente paso es demasiado largo (máx. {quote_next_action.MAX_ACTION})",
        )
    if owner and len(owner) > quote_next_action.MAX_OWNER:
        raise HTTPException(
            status_code=422,
            detail=f"El responsable es demasiado largo (máx. {quote_next_action.MAX_OWNER})",
        )

    quote = db.query(Quote).filter(Quote.id == quote_id).first()
    if not quote:
        raise HTTPException(status_code=404, detail="No se encontró la cotización")

    who = user.get("email") or user.get("name") or "unknown"
    if quote_next_action.set_next_action(quote, next_action, owner, data.due, who=who):
        db.commit()
        db.refresh(quote)
    return {"success": True, "data": serialize_quote(quote)}


# ==================== Quote Items ====================


def _items_editable(quote: Quote) -> None:
    if quote.status not in ITEM_EDITABLE_STATUSES or quote.payment_status in (
        "approved",
        "mismatch",
    ):
        raise HTTPException(
            status_code=409,
            detail="Esta cotización ya está cerrada o pagada; sus productos no se pueden cambiar",
        )


@router.post("/{quote_id}/items")
def add_item(
    quote_id: int,
    data: QuoteItemCreate,
    db: Session = Depends(get_db),
    user=Depends(verify_google_token),
):
    """Add a line item to a quote."""
    quote = db.query(Quote).filter(Quote.id == quote_id).first()
    if not quote:
        raise HTTPException(status_code=404, detail="Quote not found")
    _items_editable(quote)

    item = QuoteItem(
        quote_id=quote_id,
        product_id=data.product_id,
        supplier_product_id=data.supplier_product_id,
        description=data.description,
        sku=data.sku,
        quantity=data.quantity,
        unit=data.unit,
        unit_price=data.unit_price,
        iva_applicable=data.iva_applicable,
        notes=data.notes,
        sort_order=data.sort_order,
    )
    db.add(item)
    db.commit()

    # Recalculate totals
    db.refresh(quote)
    recalculate_totals(quote, db)

    return {"success": True, "data": {"id": item.id, "quote_id": quote_id}}


@router.put("/{quote_id}/items/{item_id}")
def update_item(
    quote_id: int,
    item_id: int,
    data: QuoteItemUpdate,
    db: Session = Depends(get_db),
    user=Depends(verify_google_token),
):
    """Update a line item."""
    item = (
        db.query(QuoteItem)
        .filter(QuoteItem.id == item_id, QuoteItem.quote_id == quote_id)
        .first()
    )
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")
    _items_editable(item.quote)

    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(item, field, value)
    # A storefront line staff just priced no longer needs the reminder.
    if (
        item.notes
        and UNPRICED_NOTE in item.notes
        and Decimal(str(item.unit_price or 0)) > 0
    ):
        item.notes = item.notes.replace(UNPRICED_NOTE, "")

    db.commit()

    # Recalculate totals
    quote = db.query(Quote).filter(Quote.id == quote_id).first()
    recalculate_totals(quote, db)

    return {"success": True, "data": {"id": item.id}}


@router.delete("/{quote_id}/items/{item_id}")
def delete_item(
    quote_id: int,
    item_id: int,
    db: Session = Depends(get_db),
    user=Depends(verify_google_token),
):
    """Delete a line item."""
    item = (
        db.query(QuoteItem)
        .filter(QuoteItem.id == item_id, QuoteItem.quote_id == quote_id)
        .first()
    )
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")
    _items_editable(item.quote)

    db.delete(item)
    db.commit()

    # Recalculate totals
    quote = db.query(Quote).filter(Quote.id == quote_id).first()
    recalculate_totals(quote, db)

    return {"success": True, "message": "Item deleted"}


# ==================== Product Search (for quote form) ====================


# Words that say nothing about the product in what Hernán types
# ("sistema de riego de 20x20 para alfalfa").
_SEARCH_STOPWORDS = {"de", "del", "la", "las", "el", "los", "para", "con", "en", "y", "a", "un", "una", "por", "al"}


def _search_terms(q: str) -> list[str]:
    words = [w for w in q.lower().split() if len(w) >= 2 and w not in _SEARCH_STOPWORDS]
    return words or [q.strip()]


@router.get("/product-search/query")
def search_products(
    q: str = Query(..., min_length=1),
    limit: int = Query(default=10, le=50),
    db: Session = Depends(get_db),
    user=Depends(verify_google_token),
):
    """Search products for the quote form autocomplete.

    Matches word by word, so a sentence finds the product as long as every
    word appears (falling back to the rows matching the most words). The price
    is the product's "Precio de venta" when Hernán set one; otherwise the one
    calculated from the supplier cost and margin.
    """
    postgres = db.get_bind().dialect.name == "postgresql"

    def like(column, word):
        pattern = f"%{word}%"
        if postgres:
            return func.unaccent(column).ilike(func.unaccent(pattern))
        return column.ilike(pattern)

    def matches(word):
        return or_(
            like(SupplierProduct.name, word),
            like(SupplierProduct.sku, word),
            like(Product.name, word),
            like(Product.sku, word),
        )

    terms = _search_terms(q)
    base = (
        db.query(SupplierProduct)
        .options(joinedload(SupplierProduct.product))
        .join(Product, SupplierProduct.product_id == Product.id, isouter=True)
        .filter(SupplierProduct.archived_at.is_(None))
        .order_by(Product.price.is_(None), SupplierProduct.name)
    )
    results = base.filter(*[matches(t) for t in terms]).limit(limit * 3).all()
    if not results and len(terms) > 1:
        loose = base.filter(or_(*[matches(t) for t in terms])).limit(200).all()

        def hits(sp):
            text = f"{sp.name or ''} {sp.sku or ''} {sp.product.name if sp.product else ''}".lower()
            return sum(t in text for t in terms)

        # Only rows holding at least half the words: one shared word ("sistema")
        # would otherwise surface unrelated products.
        needed = (len(terms) + 1) // 2
        results = sorted((sp for sp in loose if hits(sp) >= needed), key=hits, reverse=True)

    products = []
    seen_products = set()
    for sp in results:
        product = sp.product
        # A $0 "Precio de venta" is a blank, not a price.
        if product is not None and product.price is not None and product.price > 0:
            # One row per product: every supplier of it sells at the same price.
            if product.id in seen_products:
                continue
            seen_products.add(product.id)
            display_price = float(product.price)
            price_source = "precio_de_venta"
            unit = product.unit.value if product.unit else (sp.unit or "PIEZA")
            iva = product.iva if product.iva is not None else True
        else:
            # Calculate display price using standardized formula
            cost = float(sp.cost or 0)
            shipping = float(sp.shipping_cost_direct or 0)
            margin = float(sp.default_margin or 0.25)
            in_mxn = to_mxn(cost + shipping, sp.currency)
            if in_mxn is None:
                continue  # no dollar rate: no price beats one 20 times too low
            cost_basis = float(in_mxn)
            display_price = cost_basis / (1 - margin) if margin < 1 else cost_basis
            price_source = "calculado"
            unit = sp.unit or (
                product.unit.value if product is not None and product.unit else "PIEZA"
            )
            iva = sp.iva if sp.iva is not None else True

        products.append(
            {
                "supplier_product_id": sp.id,
                "product_id": sp.product_id,
                "name": sp.name or (product.name if product is not None else "Sin nombre"),
                "sku": sp.sku or (product.sku if product is not None else None),
                "unit": unit,
                "display_price": round(display_price, 2),
                "price_source": price_source,
                "iva": iva,
            }
        )
        if len(products) >= limit:
            break

    return {"success": True, "data": products}
