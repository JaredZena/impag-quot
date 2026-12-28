from .embeddings import generate_embeddings
from .pinecone_setup import index
from .claude_llm_setup import llm
from models import Product, Supplier, SupplierProduct, SessionLocal
from services.price_calculator import to_mxn

# ── QUOTATION COMPLEXITY TIERS ──────────────────────────────────────────────
# Sencilla:     known products, no shipping, 1-3 product lines
# Mediana:      known products, no shipping, 4+ product lines
# Mediana Alta: known products, WITH shipping
# Alta:         any unknown product (no cost in SupplierProduct), with or without shipping

SHIPPING_KEYWORDS = ['envío', 'envio', 'flete', 'mandar', 'enviar', 'ocurre', 'a domicilio', 'entregar en', 'con envío', 'con flete']
MULTI_PRODUCT_KEYWORDS = [' y ', ', ', 'más ', 'también', 'además', 'junto con', 'incluyendo']


def _get_raw_products_for_classification(query_embedding, limit=10):
    """Return raw SupplierProduct objects for the top matches — used for tier classification."""
    db = SessionLocal()
    try:
        return db.query(SupplierProduct).join(Product).join(Supplier).filter(
            SupplierProduct.is_active == True,
            SupplierProduct.embedding != None
        ).order_by(
            SupplierProduct.embedding.cosine_distance(query_embedding)
        ).limit(limit).all()
    except Exception as e:
        print(f"⚠️ Classification query failed: {e}")
        return []
    finally:
        db.close()


JOB_KEYWORDS = ['sistema', 'proyecto', 'instalación', 'instalacion', 'hectárea', 'hectarea']


def _is_job_request(query_text):
    import re
    text = query_text.lower()
    return (any(kw in text for kw in JOB_KEYWORDS)
            or re.search(r'\d+(?:\.\d+)?\s*[x×]\s*\d+', text) is not None
            or re.search(r'\d+(?:\.\d+)?\s*(?:ha|has)\b', text) is not None)


def classify_quotation_tier(query_text, raw_products):
    """
    Classify quotation complexity based on products and query content.
    Returns: 'sencilla' | 'mediana' | 'mediana_alta' | 'alta'
    """
    # Any product without a cost → unknown → Alta
    if not raw_products or any(sp.cost is None for sp in raw_products[:5]):
        return 'alta'

    has_shipping = any(kw in query_text.lower() for kw in SHIPPING_KEYWORDS)
    if has_shipping:
        return 'mediana_alta'

    # A whole job ("sistema de riego para 20x20") is many lines even when it
    # names one product: it needs the calculation step and a full BOM.
    if _is_job_request(query_text):
        return 'mediana'

    # Estimate product line count from query phrasing
    multi_count = sum(1 for kw in MULTI_PRODUCT_KEYWORDS if kw in query_text.lower())
    estimated_lines = 1 + multi_count

    if estimated_lines >= 4:
        return 'mediana'
    return 'sencilla'

def get_products_from_db(fallback_margin=30.0, include_internal_details=False):
    """
    Fetch products from supplier-product table and calculate prices with margin.
    Uses (SupplierProduct.cost + Shipping) + SupplierProduct.default_margin to calculate final prices.
    Product table is deprecated - all pricing comes from SupplierProduct.
    
    Args:
        fallback_margin: Default margin percentage if default_margin is not set (default: 30%)
        include_internal_details: If True, includes supplier cost and margin in the output
    """
    db = SessionLocal()
    try:
        # Query all active supplier products
        supplier_products = db.query(SupplierProduct).join(Product).join(Supplier).filter(
            SupplierProduct.is_active == True,
            Product.is_active == True,
            SupplierProduct.archived_at == None,
            Product.archived_at == None
        ).all()
        
        # Create compact product list
        product_lines = []
        for sp in supplier_products:
            product = sp.product
            supplier = sp.supplier
            
            # Calculate final price from supplier cost + shipping + margin
            if sp.cost:
                # Calculate shipping (Direct + Stages 1-4)
                shipping_total = (
                    float(sp.shipping_cost_direct or 0) + 
                    float(sp.shipping_stage1_cost or 0) + 
                    float(sp.shipping_stage2_cost or 0) + 
                    float(sp.shipping_stage3_cost or 0) + 
                    float(sp.shipping_stage4_cost or 0)
                )

                # Use product's default_margin (decimal: 0.25 = 25%), or fallback if not set
                margin_decimal = float(sp.default_margin) if sp.default_margin else (fallback_margin / 100)
                margin_percentage = margin_decimal * 100

                # Calculate Basis: Cost + Shipping
                cost_basis = float(to_mxn(float(sp.cost) + shipping_total, sp.currency) or 0)

                # Standardized formula: price = cost / (1 - margin)
                final_price = cost_basis / (1 - margin_decimal) if margin_decimal < 1 else cost_basis
                
                price_str = f"${final_price:,.2f} MXN"
                
                # Include internal details if requested
                if include_internal_details:
                    cost_str = f"${float(sp.cost):,.2f} {sp.currency or 'MXN'}"
                    shipping_str = f"${shipping_total:,.2f}"
                    
                    shipping_warning = ""
                    if shipping_total == 0:
                        shipping_warning = " ⚠️ VERIFICAR ENVÍO (Costo $0.00)"
                    
                    margin_str = f"{margin_percentage:.1f}%"
                    line = f"{product.name} | {supplier.name} | Costo Base: {cost_str} | Envío: {shipping_str}{shipping_warning} | Costo Total: ${cost_basis:,.2f} | Margen: {margin_str} | Precio Final: {price_str} | {product.unit.value} | SKU: {product.sku}"
                else:
                    # Format: Product | Supplier | Price (with margin applied) | Unit | SKU
                    line = f"{product.name} | {supplier.name} | {price_str} | {product.unit.value} | SKU: {product.sku}"
            else:
                # No cost available - can't calculate price
                price_str = "Consultar"
                if include_internal_details:
                    line = f"{product.name} | {supplier.name} | Costo: Consultar | Margen: N/A | Precio Final: {price_str} | {product.unit.value} | SKU: {product.sku}"
                else:
                    line = f"{product.name} | {supplier.name} | {price_str} | {product.unit.value} | SKU: {product.sku}"
            
            # Add specifications if available
            if product.specifications:
                specs = ", ".join([f"{k}: {v}" for k, v in product.specifications.items()])
                line += f" | {specs}"
                
            product_lines.append(line)
        
        return "\n".join(product_lines)
    finally:
        db.close()

