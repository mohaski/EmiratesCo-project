from fastapi import Depends, HTTPException, status
from sqlmodel import Session, select, col, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload
from typing import List, Optional, Dict, Any
from entities.products import Product, Category
from entities.variants import Variant
from . import model
from db.database import get_session
from core.userManagement.authService import get_current_user
from loggiing import logger
from utils import require_role
from core.inventory.openContainers.service import convert_product_stock_mode
from core.audit.opContext import stock_operation
from entities.opJournal import OP_OFFCUT_ADMIN, OP_OFFCUT_ENTRY, OP_RESTOCK


def create_product(
    product_data: model.ProductCreate, 
    db: Session = Depends(get_session), 
    current_user=Depends(get_current_user)
) -> model.ProductCreateResponse:
    """
    Create a new product with optional variants.
    """
    try:
        # Debug Log
        logger.info(f"Creating Product: {product_data.name}")
        logger.info(f"Variants Payload ({len(product_data.variants)}): {product_data.variants}")
        
        # Role enforced by the controller (require_roles(*CATALOG_ROLES)).
        
        # 1. Check Duplicates — name only needs to be unique within the same category
        # (e.g. "Jam" can exist under both Tanzanian Profile and Euro Profile).
        query = select(Product).where(
            Product.name == product_data.name,
            Product.category_id == product_data.category_id,
        )
        if db.exec(query).first():
            raise HTTPException(status_code=400, detail="Product with this name already exists in this category")

        # 2. Every product must have at least one variant — price/stock/dimensions live there.
        if not product_data.variants:
            raise HTTPException(status_code=400, detail="Product must have at least one variant")
        initial_stock = sum(v.stock_quantity for v in product_data.variants)

        # Offcut tuning (min_usable/allow_rotation/popular_size_ranges) is per-VARIANT
        # now (see VariantCreate) — each variant gets a context-aware default (see the
        # min_usable default below) and the CEO refines it afterward via Manage
        # Variants, so nothing is required up front here regardless of has_dimensions.

        # 3. Create Product Entity
        new_product = Product(
            name=product_data.name,
            itemCode=product_data.itemCode,
            category_id=product_data.category_id,
            sub_category=product_data.sub_category,
            description=product_data.description,
            image_url=product_data.image_url,

            track_offcuts=product_data.trackOffcuts,
            alarm_quantity=product_data.alarm_quantity,
            unit=product_data.unit,
            unit_stock_mode=product_data.unit_stock_mode,

            applicable_attributes=product_data.applicable_attributes,
            has_dimensions=product_data.has_dimensions,
            pool_ignored_attributes=product_data.pool_ignored_attributes,

            has_variants=True,
            stock_quantity=initial_stock
        )
        db.add(new_product)
        db.flush() # Generate ID but stay in transaction
        db.refresh(new_product)

        # 4. Create Variants
        for v_data in product_data.variants:
            # Generate Name
            v_name = " - ".join(str(v) for v in v_data.attributes.values())

            new_variant = Variant(
                product_id=new_product.productId,
                name=v_name,
                attributes=v_data.attributes,
                stock_quantity=v_data.stock_quantity,
                price=v_data.price,
                price_half=v_data.price_half,
                price_unit=v_data.price_unit,
                length=v_data.length,
                width=v_data.width,
                height=v_data.height,
                unit_quantity=v_data.unit_quantity,
                low_stock_threshold=v_data.low_stock_threshold,
                min_usable=v_data.min_usable if v_data.min_usable is not None else (150.0 if product_data.has_dimensions else 2.0),
                allow_rotation=v_data.allow_rotation,
                popular_size_ranges=[r.dict() for r in v_data.popular_size_ranges],
            )
            db.add(new_variant)

        db.commit()

        logger.info(f"Product created: {new_product.name} ({len(product_data.variants)} variant(s))")
        return model.ProductCreateResponse(message="Product created successfully", id=new_product.productId)

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Create Product Error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

def getAllProducts(
    skip: int = 0, 
    limit: Optional[int] = None, 
    search: Optional[str] = None,
    category_id: Optional[int] = None,
    db: Session = Depends(get_session)
) -> List[Product]: # Return Entity list, let FastAPI serialization handle Pydantic conversion
    try:
        # ProductResponse serializes .variants, which is a lazy relationship — without
        # eager loading an unbounded list costs one extra query PER product. selectinload
        # keeps the whole catalogue at two queries total, which is what makes dropping
        # the old default limit=100 (it was hiding products) cheap.
        query = (
            select(Product)
            .options(selectinload(Product.variants))
            .order_by(Product.productId)
        )

        if search:
            query = query.where(
                or_(
                    col(Product.name).ilike(f"%{search}%")
                )
            )
            
        if category_id:
            query = query.where(Product.category_id == category_id)

        # Paginate only when asked to — filters must be applied first so skip/limit
        # slice the matching rows, not the whole table.
        if skip:
            query = query.offset(skip)
        if limit is not None:
            query = query.limit(limit)

        products = db.exec(query).all()
        return products
    except Exception as e:
        logger.error(f"Get Products Error: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch products")

@stock_operation(OP_RESTOCK, order_arg=None)
def update_product(
    product_id: int, 
    update_data: model.ProductUpdateRequest, 
    db: Session = Depends(get_session),
    current_user = Depends(get_current_user)
) -> model.ProductUpdateResponse:
    try:
        product = db.get(Product, product_id)
        if not product:
            logger.warning(f"Product {product_id} not found.")
            raise HTTPException(status_code=404, detail="Product not found")

        update_dict = update_data.dict(exclude_unset=True)

        if 'name' in update_dict and not (update_dict['name'] or '').strip():
            raise HTTPException(status_code=400, detail="The product name can't be blank.")
        if 'name' in update_dict:
            update_dict['name'] = update_dict['name'].strip()

        # Offcut tracking and open-pack stock can't be combined. Checked on the state the
        # request LEAVES the product in — the mode-switch check below alone let "turn on
        # offcuts" through for a product already in open-pack mode. A product that is
        # already in that state (older data) can still be edited otherwise.
        final_track = update_dict.get('trackOffcuts', update_dict.get('track_offcuts', product.track_offcuts))
        final_mode = update_dict.get('unit_stock_mode') or product.unit_stock_mode or 'counted'
        already_mixed = bool(product.track_offcuts) and (product.unit_stock_mode or 'counted') == 'open_container'
        if final_track and final_mode == 'open_container' and not already_mixed:
            raise HTTPException(
                status_code=400,
                detail="A product can't both track offcuts and be sold from open packs — turn one of them off.",
            )

        # unit_stock_mode is not a plain field write: the two modes keep
        # stock_quantity in DIFFERENT units (pieces vs whole packs), so
        # switching has to convert every variant's existing figure or every
        # stock number for this product silently changes meaning. Handled
        # before the generic loop, and skipped by it.
        new_mode = update_dict.pop('unit_stock_mode', None)
        if new_mode and new_mode not in ('counted', 'open_container'):
            raise HTTPException(status_code=400, detail=f"Unknown stock mode '{new_mode}'")
        if new_mode and new_mode != (product.unit_stock_mode or 'counted'):
            if new_mode == 'open_container' and product.track_offcuts:
                raise HTTPException(
                    status_code=400,
                    detail="Open-container tracking is for accessories only — this product cuts "
                           "from tracked offcuts, which already measures what's left.",
                )
            convert_product_stock_mode(product, new_mode, db, current_user)
            product.unit_stock_mode = new_mode

        # Map camelCase field names to entity column names
        field_map = {'trackOffcuts': 'track_offcuts'}
        for key, value in update_dict.items():
            setattr(product, field_map.get(key, key), value)
            
        db.add(product)
        db.commit()
        db.refresh(product)
        
        return model.ProductUpdateResponse(message="Product updated", id=product.productId)
    except HTTPException:
        # Deliberate 4xx from the validation above (e.g. an invalid stock-mode
        # switch) -- must not be reshaped into a 500 by the catch-all below,
        # or the UI shows "server error" instead of the actual reason.
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Update Product Error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

