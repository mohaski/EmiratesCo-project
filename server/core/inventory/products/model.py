from pydantic import BaseModel, Field, field_validator
from typing import Optional, List, Dict, Any
from datetime import datetime

class RestockHistoryItem(BaseModel):
    id: int
    product_id: int
    product_name: str
    variant_name: str
    qty_added: float
    stock_before: float
    stock_after: float
    added_by: str
    added_at: datetime

    class Config:
        from_attributes = True


class CategoryCreate(BaseModel):
    name: str
    sub_categories: List[Dict[str, str]] = []

class SubCategoryCreate(BaseModel):
    name: str

class CategoryResponse(BaseModel):
    categoryId: int
    name: str # Category name (e.g. "Kenyan Profile")
    type: str # ID for frontend (e.g. "ke-profile")
    sub_categories: List[Dict[str, str]] = []

class PopularSizeRange(BaseModel):
    """A CEO-defined "this size sells well" band, mm, canonical wide/narrow.
    Drives glassOffcutService's offcut tiering — see _meets_popular_threshold.
    Per-VARIANT (not per-product) — different thicknesses/sizes of the same
    glass product can each have their own scrap threshold and popular sizes."""
    min_w: float
    max_w: float
    min_h: float
    max_h: float

class VariantCreate(BaseModel):
    attributes: Dict[str, Any] = {}
    # Never negative: a "-5" typo used to create a variant already below zero.
    stock_quantity: int = Field(default=0, ge=0)
    price: float = Field(default=0.0, ge=0)
    price_half: Optional[float] = Field(default=None, ge=0)
    price_unit: Optional[float] = Field(default=None, ge=0)
    length: Optional[float] = None
    width: Optional[float] = None
    height: Optional[float] = None
    unit_quantity: Optional[float] = None
    # Per-variant low-stock alarm threshold — defaults to 0 (no alarm) for every
    # newly-generated variant; the CEO sets a real value later from Manage Variants.
    low_stock_threshold: float = 0.0
    # Offcut tuning — per-variant (see PopularSizeRange) so e.g. a 4mm sheet and a
    # 12mm sheet of the same product can differ. Not required at creation: None
    # picks a context-aware default server-side (150mm for a has_dimensions=True
    # product, 2ft for a 1D bar/profile one — see products/service.py's
    # create_product) and is refined later per-variant via Manage Variants.
    # allow_rotation/popular_size_ranges are 2D (glass) only, ignored for 1D products.
    min_usable: Optional[float] = None
    allow_rotation: bool = True
    popular_size_ranges: List[PopularSizeRange] = []

class VariantUpdate(BaseModel):
    price: Optional[float] = None
    price_half: Optional[float] = None
    price_unit: Optional[float] = None
    length: Optional[float] = None
    width: Optional[float] = None
    height: Optional[float] = None
    unit_quantity: Optional[float] = None
    stock_change: Optional[int] = None
    low_stock_threshold: Optional[float] = None
    min_usable: Optional[float] = None
    allow_rotation: Optional[bool] = None
    # Full replace (not merged) when provided — the CEO always resends the complete
    # list from Manage Variants, same as how a fresh set of ranges is authored.
    popular_size_ranges: Optional[List[PopularSizeRange]] = None
    # Merged into the variant's existing attributes dict (not replaced) — lets the
    # CEO backfill a newly-added attribute class onto pre-existing variants from
    # Manage Variants without needing to also resend every attribute already set.
    attributes: Optional[Dict[str, Any]] = None

class VariantResponse(BaseModel):
    variantId: int
    name: Optional[str]
    attributes: Dict[str, Any]
    stock_quantity: int
    price: float
    price_half: Optional[float]
    price_unit: Optional[float]
    length: Optional[float] = None
    width: Optional[float] = None
    height: Optional[float] = None
    unit_quantity: Optional[float] = None
    low_stock_threshold: float = 0.0
    min_usable: float = 150.0
    allow_rotation: bool = True
    popular_size_ranges: List[PopularSizeRange] = []