_KEYWORD_STOPWORDS = {
    'para', 'con', 'sin', 'una', 'unos', 'unas', 'los', 'las', 'del', 'que', 'por',
    'sistema', 'sistemas', 'cotizar', 'cotizacion', 'cotización', 'precio', 'metros',
    'favor', 'quiero', 'necesito', 'principal', 'lineas', 'líneas',
    # Supplier tag in many names ("(Riegos Del Norte)"), not a product word.
    'riego', 'riegos', 'norte',
}
KEYWORD_POOL = 20
PINNED_MAX = 5

# Requests describe the job ("conducción principal", "líneas regantes"), the
# catalog names the part ("TUBERIA 2\" PVC", "MANGUERA"). Expand job words to
# part words so the keyword arm can still find them.
_KEYWORD_EXPANSIONS = {
    'conduccion': ['pvc', 'tuberia'], 'conducción': ['pvc', 'tuberia'],
    'regantes': ['manguera', 'poliducto'], 'regante': ['manguera', 'poliducto'],
    'aspersion': ['aspersor'], 'aspersión': ['aspersor'],
    'goteo': ['gotero', 'cintilla'],
}


def _strip_accents(text):
    import unicodedata
    return ''.join(c for c in unicodedata.normalize('NFD', text) if unicodedata.category(c) != 'Mn')


def _query_keywords(query_text, expand=True):
    """Distinctive tokens of a free-text request: brand/model words and
    dimensions ("wobbler", "pvc", "2\"", "20x20") that dense retrieval
    dilutes when one request names several products."""
    import re
    tokens = re.findall(r'[0-9]+(?:[./][0-9]+)?(?:"|”|pulg)|[a-záéíóúñü0-9]+', query_text.lower())
    seen, out = set(), []
    for t in tokens:
        if t in _KEYWORD_STOPWORDS or t in seen:
            continue
        if len(t) >= 4 or t.endswith(('"', '”')) or t in ('pvc', 'pad', 'hp', 'tee', 'rd'):
            seen.add(t)
            out.append(t.replace('”', '"'))
            # Catalog names are mostly written without accents ("VALVULA").
            plain = _strip_accents(t)
            if plain != t and plain not in seen:
                seen.add(plain)
                out.append(plain)
    for t in (list(out) if expand else []):
        for extra in _KEYWORD_EXPANSIONS.get(t, []):
            if extra not in seen:
                seen.add(extra)
                out.append(extra)
    return out[:14]


def _keyword_supplier_products(db, query_text, limit=KEYWORD_POOL, with_scores=False):
    """Lexical arm: active supplier products whose name matches the most query
    keywords. Also reaches rows with no embedding yet (added after the last
    backfill), which the ANN arm can never return."""
    from sqlalchemy import case, func, or_
    keywords = _query_keywords(query_text)
    if not keywords:
        return []
    haystack = func.lower(func.coalesce(Product.name, '') + ' ' + func.coalesce(SupplierProduct.name, ''))
    typed = set(_query_keywords(query_text, expand=False))
    # Words the user typed weigh 2, expansions 1: "xcel"+"wobbler" (4) beats
    # "pvc"+"tuberia" (2) when both compete for the pinned slots.
    hits = [case((haystack.like(f'%{k}%'), 2 if k in typed else 1), else_=0) for k in keywords]
    score = sum(hits[1:], hits[0])
    rows = db.query(SupplierProduct, score).join(Product).join(Supplier).filter(
        SupplierProduct.is_active == True,
        or_(*[haystack.like(f'%{k}%') for k in keywords]),
    ).order_by(score.desc()).limit(limit).all()
    return rows if with_scores else [sp for sp, _ in rows]


BOM_MAX_LINES = 30
BOM_MIN_SCORE = 4  # two words the component line itself names


def _bom_components(calculation_report):
    """Component names from the report's 'RECOMENDACIÓN DE CANTIDADES' list
    ("- Tee PVC 1.25\": 20 pzas" -> "Tee PVC 1.25\"")."""
    import re
    if not calculation_report:
        return []
    # The list may be split into several tables/sections with '---' between
    # them; it ends where the commercial conditions start.
    m = re.search(r'RECOMENDACI[OÓ]N DE CANTIDADES:?(.*?)(?:CONDICIONES COMERCIALES|\Z)', calculation_report,
                  re.S | re.I)
    if not m:
        return []
    names, header = [], None
    for line in m.group(1).splitlines():
        line = re.sub(r'[*_`]', '', line).strip()
        if not line.startswith('|'):
            header = None  # the next table brings its own header
        if line.startswith('|'):
            # Markdown table: | # | Producto | Diámetro | Cantidad | Unidad |
            cells = [c.strip() for c in line.strip('|').split('|')]
            lowered = [_strip_accents(c.lower()) for c in cells]
            if header is None:
                header = lowered
                continue
            if all(set(c) <= set('-: ') for c in cells):
                continue
            col = {h: i for i, h in enumerate(header)}
            prod = next((i for h, i in col.items() if 'producto' in h or 'descripcion' in h or 'concepto' in h), None)
            diam = next((i for h, i in col.items() if 'diametro' in h or 'medida' in h), None)
            if prod is None or prod >= len(cells):
                continue
            name = cells[prod]
            if diam is not None and diam < len(cells) and cells[diam] not in ('', '—', '-'):
                name = f"{name} {cells[diam]}"
        elif line.startswith(('-', '•')) and not set(line) <= set('-'):
            name = line.lstrip('-• ').split(':')[0]
        else:
            continue
        name = re.sub(r'\s*⚠️?', '', name).strip()
        if name and name not in names:
            names.append(name)
    return names[:BOM_MAX_LINES]