def remove_product(product_id: int, db: Session = Depends(get_session), current_user = Depends(get_current_user)):
    try:
        product = db.get(Product, product_id)
        if not product:
            logger.warning(f"Product {product_id} not found for stock update.")
            raise HTTPException(status_code=404, detail="Product not found")
        db.delete(product)
        db.commit()
        return {"message": "Product deleted", "id": product_id}
    except HTTPException:
        raise
    except IntegrityError as e:
        db.rollback()
        logger.error(f"Remove Product Error (IntegrityError): {e}", exc_info=True)
        raise HTTPException(
            status_code=409,
            detail="Cannot delete this product because it has related order or stock history. "
                   "Remove those records first, or keep the product instead of deleting it.",
        )
    except Exception as e:
        db.rollback()
        logger.error(f"Remove Product Error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not delete this product. Please try again.")

# --- VARIANT MANAGEMENT ---

def add_variant(product_id: int, variant_data: model.VariantCreate, db: Session = Depends(get_session)):
    try:
        product = db.get(Product, product_id, with_for_update=True, populate_existing=True)  # its stock total changes below

        # 1. Generate Name (Strict)
        final_name = " - ".join(str(v) for v in variant_data.attributes.values())

        # 2. Create Variant
        variant = Variant(
            product_id=product_id,
            name=final_name,
            attributes=variant_data.attributes,
            stock_quantity=variant_data.stock_quantity,
            price=variant_data.price,
            price_half=variant_data.price_half,
            price_unit=variant_data.price_unit,
            length=variant_data.length,
            width=variant_data.width,
            height=variant_data.height,
            unit_quantity=variant_data.unit_quantity,
            low_stock_threshold=variant_data.low_stock_threshold,
            min_usable=variant_data.min_usable if variant_data.min_usable is not None else (150.0 if product and product.has_dimensions else 2.0),
            allow_rotation=variant_data.allow_rotation,
            popular_size_ranges=[r.dict() for r in variant_data.popular_size_ranges],
        )
        db.add(variant)
        if product and product.has_dimensions:
            share_popular_ranges(db, variant, variant.popular_size_ranges or None)

        # 2. Update Parent Product Stock
        # We must keep the cache in sync
        if product:
            product.has_variants = True
            product.stock_quantity = (product.stock_quantity or 0) + variant.stock_quantity
            db.add(product)

        db.commit()
        db.refresh(variant)
        return variant
    except Exception as e:
        db.rollback()
        logger.error(f"Add Variant Error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

def share_popular_ranges(db: Session, variant: Variant, ranges=None) -> None:
    """Glass popular sizes belong to the variant's offcut POOL (one glass type and thickness,
    every sheet size - see poolKey.py), so they are entered once: `ranges` given -> written to
    every variant of the pool; None -> the variant takes its pool's (a sheet size added later).
    The engine reads them pool-wide as well (glassOffcutService.popular_ranges)."""
    from core.inventory.poolKey import pool_sibling_variants

    db.flush()  # a new variant needs its id to be told apart from its siblings
    siblings = pool_sibling_variants(db, variant)
    if ranges is None:
        merged = list(variant.popular_size_ranges or [])
        for sibling in siblings:
            merged += [r for r in (sibling.popular_size_ranges or []) if r not in merged]
        variant.popular_size_ranges = merged
        db.add(variant)
        return
    unique = []
    for r in ranges:
        if dict(r) not in unique:          # the same range entered twice is one range
            unique.append(dict(r))
    for v in (variant, *siblings):
        v.popular_size_ranges = [dict(r) for r in unique]
        db.add(v)


def add_variants_bulk(product_id: int, variants_data: List[model.VariantCreate], db: Session = Depends(get_session)):
    """Create multiple variants for a product in a single transaction (used by the
    'Add Variant' matrix generator, which can produce more than one variant at once)."""
    try:
        product = db.get(Product, product_id, with_for_update=True, populate_existing=True)  # its stock total changes below
        if not product:
            raise HTTPException(status_code=404, detail="Product not found")
        if not variants_data:
            raise HTTPException(status_code=400, detail="At least one variant is required")

        created = []
        total_stock = 0.0
        for variant_data in variants_data:
            final_name = " - ".join(str(v) for v in variant_data.attributes.values())
            variant = Variant(
                product_id=product_id,
                name=final_name,
                attributes=variant_data.attributes,
                stock_quantity=variant_data.stock_quantity,
                price=variant_data.price,
                price_half=variant_data.price_half,
                price_unit=variant_data.price_unit,
                length=variant_data.length,
                width=variant_data.width,
                height=variant_data.height,
                unit_quantity=variant_data.unit_quantity,
                low_stock_threshold=variant_data.low_stock_threshold,
                min_usable=variant_data.min_usable if variant_data.min_usable is not None else (150.0 if product.has_dimensions else 2.0),
                allow_rotation=variant_data.allow_rotation,
                popular_size_ranges=[r.dict() for r in variant_data.popular_size_ranges],
            )
            db.add(variant)
            if product.has_dimensions:
                share_popular_ranges(db, variant, variant.popular_size_ranges or None)
            created.append(variant)
            total_stock += variant_data.stock_quantity

        product.has_variants = True
        product.stock_quantity = (product.stock_quantity or 0) + total_stock
        db.add(product)

        db.commit()
        for v in created:
            db.refresh(v)
        return created
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Add Variants Bulk Error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@stock_operation(OP_RESTOCK, order_arg=None)
def update_variant(variant_id: int, update_data: model.VariantUpdate, db: Session = Depends(get_session), current_user=None):
    try:
        # A stock change is read-modify-write on the counters a sale (or sale window) may be
        # changing right now: lock and re-read them, variant then product - the order every
        # sale path locks in (inventoryService.lock_stock_rows) - or one update is lost.
        if update_data.stock_change:
            variant = db.get(Variant, variant_id, with_for_update=True, populate_existing=True)
        else:
            variant = db.get(Variant, variant_id)
        if not variant:
             raise HTTPException(status_code=404, detail="Variant not found")

        for label, value in (("price", update_data.price), ("half price", update_data.price_half),
                             ("unit price", update_data.price_unit)):
             if value is not None and value < 0:
                  raise HTTPException(status_code=400, detail=f"The {label} can't be negative.")

        # 1. Update Prices
        if update_data.price is not None:
             logger.info(f"Updating Variant {variant_id} Price: {variant.price} -> {update_data.price}")
             variant.price = update_data.price

        if update_data.price_half is not None:
             variant.price_half = update_data.price_half

        if update_data.price_unit is not None:
             variant.price_unit = update_data.price_unit

        if update_data.length is not None:
             variant.length = update_data.length

        if update_data.width is not None:
             variant.width = update_data.width

        if update_data.height is not None:
             variant.height = update_data.height

        if update_data.unit_quantity is not None:
             variant.unit_quantity = update_data.unit_quantity

        if update_data.low_stock_threshold is not None:
             variant.low_stock_threshold = update_data.low_stock_threshold

        if update_data.min_usable is not None:
             variant.min_usable = update_data.min_usable

        if update_data.allow_rotation is not None:
             variant.allow_rotation = update_data.allow_rotation

        if update_data.popular_size_ranges is not None:
             variant.popular_size_ranges = [r.dict() for r in update_data.popular_size_ranges]

        if update_data.attributes is not None:
             merged_attrs = {**(variant.attributes or {}), **update_data.attributes}
             variant.attributes = merged_attrs
             variant.name = " - ".join(str(v) for v in merged_attrs.values())

        if update_data.popular_size_ranges is not None:
             owner = db.get(Product, variant.product_id)
             if owner is not None and owner.has_dimensions:
                  share_popular_ranges(db, variant, variant.popular_size_ranges)

        # 2. Update Stock (Delta). A 0 change (sent with every price-only save) moves nothing
        # and must not write a "restock, change 0" audit row.
        if update_data.stock_change:
             # Only a decrease is checked: a row that is already negative (older data) can
             # still be topped up.
             if update_data.stock_change < 0 and (variant.stock_quantity or 0) + update_data.stock_change < 0:
                  raise HTTPException(
                      status_code=400,
                      detail=f"Can't remove {abs(update_data.stock_change):g} — only {variant.stock_quantity or 0:g} in stock.",
                  )
             logger.info(f"Adjusting Variant {variant_id} Stock: {variant.stock_quantity} + {update_data.stock_change}")

             old_stock = variant.stock_quantity
             variant.stock_quantity += update_data.stock_change

             # Sync Parent
             product = db.get(Product, variant.product_id, with_for_update=True, populate_existing=True)
             if product:
                  product.stock_quantity = (product.stock_quantity or 0) + update_data.stock_change
                  db.add(product)

             if current_user is not None:
                  from entities.editHistory import EditHistory
                  from uuid import UUID
                  db.add(EditHistory(
                      entity_type='restock',
                      entity_id=variant.product_id,
                      edited_by=UUID(current_user.userId),
                      action='restock',
                      before_snapshot={
                          'variant_id': variant_id,
                          'variant_name': variant.name or '',
                          'product_name': product.name if product else '',
                          'stock_quantity': old_stock,
                      },
                      after_snapshot={
                          'variant_id': variant_id,
                          'variant_name': variant.name or '',
                          'product_name': product.name if product else '',
                          'stock_quantity': float(variant.stock_quantity),
                          'change': update_data.stock_change,
                      },
                      notes=current_user.username,
                  ))

        db.add(variant)
        db.commit()
        db.refresh(variant)
        return variant
    except HTTPException:
        # 404/400 above must reach the client as themselves, not as a 500.
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Update Variant Error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

def remove_variant(variant_id: int, db: Session = Depends(get_session)) -> dict:
    try:
        variant = db.get(Variant, variant_id)
        if not variant:
            raise HTTPException(status_code=404, detail="Variant not found")

        product = db.get(Product, variant.product_id)
        removed_stock = variant.stock_quantity or 0

        db.delete(variant)
        db.flush()

        if product:
            product.stock_quantity = max(0, (product.stock_quantity or 0) - removed_stock)
            db.add(product)

        db.commit()
        return {"message": "Variant deleted", "id": variant_id}
    except HTTPException:
        raise
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=400,
            detail="Cannot delete this variant — it has order or offcut history linked to it. Set its stock to 0 instead.",
        )
    except Exception as e:
        db.rollback()
        logger.error(f"Remove Variant Error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not delete this variant. Please try again.")