class ProductCreate(BaseModel):
    name: str
    itemCode: Optional[str] = None
    category_id: int
    sub_category: Optional[str] = None
    description: Optional[str] = None
    image_url: Optional[str] = None

    trackOffcuts: bool = False
    alarm_quantity: int = 0
    unit: str = "ft"
    # 'counted' | 'open_container' -- see entities/products.py. Only meaningful
    # for trackOffcuts=False accessories: 'open_container' stops counting
    # anything below a whole pack, because the pack's real contents vary.
    unit_stock_mode: str = "counted"

    applicable_attributes: List[str] = []
    has_dimensions: bool = False
    # Which of applicable_attributes (plus "Dimensions" when has_dimensions=True) to
    # ignore when deciding whether two variants share an offcut/stock pool — see
    # core/inventory/poolKey.py. None keeps the automatic rule (ignore "Dimensions"
    # and any custom-typed attribute); explicit (even []) always wins from then on.
    pool_ignored_attributes: Optional[List[str]] = None

    variants: List[VariantCreate] = []

class ProductCreateResponse(BaseModel):
    message: str
    id: int
    
class ProductUpdateRequest(BaseModel):
    name: Optional[str] = None
    itemCode: Optional[str] = None
    category_id: Optional[int] = None
    sub_category: Optional[str] = None
    description: Optional[str] = None
    image_url: Optional[str] = None

    trackOffcuts: Optional[bool] = None
    alarm_quantity: Optional[int] = None
    unit: Optional[str] = None
    # 'counted' | 'open_container' -- see entities/products.py. Only meaningful
    # for trackOffcuts=False accessories: 'open_container' stops counting
    # anything below a whole pack, because the pack's real contents vary.
    unit_stock_mode: Optional[str] = None

    applicable_attributes: Optional[List[str]] = None
    has_dimensions: Optional[bool] = None
    # CEO-chosen default value per attribute class — see entities/products.py.
    default_attributes: Optional[Dict[str, str]] = None
    # See core/inventory/poolKey.py — explicit override of which attributes to
    # ignore when pooling offcuts/stock across variants.
    pool_ignored_attributes: Optional[List[str]] = None

class ProductUpdateResponse(BaseModel):
    message: str
    id: int

class ProductResponse(BaseModel):
    productId: int
    name: str
    itemCode: Optional[str]
    category_id: int
    sub_category: Optional[str]
    description: Optional[str]
    image_url: Optional[str]
    
    has_variants: bool
    stock_quantity: int

    track_offcuts: bool = False
    unit: str = "ft"
    unit_stock_mode: str = "counted"

    applicable_attributes: List[str] = []
    has_dimensions: bool = False
    pool_ignored_attributes: Optional[List[str]] = None
    default_attributes: Optional[Dict[str, str]] = None

    @field_validator("default_attributes", mode="before")
    @classmethod
    def _coerce_default_attributes(cls, v):
        # A few legacy rows carry a JSON array (e.g. `[null]`) in this column
        # instead of an object -- ORM loads don't validate on read, so that
        # reaches here as-is. Treat anything that isn't a dict as "no defaults
        # set" instead of failing response serialization for the WHOLE product
        # list over a handful of malformed rows.
        return v if isinstance(v, dict) else None

    # Computed or Relation
    variants: List[VariantResponse] = []
    

class StockAvailabilityResponse(BaseModel):
    message: str

class StockQuantityUpdateRequest(BaseModel):
    stock: int

class OffcutResponse(BaseModel):
    offcutId: int
    product_id: int
    variant_id: Optional[int]
    length: float
    width: Optional[float] = None
    height: Optional[float] = None
    status: str = "available"
    quantity: int
    # Provisional offcuts: the open sale windows this piece depends on - [{orderId, window,
    # cashier}]. Empty for an ordinary offcut. The piece is only on paper until they are paid.
    provisional: List[dict] = []

    class Config:
        from_attributes = True