def _bom_supplier_products(db, components):
    """Best catalog row for each component of a job (tees, codos, válvulas…):
    one request names a whole system, so the request-level search only ever
    reaches its headline parts and the fittings came back as 'Consultar'."""
    found = []
    for name in components:
        rows = _keyword_supplier_products(db, name, limit=10, with_scores=True)
        for sp, hits in rows:
            if sp.cost and hits >= BOM_MIN_SCORE and _names_same_part(name, f"{sp.product.name} {sp.name or ''}"):
                found.append(sp)
                break
    return found


# Same diameter, written the ways the catalog writes it.
_SIZE_ALIASES = {
    '1/2"': ['1/2"', '1/2 "', '13 mm', '13mm'],
    '3/4"': ['3/4"', '3/4 "', '19 mm', '19mm'],
    '1"': ['1"', '1 "', '25 mm', '25mm'],
    '1.25"': ['1.25"', '1 1/4', '32 mm', '32mm'],
    '1.5"': ['1.5"', '1 1/2', '38 mm', '38mm', '40 mm', '40mm'],
    '2"': ['2"', '2 "', '50 mm', '50mm'],
    '3"': ['3"', '3 "', '75 mm', '75mm'],
    '4"': ['4"', '4 "', '100 mm', '100mm'],
}


def _names_same_part(component, catalog_name):
    """A catalog row prices a component only if it names the same part (the
    component's first word: tee, válvula, codo…) and, when the component gives
    a diameter, that diameter — sharing only 'PVC 1.25\"' is not a match."""
    import re
    comp = _strip_accents(component.lower()).replace('”', '"')
    cat = _strip_accents(catalog_name.lower()).replace('”', '"')
    words = [w for w in re.findall(r'[a-z]{3,}', comp) if w not in ('del', 'para', 'con', 'pvc')]
    if not words:
        return False
    # The part noun must lead the catalog name: "NIPLE ... CON ABRAZADERA" is a
    # niple, not an abrazadera.
    lead = ' '.join(re.findall(r'[a-z]{3,}', cat)[:2])
    heads = _PART_SYNONYMS.get(words[0], [words[0][:5]])
    if not any(re.search(r'\b' + re.escape(h), lead) for h in heads):
        return False
    # "válvula de esfera" is not "válvula de aire"; "adaptador macho" is not "hembra".
    if words[0] in _QUALIFIED_PARTS and len(words) > 1 and words[1][:4] not in cat:
        return False
    sizes = re.findall(r'(?<![\d/.])(\d+(?:[./]\d+)?)\s*"', comp)
    if not sizes:
        return True
    first = sizes[0] + '"'
    for alias in _SIZE_ALIASES.get(first, [first]):
        for m in re.finditer(r'(?<![\d/.])' + re.escape(alias), cat):
            # 1/2" inside 1 1/2" is a different size; "rd26 1.25\"" is not.
            if re.search(r'(?:^|[^\w.])\d $', cat[:m.start()]):
                continue
            return True
    return False


_PART_SYNONYMS = {
    'tuberia': ['tuber', 'tubo'],
    'tubo': ['tuber', 'tubo'],
    'aspersor': ['asper', 'xcel', 'wobbl'],
}
_QUALIFIED_PARTS = {'valvula', 'adaptador'}


def _select_relevant_supplier_products(db, query_embedding, limit, query_text, max_products):
    """ANN candidates by cosine distance plus keyword candidates, reranked ONCE
    with the cross-encoder and cut to max_products — otherwise every candidate
    lands in the quotation prompt regardless of relevance."""
    supplier_products = db.query(SupplierProduct).join(Product).join(Supplier).filter(
        SupplierProduct.is_active == True,
        SupplierProduct.embedding != None
    ).order_by(
        SupplierProduct.embedding.cosine_distance(query_embedding)
    ).limit(limit).all()

    pinned = []
    if query_text:
        seen = {sp.id for sp in supplier_products}
        for sp, hits in _keyword_supplier_products(db, query_text, with_scores=True):
            # A row naming 2+ of the request's distinctive words ("xcel" +
            # "wobbler") is what was asked for; the cross-encoder, scoring the
            # whole request, can rank it below generic riego parts.
            if hits >= 2 and len(pinned) < PINNED_MAX:
                pinned.append(sp)
            if sp.id not in seen:
                seen.add(sp.id)
                supplier_products.append(sp)

    if query_text and supplier_products:
        from services.pinecone_service import rerank_results
        candidates = [
            {"metadata": {"text": f"{sp.product.name}. {sp.name or ''}. {sp.product.description or ''}"},
             "score": 0.0, "_sp": sp}
            for sp in supplier_products
        ]
        kept = rerank_results(query_text, candidates, top_n=max_products)
        supplier_products = [c["_sp"] for c in kept]
    if pinned:
        kept_ids = {sp.id for sp in supplier_products}
        extra = [sp for sp in pinned if sp.id not in kept_ids]
        supplier_products = extra + supplier_products[:max(0, max_products - len(extra))]
    return supplier_products