# --- CATEGORIES ---

def create_category(category_data: model.CategoryCreate, db: Session = Depends(get_session)) -> Category:
    try:
        # Generate slugified type
        import re
        slug = re.sub(r'[^a-z0-9]+', '-', category_data.name.lower()).strip('-')
        
        # Check if type exists
        existing = db.exec(select(Category).where(Category.type == slug)).first()
        if existing:
             raise HTTPException(status_code=400, detail=f"Category '{category_data.name}' already exists.")

        new_cat = Category(name=category_data.name, type=slug)
        db.add(new_cat)
        db.commit()
        db.refresh(new_cat)
        return new_cat
    except HTTPException:
        # "already exists" (400) is the cashier's answer - it was being turned into a 500.
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Create Category Error: {e}")
        raise HTTPException(status_code=500, detail="Could not create this category. Please try again.")

def getAllCategories(db: Session = Depends(get_session)):
    # Ordered by categoryId (creation order) — an unordered SELECT returns rows in
    # physical storage order, which drifts after any UPDATE to a row (e.g. adding a
    # sub-category) and reshuffles the category tabs/cards in the UI unpredictably.
    return db.exec(select(Category).order_by(Category.categoryId)).all()

def add_subcategory(category_id: int, name: str, db: Session = Depends(get_session)) -> Category:
    try:
        import re
        category = db.get(Category, category_id)
        if not category:
            raise HTTPException(status_code=404, detail="Category not found")

        slug = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')
        subs = list(category.sub_categories or [])
        if any(s.get('id') == slug for s in subs):
            raise HTTPException(status_code=400, detail=f"Sub-category '{name}' already exists.")

        subs.append({'id': slug, 'label': name})
        category.sub_categories = subs
        db.add(category)
        db.commit()
        db.refresh(category)
        return category
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Add Sub-Category Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