class OffcutCreate(BaseModel):
    """A manager-entered offcut piece — one row of a bulk 'Add Offcuts' submission.
    For a 2D (has_dimensions) product, width+height are required (mm); for a 1D
    (bar/profile) product, length is required, in the product's own unit."""
    variant_id: Optional[int] = None
    length: Optional[float] = None
    width: Optional[float] = None
    height: Optional[float] = None
    quantity: int = 1


class OffcutAdminRow(BaseModel):
    """One row of the CEO-only "Offcut Management" listing — an Offcut joined with
    enough of its product/variant to be identifiable and editable without the
    client having to cross-reference the product catalogue. `unit` and
    `has_dimensions` come from the product and tell the client which size fields
    are meaningful (length for 1D bars/profiles, width x height mm for 2D glass)."""
    offcutId: int
    product_id: int
    product_name: str
    unit: str
    has_dimensions: bool
    variant_id: Optional[int] = None
    variant_label: Optional[str] = None
    length: float
    width: Optional[float] = None
    height: Optional[float] = None
    quantity: int
    # Provisional (see OffcutResponse): read-only in Offcut Management until its windows close.
    provisional: List[dict] = []
    # The numbers cutting worksheets print for the pieces in this row (offcutLedger).
    piece_ids: List[int] = []
    status: str
    source_item_id: Optional[int] = None
    created_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class OffcutAdminUpdate(BaseModel):
    """CEO correction of a single offcut row's measured size and/or piece count.
    Every field is optional — only what's sent is changed. Which size fields are
    accepted depends on the product (see OffcutAdminRow)."""
    length: Optional[float] = None
    width: Optional[float] = None
    height: Optional[float] = None
    quantity: Optional[int] = None


class OffcutBulkDeleteRequest(BaseModel):
    offcut_ids: List[int]


class OffcutBulkDeleteResponse(BaseModel):
    deleted: int
    offcut_ids: List[int]


class GlassCutPreviewCut(BaseModel):
    l: float
    w: float
    qty: int = 1
    u: str = "mm"  # 'ft' | 'inch' | 'mm' — matches GlassCalculator's per-cut unit dropdown
    source_pref: Optional[str] = None  # "new" - this cut comes from a new sheet (see glassOffcutService.wants_new_source)


class GlassCutPreviewRequest(BaseModel):
    variant_id: Optional[int] = None
    cuts: List[GlassCutPreviewCut]
    # Editing a saved order: the preview reverses that item with these cut answers first,
    # as the edit will (see LineItemsFeasibilityRequest).
    edit_order_id: Optional[int] = None
    edit_item_id: Optional[int] = None
    edit_answers: Optional[Dict[str, Dict[str, Any]]] = None
    # The sale window (its held order id) this preview is for, so its own held remainders
    # count (core/inventory/holdScope.py). Must be the caller's own open window.
    hold_order_id: Optional[int] = None


class OffcutReplacementPreviewPiece(BaseModel):
    width: float
    height: float


class OffcutReplacementPreviewRequest(BaseModel):
    """Dry-run: given cut pieces whose recorded source turned out to be wrong
    (the cutter missed), what replacement offcut/sheet would supply them?"""
    variant_id: Optional[int] = None
    pieces: List[OffcutReplacementPreviewPiece]
    forced_offcut_id: Optional[int] = None


class LineItemsFeasibilityRequest(BaseModel):
    """Generic across product families (profile bars, glass sheets, ...) —
    line_items is whatever shape inventoryService._process_line_items already
    knows how to dispatch (profile-full/half/cut, sheet-full/half, glass-cut, ...)."""
    variant_id: Optional[int] = None
    line_items: List[Dict[str, Any]]
    # Set when the item belongs to an order being EDITED: the dry run first gives that
    # order's own material back, as the edit itself will (inventoryService._simulate_edit_return).
    edit_order_id: Optional[int] = None
    # The item of that order being changed, and the cut answers given for it in the
    # calculator: the dry run reverses it exactly as the edit will (joined pieces included).
    edit_item_id: Optional[int] = None
    edit_answers: Optional[Dict[str, Dict[str, Any]]] = None


class LineItemsFeasibilityResponse(BaseModel):
    ok: bool
    message: Optional[str] = None