def _compute_final_price(sp, fallback_margin):
    """Single source of truth for a SupplierProduct's customer price.

    Returns (final_price|None, cost_basis|None, margin_pct|None, margin_source,
    shipping_total). final_price is None when the supplier has no cost — those
    line up as 'Consultar' / needs-review. Used by both the prompt formatter
    and the quote-candidate builder so a quoted price never drifts from the
    price the LLM was shown.
    """
    # Hernán's "Precio de venta" (Product.price) wins over the calculated price:
    # it is the price the team charges and the one the store publishes.
    product = getattr(sp, "product", None)
    # A $0 price is a blank, not a price.
    sale_price = float(product.price) if product is not None and product.price else None

    # No dollar rate counts as no cost: it lines up as "Consultar".
    if not sp.cost or to_mxn(sp.cost, sp.currency) is None:
        if sale_price is not None:
            return sale_price, None, None, "PRECIO DE VENTA", 0.0
        return None, None, None, None, 0.0

    shipping_total = (
        float(sp.shipping_cost_direct or 0) +
        float(sp.shipping_stage1_cost or 0) +
        float(sp.shipping_stage2_cost or 0) +
        float(sp.shipping_stage3_cost or 0) +
        float(sp.shipping_stage4_cost or 0)
    )
    shipping_total = float(to_mxn(shipping_total, sp.currency))
    # default_margin is DECIMAL (0.20 = 20%), fallback_margin is a percentage.
    margin_decimal = float(sp.default_margin) if sp.default_margin else (fallback_margin / 100)
    margin_percentage = margin_decimal * 100

    # Enforce a 15% floor so we never quote at (or below) cost.
    MIN_MARGIN = 15.0
    margin_source = "DB"
    if margin_percentage < MIN_MARGIN:
        margin_decimal = fallback_margin / 100
        margin_percentage = fallback_margin
        margin_source = f"FALLBACK (DB margin {float(sp.default_margin) * 100:.1f}% too low)"

    cost_basis = float(to_mxn(sp.cost, sp.currency)) + shipping_total
    if sale_price is not None and sale_price > 0:
        # Same margin-on-price convention as the formula below, so it reads alike.
        return sale_price, cost_basis, (1 - cost_basis / sale_price) * 100, "PRECIO DE VENTA", shipping_total
    final_price = cost_basis / (1 - margin_decimal) if margin_decimal < 1 else cost_basis
    return final_price, cost_basis, margin_percentage, margin_source, shipping_total


def supplier_products_to_quote_candidates(supplier_products, fallback_margin=30.0):
    """Turn the SAME SupplierProduct rows the quotation was built from into
    QuoteItemCreate-shaped candidate line items, so the engineer can mint a
    trackable Quote without re-typing anything. `unit_price` matches the
    markdown price exactly (both go through _compute_final_price).

    Fields prefixed with `_` are display hints for the review UI (margin
    preview, needs-review flag) — the frontend must NOT send them to
    POST /quotes.
    """
    candidates = []
    for i, sp in enumerate(supplier_products):
        product = sp.product
        final_price, cost_basis, margin_pct, _src, _ship = _compute_final_price(sp, fallback_margin)
        candidates.append({
            "supplier_product_id": sp.id,
            "product_id": sp.product_id,
            "description": product.name,
            "sku": product.sku,
            "unit": product.unit.value if product.unit else None,
            "quantity": 1,
            "unit_price": round(final_price, 2) if final_price is not None else 0.0,
            "iva_applicable": bool(product.iva) if product.iva is not None else True,
            "sort_order": i,
            "_cost_basis": round(cost_basis, 2) if cost_basis is not None else None,
            "_margin_pct": round(margin_pct, 1) if margin_pct is not None else None,
            "_needs_price_review": final_price is None,
        })
    return candidates


def _format_product_lines(supplier_products, include_internal_details, fallback_margin):
    """Format one selected product list as prompt lines (customer or internal
    view). Formatting is split from selection so both views are guaranteed to
    describe the SAME product set."""

    # Create compact product list
    product_lines = []
    for sp in supplier_products:
        product = sp.product
        supplier = sp.supplier

        # Precio de venta, or supplier cost + shipping + margin
        final_price, cost_basis, margin_percentage, margin_source, shipping_total = \
            _compute_final_price(sp, fallback_margin)
        if final_price is not None:
            price_str = f"${final_price:,.2f} MXN"

            # Include internal details if requested
            if include_internal_details:
                cost_str = f"${float(sp.cost):,.2f} {sp.currency or 'MXN'}" if sp.cost else "Consultar"
                shipping_str = f"${shipping_total:,.2f}"
                
                shipping_warning = ""
                if sp.cost and shipping_total == 0:
                    shipping_warning = " ⚠️ VERIFICAR ENVÍO (Costo $0.00)"

                margin_str = (
                    f"{margin_percentage:.1f}% ({margin_source})" if margin_percentage is not None else margin_source
                )
                total_str = f"${cost_basis:,.2f}" if cost_basis is not None else "Consultar"
                # Internal view: Detailed specs + commercial info + SOURCE
                specs_str = ""
                if product.specifications:
                    specs_str = ", ".join([f"{k}: {v}" for k, v in product.specifications.items()])
                
                # Explicitly state source is DATABASE
                line = f"SOURCE: DATABASE (SupplierProduct ID: {sp.id}) | {product.name} | {supplier.name} | Costo Base: {cost_str} | Envío: {shipping_str}{shipping_warning} | Costo Total: {total_str} | Margen: {margin_str} | Precio Final: {price_str} | {product.unit.value} | SKU: {product.sku} | Specs: {specs_str}"
            else:
                # Customer view: Simplified for quotation generation
                # We still provide specs to the AI so it can describe the product, 
                # but we'll instruct the AI to be concise in the prompt.
                line = f"PRODUCT: {product.name} | Precio: {price_str} | Unidad: {product.unit.value} | SKU: {product.sku}"
                if product.specifications:
                    # Filter for key specs only for customer context if needed, 
                    # but usually better to give AI context and tell it to summarize.
                    specs = ", ".join([f"{k}: {v}" for k, v in product.specifications.items()])
                    line += f" | Specs: {specs}"
        else:
            # No cost available - fallback to "Consultar"
            price_str = "Consultar"
            if include_internal_details:
                line = f"SOURCE: DATABASE (SupplierProduct ID: {sp.id}) | {product.name} | {supplier.name} | Costo: Consultar | Margen: N/A | Precio Final: {price_str} | {product.unit.value} | SKU: {product.sku}"
            else:
                line = f"PRODUCT: {product.name} | Precio: {price_str} | Unidad: {product.unit.value} | SKU: {product.sku}"
        
        product_lines.append(line)
    
    if not product_lines:
        return "No matching products found in catalog."

    return "\n".join(product_lines)