def delete_category(category_id: int, db: Session) -> dict:
    """Remove an empty category. Refused while any product is filed under it — the
    catalogue "×" used to only hide it on screen, so it came back on the next refresh."""
    category = db.get(Category, category_id)
    if not category:
        raise HTTPException(status_code=404, detail="Category not found")
    used = db.exec(select(Product.name).where(Product.category_id == category_id)).all()
    if used:
        shown = ", ".join(used[:5]) + (f" and {len(used) - 5} more" if len(used) > 5 else "")
        raise HTTPException(status_code=409, detail=f"'{category.name}' still has {len(used)} product(s): {shown}. Move or delete them first.")
    db.delete(category)
    db.commit()
    return {"message": "Category deleted", "id": category_id}


def remove_subcategory(category_id: int, sub_id: str, db: Session) -> Category:
    """Remove an unused sub-category from a category (refused while products use it)."""
    category = db.get(Category, category_id)
    if not category:
        raise HTTPException(status_code=404, detail="Category not found")
    subs = list(category.sub_categories or [])
    if not any(s.get('id') == sub_id for s in subs):
        raise HTTPException(status_code=404, detail="Sub-category not found")
    used = db.exec(select(Product.name).where(Product.category_id == category_id, Product.sub_category == sub_id)).all()
    if used:
        shown = ", ".join(used[:5]) + (f" and {len(used) - 5} more" if len(used) > 5 else "")
        raise HTTPException(status_code=409, detail=f"This sub-category still has {len(used)} product(s): {shown}. Move them first.")
    category.sub_categories = [s for s in subs if s.get('id') != sub_id]
    db.add(category)
    db.commit()
    db.refresh(category)
    return category

# --- STOCK ---

@stock_operation(OP_RESTOCK, order_arg=None)
def update_simple_product_stock(product_id: int, stock_change: int, db: Session, current_user=None) -> dict:
    """
    Add or remove stock from a simple (non-variant) product.
    stock_change can be positive (add) or negative (remove).
    """
    try:
        # Locked and re-read: a sale may be changing this stock right now (see update_variant).
        product = db.get(Product, product_id, with_for_update=True, populate_existing=True)
        if not product:
            raise HTTPException(status_code=404, detail="Product not found")
        if product.has_variants:
            raise HTTPException(status_code=400, detail="Use variant endpoints to update stock for variable products")
        old_qty = product.stock_quantity or 0
        new_qty = old_qty + stock_change
        if new_qty < 0:
            raise HTTPException(status_code=400, detail=f"Insufficient stock. Current: {product.stock_quantity}")
        product.stock_quantity = new_qty
        db.add(product)

        if current_user is not None:
            from entities.editHistory import EditHistory
            from uuid import UUID
            db.add(EditHistory(
                entity_type='restock',
                entity_id=product_id,
                edited_by=UUID(current_user.userId),
                action='restock',
                before_snapshot={
                    'product_name': product.name,
                    'stock_quantity': old_qty,
                },
                after_snapshot={
                    'product_name': product.name,
                    'stock_quantity': new_qty,
                    'change': stock_change,
                },
                notes=current_user.username,
            ))

        db.commit()
        db.refresh(product)
        logger.info(f"Stock updated for product {product_id}: {product.stock_quantity}")
        return {"message": "Stock updated", "id": product_id, "stock_quantity": product.stock_quantity}
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Update Stock Error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

def get_restock_history(
    db: Session,
    skip: int = 0,
    limit: int = 100,
    product_id: Optional[int] = None,
) -> list:
    from entities.editHistory import EditHistory
    stmt = (
        select(EditHistory)
        .where(EditHistory.entity_type == 'restock')
        .order_by(EditHistory.edited_at.desc())
        .offset(skip)
        .limit(limit)
    )
    if product_id is not None:
        stmt = stmt.where(EditHistory.entity_id == product_id)

    rows = db.exec(stmt).all()
    results = []
    for r in rows:
        before = r.before_snapshot or {}
        after = r.after_snapshot or {}
        results.append(model.RestockHistoryItem(
            id=r.id,
            product_id=r.entity_id,
            product_name=after.get('product_name') or before.get('product_name', ''),
            variant_name=after.get('variant_name', ''),
            qty_added=float(after.get('change', 0)),
            stock_before=float(before.get('stock_quantity', 0)),
            stock_after=float(after.get('stock_quantity', 0)),
            added_by=r.notes or str(r.edited_by),
            added_at=r.edited_at,
        ))
    return results


def get_offcuts_for_product(
    product_id: int,
    db: Session,
    variant_id: Optional[int] = None,
    hold_order_id: Optional[int] = None,
    for_item_id: Optional[int] = None,
):
    """Return all available (non-scrap) offcut pieces for a product, largest first.
    `variant_id`, when given, scopes to that variant's whole pool (every variant
    sharing its non-size attributes — see core/inventory/poolKey.py), not just
    that exact variant, so e.g. picking a manual offcut for a 5.8m White bar
    also surfaces offcuts left over from a 6m White bar.

    `for_item_id` (with `hold_order_id`): the window line being reopened. Its window's held
    remainders that this line - or a line after it in the cart - produced are left out: a
    cart change rebuilds the window line by line in cart order, so when it reaches this line
    those remainders don't exist yet (9ft cut from a new 21ft bar: the 12ft left over is
    that very bar). Offered, a pick of one was silently dropped on save."""
    from entities.offcuts import Offcut
    from entities.variants import Variant
    from core.inventory.poolKey import compute_pool_key
    from core.inventory import holdScope

    stmt = (
        select(Offcut)
        .where(Offcut.product_id == product_id, Offcut.quantity > 0, Offcut.status == "available",
               # Public pieces, plus the asking sale window's own held remainders
               # (core/inventory/holdScope.py). The caller has checked it owns that window.
               or_(Offcut.held_by_order_id.is_(None), Offcut.held_by_order_id == hold_order_id)
               if hold_order_id else Offcut.held_by_order_id.is_(None))
        .order_by(Offcut.length.desc(), (Offcut.width * Offcut.height).desc())
    )
    if variant_id is not None:
        variant = db.get(Variant, variant_id)
        pool_key = compute_pool_key(db, variant) if variant else ""
        stmt = stmt.where(Offcut.pool_key == pool_key)
    rows = db.exec(stmt).all()
    not_yet = (_remainders_not_yet_made(db, rows, hold_order_id, for_item_id)
               if hold_order_id and for_item_id else {})
    # Provisional pieces (switch on) are listed like any other, with the open windows they
    # depend on, so the till can badge them (holdScope.describe_rows).
    provisional = holdScope.describe_rows(db, rows)
    out = []
    for r in rows:
        left = r.quantity - not_yet.get(r.offcutId, 0)
        if left > 0:
            out.append(model.OffcutResponse.model_validate(r).model_copy(
                update={"quantity": left, "provisional": provisional.get(r.offcutId, [])}))
    return out


def _remainders_not_yet_made(db: Session, rows, hold_order_id: int, for_item_id: int) -> dict:
    """{row id: units to leave out}: the window's own remainders produced by `for_item_id` or a
    later line of the same window (by cart position). The ledger says exactly which pieces of a
    pooled row came from which item, so a same-size remainder from an EARLIER line - one this
    line really can cut from - stays listed. The window's own rows are the ones it holds
    (switch off) or the ones marked for it (provisional offcuts on)."""
    from entities.offcutLedger import OffcutPiece, STATE_AVAILABLE
    from entities.orderItems import OrderItem

    items = db.exec(select(OrderItem.item_id, OrderItem.position)
                    .where(OrderItem.order_id == hold_order_id)).all()
    position = {item_id: pos for item_id, pos in items}
    if for_item_id not in position:
        return {}
    not_yet = [i for i, pos in position.items() if (pos, i) >= (position[for_item_id], for_item_id)]
    own_ids = [r.offcutId for r in rows
               if r.held_by_order_id == hold_order_id or hold_order_id in (r.provisional_for or [])]
    if not own_ids or not not_yet:
        return {}
    counts: dict = {}
    for row_id in db.exec(select(OffcutPiece.offcut_row_id).where(
            OffcutPiece.offcut_row_id.in_(own_ids),
            OffcutPiece.state == STATE_AVAILABLE,
            OffcutPiece.produced_by_item_id.in_(not_yet))).all():
        counts[row_id] = counts.get(row_id, 0) + 1
    return counts


@stock_operation(OP_OFFCUT_ENTRY, order_arg=None)
def add_offcuts_bulk(
    product_id: int,
    offcuts_data: List["model.OffcutCreate"],
    db: Session,
    current_user=None,
) -> List["Offcut"]:
    """Manager-entered offcuts — leftover pieces measured by hand and added straight
    into the pickable pool, as opposed to the ones a cutting job creates automatically
    (_upsert_offcut / _upsert_glass_offcut). Doesn't touch product.stock_quantity,
    which tracks full-unit stock only; offcuts are a separate pool."""
    from entities.offcuts import Offcut
    from core.inventory.poolKey import compute_pool_key
    from core.inventory import offcutLedger as ledger

    require_role(["manager", "ceo", "admin"], current_user)

    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    if not product.track_offcuts:
        raise HTTPException(status_code=400, detail="This product does not track offcuts")
    if not offcuts_data:
        raise HTTPException(status_code=400, detail="At least one offcut is required")

    created = []
    for row in offcuts_data:
        if row.quantity < 1:
            raise HTTPException(status_code=400, detail="quantity must be at least 1")
        row_variant = db.get(Variant, row.variant_id) if row.variant_id is not None else None
        if row.variant_id is not None and row_variant is None:
            raise HTTPException(status_code=404, detail=f"Variant {row.variant_id} not found")
        pool_key = compute_pool_key(db, row_variant)

        if product.has_dimensions:
            if row.width is None or row.height is None or row.width <= 0 or row.height <= 0:
                raise HTTPException(status_code=400, detail="width and height are required for this product")
            offcut = Offcut(
                product_id=product_id, variant_id=row.variant_id, pool_key=pool_key,
                length=0.0, width=row.width, height=row.height,
                quantity=row.quantity, status="available",
            )
        else:
            if row.length is None or row.length <= 0:
                raise HTTPException(status_code=400, detail="length is required for this product")
            offcut = Offcut(
                product_id=product_id, variant_id=row.variant_id, pool_key=pool_key,
                length=row.length, width=None, height=None,
                quantity=row.quantity, status="available",
            )
        db.add(offcut)
        db.flush()  # need the row id for the ledger's projection pointer
        # Ledger: one identity per physical piece (quantity=N means N separate
        # hand-measured pieces). Chain roots -- no recorded history before entry.
        ledger.mint_pieces_for_row(
            db, offcut, origin=ledger.ORIGIN_MANUAL_ENTRY,
            actor_id=getattr(current_user, "userId", None),
            notes="manager bulk offcut entry",
        )
        created.append(offcut)

    if current_user is not None:
        from entities.editHistory import EditHistory
        from uuid import UUID
        db.add(EditHistory(
            entity_type='manual_offcut',
            entity_id=product_id,
            edited_by=UUID(current_user.userId),
            action='create',
            before_snapshot={},
            after_snapshot={'product_name': product.name, 'count': len(created)},
            notes=current_user.username,
        ))

    db.commit()
    for o in created:
        db.refresh(o)
    return created


def _variant_label(variant) -> Optional[str]:
    """Same display name the client builds for a variant everywhere else —
    explicit name override if set, otherwise its attribute values joined."""
    if variant is None:
        return None
    if variant.name:
        return variant.name
    values = [str(v) for v in (variant.attributes or {}).values() if v not in (None, "")]
    return " - ".join(values) or None