def get_relevant_products(query_embedding, limit=30, include_internal_details=False, fallback_margin=30.0,
                          query_text=None, max_products=15):
    """Single-view product context. Prefer get_relevant_products_views when
    both customer and internal views are needed."""
    db = SessionLocal()
    try:
        sps = _select_relevant_supplier_products(db, query_embedding, limit, query_text, max_products)
        return _format_product_lines(sps, include_internal_details, fallback_margin)
    except Exception as e:
        print(f"Error in vector search: {e}")
        return ""  # Rely on Pinecone history if product search fails
    finally:
        db.close()


def get_relevant_products_views(query_embedding, query_text=None, limit=30, max_products=15, fallback_margin=30.0,
                                bom_components=None):
    """One retrieval + ONE rerank pass -> (customer_md, internal_md, quote_candidates).
    Guarantees both prompt sections AND the quote candidates describe the same
    product set, and halves cross-encoder calls versus selecting twice.
    `bom_components` (from the calculation report) adds the best catalog row
    for each listed part on top of the request-level selection."""
    db = SessionLocal()
    try:
        sps = _select_relevant_supplier_products(db, query_embedding, limit, query_text, max_products)
        if bom_components:
            ids = {sp.id for sp in sps}
            for sp in _bom_supplier_products(db, bom_components):
                if sp.id not in ids:
                    ids.add(sp.id)
                    sps.append(sp)
        return (_format_product_lines(sps, False, fallback_margin),
                _format_product_lines(sps, True, fallback_margin),
                supplier_products_to_quote_candidates(sps, fallback_margin))
    except Exception as e:
        print(f"Error in vector search: {e}")
        return "", "", []
    finally:
        db.close()


def get_category(product_name):
    """Simple categorization function to improve product search results."""
    if "acolchado" in product_name.lower():
        return "Cobertura plástica agrícola"
    elif "malla sombra" in product_name.lower():
        return "Protección solar para cultivos"
    elif "trampa" in product_name.lower():
        return "Control de plagas"
    else:
        return "Otros insumos agrícolas"


def _today_es():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/Mexico_City")).strftime("%d/%m/%Y")


def generate_simple_quotation(query, matched_products, matched_products_internal,
                              customer_name, customer_location, chat_history_text):
    """
    Lightweight single-LLM-call quotation for Sencilla tier.
    Skips Pinecone and analysis step — uses DB products directly.
    Returns the combined quotation string (same HTML comment format as full pipeline).
    """
    table_rules = (
        "📌 **TABLA INTERNA (8 columnas):**\n"
        "| Descripción | Fuente | Proveedor | Costo Unitario | Margen | Precio Unitario | Cantidad | Importe |\n"
        "|:---|:---|:---|:---:|:---:|:---:|:---:|:---:|\n\n"
        "📌 **TABLA CLIENTE (5 columnas):**\n"
        "| CONCEPTO | UNIDAD | CANTIDAD | P. UNITARIO | IMPORTE |\n"
        "|:---|:---:|:---:|:---:|:---:|\n"
        "- Precio Unitario e Importe: incluir $ y MXN. Sin precio: 'Consultar'.\n"
        "- Fila TOTAL al final de la tabla cliente.\n"
        "- Productos agrícolas exentos de IVA en México.\n"
    )

    prompt = (
        f"Genera DOS cotizaciones para IMPAG en formato markdown.\n\n"
        f"**CONSULTA:** {query}\n\n"
        f"**Fecha de hoy:** {_today_es()} — usa esta fecha y este año en fecha y folio.\n\n"
        f"{chat_history_text}"
        f"**INSTRUCCIONES:**\n"
        f"1. Si la consulta incluye medidas, áreas o cantidades, calcula la cantidad de producto necesaria paso a paso.\n"
        f"2. Usa los precios del catálogo directamente — no inventes precios.\n"
        f"3. Si no hay precio disponible, usa 'Consultar'.\n"
        f"4. Responde en español.\n\n"
        f"{table_rules}\n"
        f"**📦 Catálogo con detalles internos:**\n{matched_products_internal}\n\n"
        f"**👤 Cliente:** {customer_name or 'A quien corresponda'} | "
        f"Ubicación: {customer_location or 'A convenir'}\n\n"
        f"**FORMATO DE RESPUESTA — DOS COTIZACIONES SEPARADAS:**\n\n"
        f"<!-- INTERNAL_QUOTATION_START -->\n"
        f"[Cotización interna: incluye proveedor, costo, margen, fuente]\n"
        f"<!-- INTERNAL_QUOTATION_END -->\n\n"
        f"<!-- CUSTOMER_QUOTATION_START -->\n"
        f"[Cotización cliente: limpia, sin datos internos. Incluye monto en palabras, "
        f"## Nota: con condiciones, ## DATOS BANCARIOS, y firma de Juan Daniel Betancourt González]\n"
        f"<!-- CUSTOMER_QUOTATION_END -->"
    )

    print("🟢 [SIMPLE] Single LLM call — no Pinecone, no analysis step")
    response = llm.complete(prompt)
    return response.text