def list_all_offcuts(
    db: Session,
    current_user=None,
) -> List["model.OffcutAdminRow"]:
    """CEO-only: every offcut row in the system, across all products that track
    offcuts, for the Offcut Management screen. Unlike get_offcuts_for_product
    (which feeds the pickers and therefore only ever shows usable pieces of one
    pool) this is an oversight view: scrap rows are included, nothing is scoped
    to a pool, and each row carries its product/variant identity so the CEO can
    tell two same-sized pieces of different products apart.

    Returns the whole pool unfiltered — the screen organizes it by category and
    sub-category the same way Manage Products does, which means the client needs
    every row up front to know which products have anything to show.

    Products with track_offcuts=False can't have offcuts at all, so filtering on
    it costs nothing and guarantees the listing never shows a stale row left
    behind by a product that has since been switched to another stock mode."""
    from entities.offcuts import Offcut

    from core.inventory import holdScope
    from core.inventory import offcutLedger as ledger
    require_role(["ceo"], current_user)

    stmt = (
        select(Offcut, Product, Variant)
        .join(Product, col(Offcut.product_id) == col(Product.productId))
        .join(Variant, col(Offcut.variant_id) == col(Variant.variantId), isouter=True)
        .where(Product.track_offcuts == True)  # noqa: E712 - SQLAlchemy needs ==, not `is`
        # A remainder held by an open sale window is not in the yard yet (its bar hasn't
        # been cut) and can't be edited out from under that window; it appears here once
        # the window closes.
        .where(Offcut.held_by_order_id.is_(None))
        .order_by(col(Product.name), col(Offcut.offcutId).desc())
    )

    results = db.exec(stmt).all()
    # A provisional piece (provisional offcuts on) depends on an open sale window's uncut cut:
    # listed so the pool adds up, but read-only until that window closes (update/delete refuse).
    provisional = holdScope.describe_rows(db, [o for o, _, _ in results])
    piece_ids = ledger.available_piece_ids(db, [o.offcutId for o, _, _ in results])
    return [
        model.OffcutAdminRow(
            offcutId=offcut.offcutId,
            product_id=product.productId,
            product_name=product.name,
            unit=product.unit,
            has_dimensions=product.has_dimensions,
            variant_id=offcut.variant_id,
            variant_label=_variant_label(variant),
            length=offcut.length,
            width=offcut.width,
            height=offcut.height,
            quantity=offcut.quantity,
            status=offcut.status,
            source_item_id=offcut.source_item_id,
            created_at=offcut.created_at,
            provisional=provisional.get(offcut.offcutId, []),
            piece_ids=piece_ids.get(offcut.offcutId, []),
        )
        for offcut, product, variant in results
    ]


def _provisional_refusal(db: Session, offcut) -> str:
    """Why a provisional piece can't be edited or deleted (R8): it is only on paper."""
    from core.inventory import holdScope
    who = ", ".join(f"{m['window']} ({m['cashier']})" for m in holdScope.describe_marks(db, offcut.provisional_for))
    return ("This offcut is provisional: it comes from a bar an open sale" + (f" - {who} -" if who else "") +
            " hasn't paid for, so it isn't cut yet. It can be changed once that sale is confirmed or released.")


@stock_operation(OP_OFFCUT_ADMIN, order_arg=None)
def update_offcut_admin(
    offcut_id: int,
    payload: "model.OffcutAdminUpdate",
    db: Session,
    current_user=None,
):
    """CEO-only: correct one offcut's measured size and/or piece count — for when
    the physical piece doesn't match what the system recorded (a mis-measured
    manual entry, or a cutting job whose remainder was recorded before someone
    trimmed it further).

    Deliberately does NOT re-evaluate available/scrap status against the
    variant's min_usable: a CEO fixing a measurement shouldn't silently have the
    piece dropped out of (or pulled into) the pickable pool as a side effect.
    Use the bulk delete for a piece that no longer exists at all.

    pool_key is likewise left alone — it's derived from the variant's non-size
    attributes (see core/inventory/poolKey.py), and none of those change here."""
    from entities.offcuts import Offcut
    from core.inventory import offcutLedger as ledger

    require_role(["ceo"], current_user)

    offcut = db.get(Offcut, offcut_id)
    if not offcut:
        raise HTTPException(status_code=404, detail="Offcut not found")
    if offcut.held_by_order_id is not None:
        raise HTTPException(status_code=409, detail="This offcut is being held by an open sale window - try again once it closes")
    if offcut.provisional_for:
        raise HTTPException(status_code=409, detail=_provisional_refusal(db, offcut))
    product = db.get(Product, offcut.product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    before_snapshot = {
        "offcut_id": offcut.offcutId,
        "product_name": product.name,
        "length": offcut.length,
        "width": offcut.width,
        "height": offcut.height,
        "quantity": offcut.quantity,
    }

    if payload.quantity is not None:
        if payload.quantity < 1:
            raise HTTPException(status_code=400, detail="Quantity must be at least 1 - delete the offcut instead")
        offcut.quantity = payload.quantity

    if product.has_dimensions:
        if payload.length:
            raise HTTPException(status_code=400, detail="This product measures offcuts as width x height, not length")
        if payload.width is not None or payload.height is not None:
            new_width = payload.width if payload.width is not None else offcut.width
            new_height = payload.height if payload.height is not None else offcut.height
            if not new_width or not new_height or new_width <= 0 or new_height <= 0:
                raise HTTPException(status_code=400, detail="Width and height must both be greater than 0")
            offcut.width = new_width
            offcut.height = new_height
    else:
        if payload.width is not None or payload.height is not None:
            raise HTTPException(status_code=400, detail="This product measures offcuts as a length, not width x height")
        if payload.length is not None:
            if payload.length <= 0:
                raise HTTPException(status_code=400, detail="Length must be greater than 0")
            offcut.length = payload.length

    db.add(offcut)

    if current_user is not None:
        from entities.editHistory import EditHistory
        from uuid import UUID
        db.add(EditHistory(
            entity_type="offcut_admin",
            entity_id=offcut.offcutId,
            edited_by=UUID(current_user.userId),
            action="edit",
            before_snapshot=before_snapshot,
            after_snapshot={
                "offcut_id": offcut.offcutId,
                "product_name": product.name,
                "length": offcut.length,
                "width": offcut.width,
                "height": offcut.height,
                "quantity": offcut.quantity,
            },
            notes=current_user.username,
        ))

    # Bring the ledger's pieces back in line with the row this endpoint just rewrote by
    # hand: correct their geometry in place (same physical material, re-measured), retire any
    # surplus if the count dropped, mint the difference if it rose. Without this the pieces
    # keep the old size, so a later reversal reasons about material that isn't there.
    ledger.resync_row_pieces(
        db, offcut,
        reason="CEO offcut correction",
        actor_id=getattr(current_user, "userId", None),
    )

    db.commit()
    db.refresh(offcut)

    variant = db.get(Variant, offcut.variant_id) if offcut.variant_id is not None else None
    return model.OffcutAdminRow(
        offcutId=offcut.offcutId,
        product_id=product.productId,
        product_name=product.name,
        unit=product.unit,
        has_dimensions=product.has_dimensions,
        variant_id=offcut.variant_id,
        variant_label=_variant_label(variant),
        length=offcut.length,
        width=offcut.width,
        height=offcut.height,
        quantity=offcut.quantity,
        status=offcut.status,
        source_item_id=offcut.source_item_id,
        created_at=offcut.created_at,
        piece_ids=ledger.available_piece_ids(db, [offcut.offcutId]).get(offcut.offcutId, []),
    )


@stock_operation(OP_OFFCUT_ADMIN, order_arg=None)
def bulk_delete_offcuts(
    offcut_ids: List[int],
    db: Session,
    current_user=None,
) -> "model.OffcutBulkDeleteResponse":
    """CEO-only: permanently remove offcut rows for pieces that no longer exist
    physically (scrapped, lost, or entered by mistake). Goes through
    safe_delete_offcut so a piece originally recorded via a stock-input session
    detaches that session line's created_offcut_id first — the audit record of
    what was entered survives, the pool row doesn't.

    All-or-nothing: an id that has since disappeared fails the whole request
    rather than silently deleting part of a selection, so a stale list can't end
    up half-applied without the CEO knowing which half."""
    from entities.offcuts import Offcut
    from core.inventory.poolKey import safe_delete_offcut

    require_role(["ceo"], current_user)

    if not offcut_ids:
        raise HTTPException(status_code=400, detail="Select at least one offcut to delete")

    unique_ids = list(dict.fromkeys(offcut_ids))
    offcuts = []
    for offcut_id in unique_ids:
        offcut = db.get(Offcut, offcut_id)
        if not offcut:
            raise HTTPException(status_code=404, detail=f"Offcut {offcut_id} no longer exists - refresh and try again")
        if offcut.held_by_order_id is not None:
            raise HTTPException(status_code=409, detail=f"Offcut {offcut_id} is being held by an open sale window - try again once it closes")
        if offcut.provisional_for:
            raise HTTPException(status_code=409, detail=f"Offcut {offcut_id}: " + _provisional_refusal(db, offcut))
        offcuts.append(offcut)

    try:
        deleted_snapshot = []
        for offcut in offcuts:
            product = db.get(Product, offcut.product_id)
            deleted_snapshot.append({
                "offcut_id": offcut.offcutId,
                "product_name": product.name if product else None,
                "length": offcut.length,
                "width": offcut.width,
                "height": offcut.height,
                "quantity": offcut.quantity,
                "status": offcut.status,
            })
            # The pieces this row projected are declared physically gone too. Without this
            # they stayed `available` in the ledger with no row behind them (order 182's 06:00
            # delete left four such phantoms), and a later reversal could treat them as
            # material it can hand back.
            from core.inventory import offcutLedger as ledger
            ledger.retire_pieces_for_row(
                db, offcut.offcutId, reason="deleted in Offcut Management",
                actor_id=getattr(current_user, "userId", None),
            )
            safe_delete_offcut(db, offcut)

        if current_user is not None:
            from entities.editHistory import EditHistory
            from uuid import UUID
            db.add(EditHistory(
                entity_type="offcut_admin",
                # No single offcut owns a batch delete — anchor it to the first
                # one removed; the full list lives in the snapshot either way.
                entity_id=unique_ids[0],
                edited_by=UUID(current_user.userId),
                action="delete",
                before_snapshot={"offcuts": deleted_snapshot},
                after_snapshot={"deleted": len(deleted_snapshot), "offcut_ids": unique_ids},
                notes=current_user.username,
            ))

        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Bulk Delete Offcuts Error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete the selected offcuts")

    return model.OffcutBulkDeleteResponse(deleted=len(unique_ids), offcut_ids=unique_ids)


def _consolidate_preview_events(all_events: List[dict], pre_existing_offcut_ids: set) -> List[dict]:
    """
    Merges consumption events that represent the same physical sheet/offcut, for
    two distinct reasons a preview can end up with more "sources" than physically
    exist:

    1. Joint packing (glassOffcutService._pack_rect_multi) can place pieces from
       several different order lines into ONE physical source in a single
       operation; that gets split into one "owner" event (which records the real
       stock/offcut consumption) plus "shared" events per other line purely for
       restore-on-cancel bookkeeping (see _apply_candidate). They all carry the
       same `group_id` — merge those first.
    2. A later piece can end up consuming an offcut that only exists because this
       same dry-run created it moments earlier (a remainder from one piece reused
       by another, across separate packing rounds). Since nothing is persisted in
       a preview, showing that as two separate "sources" is misleading — there's
       only ONE physical item involved.

    Returns one merged group per physical source genuinely touched (a real
    pre-existing offcut, or a fresh sheet), each with every cut pooled together
    and only the truly-final remainders — ones never reused later in this preview.
    """
    combined_by_group: dict = {}
    group_order: list = []
    for e in all_events:
        gid = e.get("group_id")
        if gid not in combined_by_group:
            combined_by_group[gid] = {
                "source": e["source"], "offcut_id": e["offcut_id"],
                "offcut_width": e["offcut_width"], "offcut_height": e["offcut_height"],
                "cuts": [], "remainders_created": [],
            }
            group_order.append(gid)
        combined_by_group[gid]["cuts"].extend(e["cuts"])
        if e.get("remainders_created"):
            combined_by_group[gid]["remainders_created"] = e["remainders_created"]
    all_events = [combined_by_group[gid] for gid in group_order]

    creates = {}   # offcut_id -> event that created it as a remainder
    consumed_ids = set()
    for e in all_events:
        if e["source"] == "offcut":
            consumed_ids.add(e["offcut_id"])
        for r in e.get("remainders_created", []):
            if r.get("offcut_id") is not None:
                creates[r["offcut_id"]] = e

    def find_root(e: dict):
        """Returns (root_event, dx, dy) — dx/dy is the cumulative offset needed to
        translate e's own local (x, y) coordinates into the root event's source's
        coordinate space, since a chained event's cuts/remainders are positioned
        relative to the synthetic offcut it was cut from, not the original sheet."""
        if e["source"] == "offcut" and e["offcut_id"] not in pre_existing_offcut_ids and e["offcut_id"] in creates:
            creator = creates[e["offcut_id"]]
            remainder_entry = next(r for r in creator["remainders_created"] if r.get("offcut_id") == e["offcut_id"])
            root, dx, dy = find_root(creator)
            return root, dx + remainder_entry["x"], dy + remainder_entry["y"]
        return e, 0.0, 0.0

    groups: dict = {}  # id(root_event) -> merged group
    order: list = []
    for e in all_events:
        root, dx, dy = find_root(e)
        key = id(root)
        if key not in groups:
            groups[key] = {
                "source": root["source"], "offcut_id": root["offcut_id"],
                "offcut_width": root["offcut_width"], "offcut_height": root["offcut_height"],
                "cuts": [], "remainders_created": [],
            }
            order.append(key)
        groups[key]["cuts"].extend({**c, "x": c["x"] + dx, "y": c["y"] + dy} for c in e["cuts"])
        for r in e.get("remainders_created", []):
            if r.get("offcut_id") not in consumed_ids:
                groups[key]["remainders_created"].append({**r, "x": r["x"] + dx, "y": r["y"] + dy})

    return [groups[key] for key in order]


def preview_glass_cuts(
    product_id: int,
    cuts: List["model.GlassCutPreviewCut"],
    db: Session,
    variant_id: Optional[int] = None,
    *,
    # Keyword-only: an edit's order and a sale window's order are both "an order id" - passed
    # by position, one would silently be taken for the other.
    edit_order_id: Optional[int] = None,
    edit_item_id: Optional[int] = None,
    edit_answers: Optional[Dict[str, Any]] = None,
    hold_order_id: Optional[int] = None,
):
    """
    Dry-run the 2D glass offcut decision engine for a hypothetical set of cuts —
    runs the exact same batching/scoring logic a real sale would (so the preview
    matches production behavior exactly), but never commits: the DB transaction is
    always rolled back, so no stock is deducted and no offcuts are created/consumed.

    Returns {"groups": [...], "optimization": {...}}. `groups` is one merged
    entry per physical sheet/offcut actually touched — see
    _consolidate_preview_events for why this isn't just the raw per-line events.
    `optimization` is resolve_glass_cut_lines' summary of the multi-strategy
    search (which heuristics were tried, their outcomes, and which won) — surfaced
    so the preview can show that search actually happened, not just its result.
    """
    from entities.offcuts import Offcut
    from core.inventory.glassOffcutService import resolve_glass_cut_lines
    from core.inventory.poolKey import compute_pool_key

    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    variant = db.get(Variant, variant_id) if variant_id else None
    pool_key = compute_pool_key(db, variant)

    from core.audit.opContext import operation
    from core.inventory.inventoryService import _simulate_edit_return
    from entities.opJournal import OP_EDIT

    lines = [
        {"type": "glass-cut", "qty": c.qty, "meta": {"l": c.l, "w": c.w, "u": c.u},
         **({"source_pref": c.source_pref} if c.source_pref else {})}
        for c in cuts
    ]
    from core.inventory.holdScope import holding_for
    try:
        # In a sale window's scope the preview may also use that window's held remainders.
        with holding_for(hold_order_id), operation(db, OP_EDIT, order_id=edit_order_id, persist=False):
            # Editing a saved order: give its own material back first, with the cut answers
            # given in the calculator - exactly what the edit does before re-cutting - so the
            # preview can use the offcuts this order is about to return (rolled back below).
            if edit_order_id:
                _simulate_edit_return(db, product, edit_order_id, lines,
                                      item_id=edit_item_id, answers=edit_answers)
            pre_existing_stmt = select(Offcut.offcutId).where(Offcut.product_id == product_id, Offcut.pool_key == pool_key)
            pre_existing_ids = set(db.exec(pre_existing_stmt).all())
            optimization = resolve_glass_cut_lines(db, product, variant, lines)
            all_events = [e for line in lines for e in line.get("offcut_sources", [])]
            groups = _consolidate_preview_events(all_events, pre_existing_ids)
        return {"groups": groups, "optimization": optimization}
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        db.rollback()  # dry run only — never persist


def preview_offcut_replacement(
    product_id: int,
    pieces: List["model.OffcutReplacementPreviewPiece"],
    db: Session,
    variant_id: Optional[int] = None,
    forced_offcut_id: Optional[int] = None,
):
    """
    Dry-run: given cut pieces whose recorded source turned out to be wrong (the
    cutter missed), what replacement offcut/sheet would the engine pick to
    supply them, and what would it leave behind? Runs
    glassOffcutService.resolve_replacement_pieces for real, then always rolls
    back — same never-persist guarantee as preview_glass_cuts. Returns
    {"events": [...]}, shaped identically to real offcut_sources entries, so
    the frontend can render it with the same CuttingInstructions component
    used for committed data.
    """
    from core.inventory.glassOffcutService import resolve_replacement_pieces

    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    variant = db.get(Variant, variant_id) if variant_id else None

    try:
        piece_tuples = [(p.width, p.height) for p in pieces]
        events = resolve_replacement_pieces(db, product, variant, piece_tuples, forced_offcut_id)
        return {"events": events}
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        db.rollback()  # dry run only — never persist


def check_cut_feasibility(
    product_id: int,
    line_items: List[Dict[str, Any]],
    db: Session,
    variant_id: Optional[int] = None,
    edit_order_id: Optional[int] = None,
    edit_item_id: Optional[int] = None,
    edit_answers: Optional[Dict[str, Any]] = None,
) -> dict:
    """
    Dry-run whether the given line items — profile full/half/custom-cut
    (optionally with a manual offcut_selection), glass sheet-full/sheet-half/
    glass-cut, or any other type _process_line_items understands — can be
    fulfilled from current stock. Delegates to
    inventoryService.check_line_items_feasible, which reuses
    _process_line_items, the exact dispatcher a real sale calls, so this stays
    correct for every product family without duplicating any stock logic.
    Nothing is persisted; see that function's docstring for the rollback
    guarantee.
    """
    from core.inventory.inventoryService import check_line_items_feasible

    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    variant = db.get(Variant, variant_id) if variant_id else None

    return check_line_items_feasible(db, product, variant, line_items, edit_order_id=edit_order_id,
                                     edit_item_id=edit_item_id, edit_answers=edit_answers)


def check_stock_availability(product_id: int, qty: int, db: Session = Depends(get_session), variant_id: Optional[int] = None):
    from core.inventory.poolKey import pool_sibling_variants

    product = db.get(Product, product_id)
    if not product:
        return {"message": "Product Not Found", "available": 0}

    # Case A: Specific Variant Request (for Variable Products) — availability is
    # pooled across sibling variants sharing every attribute except the
    # pack-size one (a Box-of-100 and a Single-pcs variant of the same item;
    # see core/inventory/poolKey.py). Every variant's stock_quantity is already
    # tracked in pieces (see entities/variants.py), so the pool sums directly;
    # `v.unit_quantity` only converts the total back into `v`'s own pack unit
    # (e.g. boxes) to compare against `qty`.
    if variant_id:
        v = db.get(Variant, variant_id)
        if not v:
             return {"message": "Variant Not Found", "available": 0}
        factor = v.unit_quantity or 1
        pooled_pieces = v.stock_quantity + sum(
            sib.stock_quantity for sib in pool_sibling_variants(db, v)
        )
        available = pooled_pieces / factor
        if available >= qty:
             return {"message": "Available", "available": available}
        return {"message": "Insufficient Stock", "available": available}

    # Case B: Product Level Check (Simple Product or Aggregated Variable Product)
    # Since we maintain total stock in product.stock_quantity, we can check it directly.
    if product.stock_quantity >= qty:
        return {"message": "Available", "available": product.stock_quantity}
    
    return {"message": "Insufficient Stock", "available": product.stock_quantity}