def query_rag_system(query):
    """Generate a response using database product search and historical context."""
    result = query_rag_system_with_history(query, chat_history=None)
    return result['quotation']


def analyze_request_and_calculate(query, context):
    """
    Analyzes the user request to determine if a calculation is needed.
    If so, performs the calculation using the provided context (historical quotations).
    Also extracts relevant commercial conditions (notes) from historical context.
    """
    print(f'🔹 Analyzing Request & Calculating: {query}')
    
    analysis_prompt = (
        f"Actúa como un experto ingeniero agrónomo y matemático. Analiza la siguiente solicitud de cotización y el contexto histórico.\n\n"
        f"SOLICITUD DEL USUARIO: '{query}'\n\n"
        f"UNIDADES: medidas como '20X20' son metros (400 m²) salvo que la solicitud diga 'ha' o 'hectáreas'.\n\n"
        f"CONTEXTO HISTÓRICO (Cotizaciones previas y fórmulas):\n{context}\n\n"
        f"TU TAREA:\n"
        f"1. Determina si la solicitud requiere un CÁLCULO basado en dimensiones, área o uso.\n"
        f"2. Realiza los cálculos necesarios si aplican.\n"
        f"3. ANALIZA LAS NOTAS Y CONDICIONES de las cotizaciones históricas en el contexto. Identifica patrones para este tipo de producto (ej. tiempos de entrega específicos, condiciones de pago, maniobras).\n"
        f"4. SISTEMAS DE RIEGO: la RECOMENDACIÓN DE CANTIDADES es la lista de materiales COMPLETA, pieza por pieza y con diámetro: "
        f"tubería de conducción y de regantes, manguera desde la fuente de agua, tees, codos, reducciones/bushings, elevadores, "
        f"adaptadores, coples, válvulas de esfera, válvula de aire, abrazaderas, pegamento PVC, limpiador y teflón. "
        f"Nunca escribas 'accesorios' como una sola partida.\n"
        f"   Práctica de IMPAG (balance real, 20×20 m de alfalfa con Xcel Wobbler): 16 wobblers (4 líneas × 4, ~5 m entre ellos), "
        f"conducción y líneas regantes en PVC RD26 de 1.25\", manguera RD17 1.25\" desde la fuente. En parcelas menores a 1,000 m² "
        f"no uses tubería mayor a 1.25\" salvo que la solicitud lo pida. Si no se sabe la distancia a la fuente de agua, "
        f"supón 50 m y márcalo como supuesto a confirmar.\n"
        f"5. Genera un set de 'NOTAS SUGERIDAS' dinámicas. No uses siempre las mismas. Adáptalas al producto. Por ejemplo, si es maquinaria, el tiempo de entrega suele ser mayor. Si son insumos, es menor.\n\n"
        
        f"FORMATO DE RESPUESTA:\n"
        f"--- REPORTE DE CÁLCULO ---\n"
        f"TIPO DE SOLICITUD: [CÁLCULO REQUERIDO / SOLICITUD DIRECTA]\n"
        f"ANÁLISIS: [Explica el análisis]\n"
        f"CÁLCULOS PASO A PASO:\n"
        f"[Matemáticas...]\n"
        f"RECOMENDACIÓN DE CANTIDADES:\n"
        f"- [Producto con diámetro]: [Cantidad] [Unidad]\n"
        f"\n"
        f"--- CONDICIONES COMERCIALES SUGERIDAS ---\n"
        f"[Lista aquí las notas exactas que deben ir en la cotización. Incluye vigencia, pago, entrega, descarga, etc. Basado en lo que veas en el historial para productos similares.]\n"
        f"--------------------------\n"
    )
    
    response = llm.complete(analysis_prompt)
    return response.text


def _search_all_namespaces(query_embedding, customer_name=None, top_k=7, query_text=None):
    """
    Search across all relevant Pinecone namespaces for quotation context.
    Returns structured context from: historical quotations, WhatsApp conversations,
    past quotation documents, facturas, and catalogs.
    """
    from services.pinecone_service import search_vectors

    # Namespaces to search, ordered by relevance for quotation generation
    namespaces = [
        '',                    # Original historical quotations (legacy)
        'cotizaciones',        # Quotation PDFs/DOCX from WhatsApp
        'whatsapp-chats',      # WhatsApp conversation context (pricing discussions, customer interactions)
        'catalogos',           # Product catalogs
        'facturas',            # Invoices (real pricing data)
        'notas',               # Sales notes
    ]

    from services.hybrid_search import hybrid_search
    results = hybrid_search(
        query_text=query_text or "",
        query_embedding=query_embedding,
        top_k=top_k,
        namespaces=namespaces,
    ) if query_text else search_vectors(
        query_embedding=query_embedding,
        namespaces=namespaces,
        top_k=top_k,
    )

    # Organize by source type for the prompt
    historical_context = []
    whatsapp_context = []
    document_context = []

    for r in results:
        text = r.get("metadata", {}).get("text", "")
        ns = r.get("namespace", "")
        score = r.get("score", 0)
        filename = r.get("metadata", {}).get("original_filename", "")

        if not text:
            continue

        # If customer name is provided, boost results that mention them
        entry = {"text": text, "score": score, "source": ns, "filename": filename, "id": r.get("id")}

        if ns == "whatsapp-chats":
            whatsapp_context.append(entry)
        elif ns in ("", "general", "supplier-quotations", "customer-quotations"):
            historical_context.append(entry)
        else:
            document_context.append(entry)

    # If customer name provided, search WhatsApp specifically for their conversations
    if customer_name:
        customer_query = f"conversación con {customer_name}"
        from rag_system_moved.embeddings import generate_embeddings as gen_emb
        customer_embedding = gen_emb([customer_query])[0]
        customer_results = search_vectors(
            query_embedding=customer_embedding,
            namespaces=["whatsapp-chats"],
            top_k=5,
            query_text=customer_query,
        )
        for r in customer_results:
            text = r.get("metadata", {}).get("text", "")
            if text and customer_name.lower() in text.lower():
                whatsapp_context.insert(0, {
                    "text": text, "score": r.get("score", 0),
                    "source": "whatsapp-chats", "filename": "", "id": r.get("id"),
                })

    # Build structured context string
    context_parts = []

    if historical_context:
        lines = [e["text"] for e in historical_context[:top_k]]
        context_parts.append("**Cotizaciones históricas:**\n" + "\n---\n".join(lines))

    if whatsapp_context:
        lines = [e["text"] for e in whatsapp_context[:5]]
        context_parts.append("**Conversaciones WhatsApp relevantes:**\n" + "\n---\n".join(lines))

    if document_context:
        lines = []
        for e in document_context[:5]:
            src = e.get("filename", e["source"])
            lines.append(f"[{src}] {e['text']}")
        context_parts.append("**Documentos relacionados (facturas, catálogos, notas):**\n" + "\n---\n".join(lines))

    combined = "\n\n".join(context_parts)

    used_entries = historical_context[:top_k] + whatsapp_context[:5] + document_context[:5]
    used_ids = [e["id"] for e in used_entries if e.get("id")]

    print(f"🔹 Context sources: {len(historical_context)} historical, {len(whatsapp_context)} whatsapp, {len(document_context)} documents")

    return combined, used_ids


def query_rag_system_with_history(query, chat_history=None, customer_name=None, customer_location=None):
    """Generate a response using database product search, historical context, and conversation history."""
    print(f'🔹 Query Received: {query}')

    if chat_history is None:
        chat_history = []

    # Generate query embedding (shared for both classification and Pinecone search)
    query_embedding = generate_embeddings([query])[0]

    # ── CLASSIFY TIER BEFORE RUNNING FULL PIPELINE ───────────────────────────
    raw_products = _get_raw_products_for_classification(query_embedding)
    tier = classify_quotation_tier(query, raw_products)
    print(f"🔹 Quotation tier: {tier}")

    # Format chat history (shared between simple and full paths)
    chat_history_text = ""
    if chat_history:
        chat_history_text = "\n\n**📝 Conversación previa:**\n"
        for msg in chat_history[-4:]:
            role = "Usuario" if msg["role"] == "user" else "Asistente"
            content = msg["content"][:500] + "..." if len(msg["content"]) > 500 else msg["content"]
            chat_history_text += f"\n{role}: {content}\n"
        chat_history_text += "\n"

    if tier == 'sencilla':
        # Lightweight path: single LLM call, no Pinecone, no analysis step
        matched_products, matched_products_internal, quote_candidates = get_relevant_products_views(query_embedding, query_text=query)
        quotation = generate_simple_quotation(
            query, matched_products, matched_products_internal,
            customer_name, customer_location, chat_history_text
        )
        return {'quotation': quotation, 'complexity_tier': tier, 'retrieved_chunk_ids': [],
                'quote_candidates': quote_candidates}

    # ── FULL PIPELINE (mediana / mediana_alta / alta) ─────────────────────────

    # Search across ALL namespaces: historical quotations, WhatsApp conversations,
    # quotation documents, facturas, catalogs
    context, retrieved_chunk_ids = _search_all_namespaces(query_embedding, customer_name=customer_name, query_text=query)

    # PHASE 1: Analyze and Calculate
    # We use the full context (including WhatsApp + documents) for math/logic AND dynamic notes
    calculation_report = analyze_request_and_calculate(query, context)
    print(f"🔹 Calculation & Analysis Report:\n{calculation_report}")

    # Get products from database: request-level search plus one lookup per
    # component the report listed, so fittings get catalog prices.
    matched_products, matched_products_internal, quote_candidates = get_relevant_products_views(
        query_embedding, query_text=query, bom_components=_bom_components(calculation_report))

    # Shared preamble used by both calls
    shared_context = (
        f"**Fecha de hoy:** {_today_es()} — usa esta fecha y este año en fecha y folio.\n\n"
        f"🔥🔥 **REPORTE DE ANÁLISIS Y CÁLCULO:** 🔥🔥\n"
        f"{calculation_report}\n"
        f"⚠️ Usa las cantidades del reporte como VERDAD TÉCNICA.\n"
        f"⚠️ Usa las 'CONDICIONES COMERCIALES SUGERIDAS' del reporte para la sección de Notas.\n\n"
        f"{chat_history_text}"
        f"📌 **Manejo de conversación previa:**\n"
        f"- Si hay contexto previo, REFINA la cotización incorporando nuevos detalles\n"
        f"- Solo genera una cotización nueva si el usuario cambia completamente de tema\n\n"
        f"📌 **Reglas de productos:**\n"
        f"1. Término general → muestra todas las variantes disponibles\n"
        f"2. Sin variante especificada → incluye todas las opciones (ej. negro/plata y negro/blanco)\n"
        f"3. Producto exacto → solo esa opción\n"
        f"4. Si no está en catálogo, usa cotizaciones previas\n"
        f"5. Usa REPORTE DE CÁLCULO para cantidades cuando hay datos técnicos\n"
        f"6. Precios: catálogo actual > cotizaciones previas > WhatsApp > 'Consultar'\n\n"
        f"📌 **Fuentes (orden de prioridad):**\n"
        f"1. Catálogo actual (base de datos)\n"
        f"2. Cotizaciones previas (COT-IMPAG)\n"
        f"3. Conversaciones WhatsApp\n"
        f"4. Facturas/CFDIs (SOLO interno, NUNCA al cliente)\n"
        f"5. Catálogos de proveedores\n\n"
        f"📌 Productos agrícolas e insumos están exentos de IVA en México. Responde en español.\n\n"
        f"**📄 Contexto (cotizaciones previas, WhatsApp, documentos):**\n{context}\n\n"
        f"**👤 Cliente:** {customer_name if customer_name else 'A quien corresponda'} | "
        f"Ubicación: {customer_location if customer_location else 'A convenir'}\n\n"
        f"**🔍 Consulta:** {query}"
    )

    table_rules = (
        f"📌 **FORMATO ESTRICTO DE TABLA (5 columnas):**\n"
        f"| Descripción | Unidad | Cantidad | Precio Unitario | Importe |\n"
        f"|:---|:---:|:---:|:---:|:---:|\n"
        f"| Nombre del producto (especificaciones) | ROLLO | 28 | $2,250.00 MXN | $63,000.00 MXN |\n"
        f"- SIEMPRE 5 columnas. Info extra del producto va en Descripción, no en columnas extra.\n"
        f"- Precio Unitario e Importe: incluir $ y MXN. Sin precio: 'Consultar'.\n"
        f"- Cada pieza de la RECOMENDACIÓN DE CANTIDADES va en su PROPIA fila con su cantidad; nunca agrupes accesorios en un 'LOTE'. "
        f"Si alguna fila queda en 'Consultar', rotula el total como 'TOTAL (sin partidas por consultar)'.\n"
        f"- Números con comas como separadores de miles.\n"
        f"- Doble salto de línea entre secciones principales.\n"
    )

    # ── CALL 1: INTERNAL QUOTATION ──────────────────────────────────────────
    internal_prompt = (
        f"Genera la COTIZACIÓN INTERNA de IMPAG en formato markdown.\n\n"
        f"{shared_context}\n\n"
        f"**📦 Catálogo con detalles internos:**\n{matched_products_internal}\n\n"
        f"{table_rules}\n"
        f"**COTIZACIÓN INTERNA — incluye:**\n"
        f"- Proveedor, costo unitario, margen aplicado, precio final por producto\n"
        f"- Fuente de cada precio: 'Fuente: Base de Datos (ID: X)' o 'Fuente: Histórico'\n"
        f"- Costos de instalación y logística si aplican\n"
        f"- Notas internas (verificar disponibilidad, contactar proveedor, etc.)\n"
        f"- Tabla de 8 columnas:\n"
        f"| Descripción | Fuente | Proveedor | Costo Unitario | Margen | Precio Unitario | Cantidad | Importe |\n"
        f"|:---|:---|:---|:---:|:---:|:---:|:---:|:---:|\n"
        f"| Producto | Base de Datos | Proveedor ABC | $1,000.00 MXN | 30% | $1,300.00 MXN | 28 | $36,400.00 MXN |\n"
    )

    print("🔹 Generating internal quotation...")
    internal_response = llm.complete(internal_prompt)
    internal_quotation = internal_response.text

    # ── CALL 2: CUSTOMER QUOTATION ──────────────────────────────────────────
    customer_prompt = (
        f"Genera la COTIZACIÓN PARA CLIENTE de IMPAG en formato markdown limpio y profesional.\n\n"
        f"{shared_context}\n\n"
        f"**📦 Catálogo de productos:**\n{matched_products}\n\n"
        f"{table_rules}\n"
        f"**COTIZACIÓN CLIENTE — reglas:**\n"
        f"- NO incluir proveedor, costo unitario ni margen\n"
        f"- NO incluir especificaciones técnicas detalladas (solo dimensiones básicas si son necesarias)\n"
        f"- Tabla de 5 columnas:\n"
        f"| CONCEPTO | UNIDAD | CANTIDAD | P. UNITARIO | IMPORTE |\n"
        f"|:---|:---:|:---:|:---:|:---:|\n"
        f"| Nombre del producto (dimensiones básicas) | ROLLO | 10 | $63,500.00 MXN | $635,000.00 MXN |\n"
        f"- Incluir fila TOTAL al final de la tabla\n\n"
        f"**ESTRUCTURA DESPUÉS DE LA TABLA (en este orden exacto, cada sección UNA SOLA VEZ):**\n"
        f"1. Monto en palabras (una línea): (SEISCIENTOS TREINTA Y CINCO MIL PESOS 00/100 MXN)\n"
        f"2. ## Nota: — copia las 'CONDICIONES COMERCIALES SUGERIDAS' del reporte. Incluye ubicación: {customer_location if customer_location else 'A convenir'}\n"
        f"3. ## DATOS BANCARIOS\n"
        f"   DATOS BANCARIOS IMPAG TECH SAPI DE C V\n"
        f"   BBVA BANCOMER\n"
        f"   CUENTA CLABE: 012 180 001193473561\n"
        f"   NUMERO DE CUENTA: 011 934 7356\n"
        f"4. Firma (sin encabezado):\n"
        f"   Atentamente\n"
        f"   Juan Daniel Betancourt González\n"
        f"   Director de proyectos\n"
    )

    print("🔹 Generating customer quotation...")
    customer_response = llm.complete(customer_prompt)
    customer_quotation = customer_response.text

    quotation = (
        f"<!-- INTERNAL_QUOTATION_START -->\n"
        f"{internal_quotation}\n"
        f"<!-- INTERNAL_QUOTATION_END -->\n\n"
        f"<!-- CUSTOMER_QUOTATION_START -->\n"
        f"{customer_quotation}\n"
        f"<!-- CUSTOMER_QUOTATION_END -->"
    )
    return {'quotation': quotation, 'complexity_tier': tier, 'retrieved_chunk_ids': retrieved_chunk_ids,
            'quote_candidates': quote_candidates}