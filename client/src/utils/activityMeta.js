import { parseServerDate } from './dates';
// Shared lookup/formatting for rendering edit_history rows (GET /orders/audit/history) —
// used by both the CeoDashboard "Activity" widget and the full ActivityLogPage.
// entity_type values come from server/entities/editHistory.py writers across
// ordering, inventory/products, and stockSessions.
export const ACTIVITY_META = {
    order: { icon: '📝', color: '#3b82f6', label: 'Order edited' },
    order_status: { icon: '🔄', color: '#3b82f6', label: 'Order status changed' },
    order_cancellation: { icon: '🚫', color: '#ef4444', label: 'Order cancelled' },
    restock: { icon: '📦', color: '#22c55e', label: 'Stock restocked' },
    stock_batch: { icon: '📋', color: '#22c55e', label: 'Stock session finalized' },
    stock_batch_correction: { icon: '✏️', color: '#f59e0b', label: 'Stock line corrected' },
    manual_offcut: { icon: '✂️', color: '#06b6d4', label: 'Offcut added' },
    offcut_correction: { icon: '✂️', color: '#f59e0b', label: 'Offcut corrected' },
    offcut_admin: { icon: '✂️', color: '#f59e0b', label: 'Offcut pool edited' },
    profile_offcut_correction: { icon: '✂️', color: '#f59e0b', label: 'Profile offcut corrected' },
    open_container: { icon: '📦', color: '#fbbf24', label: 'Pack opened/closed' },
    // Written by the backend but missing here, so they showed as a generic "Activity".
    cutting_report: { icon: '🪚', color: '#06b6d4', label: 'Cut confirmed' },
    order_undo: { icon: '↩️', color: '#ef4444', label: 'Change undone' },
    product_update: { icon: '🔁', color: '#a855f7', label: 'Stock mode changed' },
};

export const DEFAULT_ACTIVITY_META = { icon: '🔧', color: '#a855f7', label: 'Activity' };

export const activityMeta = (entityType) => ACTIVITY_META[entityType] || DEFAULT_ACTIVITY_META;

/** stock_batch is one generic entity_type covering two very different actions
 * (restocking vs. adding offcuts, or both at once) — a flat "Stock session
 * finalized" badge doesn't tell a CEO which one happened at a glance. This
 * inspects the session's actual lines and picks a badge that matches; every
 * other entity_type just falls back to the static activityMeta lookup. */
export const activityMetaForItem = (item) => {
    // The CEO's Offcut Management page writes both its corrections and its batch
    // deletions under one entity_type — a size fix and a write-off are very
    // different events to a CEO scanning the log, so split them by action.
    if (item.entity_type === 'offcut_admin' && item.action === 'delete') {
        return { icon: '🗑️', color: '#ef4444', label: 'Offcuts deleted' };
    }
    // open_container covers four very different acts (opening a pack, finishing
    // it, undoing a premature close, or returning one opened by mistake) — the
    // action, not the entity_type, is what a CEO actually needs to see.
    if (item.entity_type === 'open_container') {
        switch (item.action) {
            case 'open': return { icon: '📦', color: '#4ade80', label: 'Pack opened' };
            case 'close': return { icon: '✅', color: '#94a3b8', label: 'Pack finished' };
            case 'cancel': return { icon: '↩️', color: '#f59e0b', label: 'Pack returned to stock' };
            case 'reopen': return { icon: '🔄', color: '#f59e0b', label: 'Pack reopened' };
            default: break;
        }
    }
    if (item.entity_type === 'stock_batch') {
        const lines = item.after_snapshot?.lines || [];
        const hasRestock = lines.some(l => l.type === 'restock');
        const hasOffcut = lines.some(l => l.type === 'offcut');
        if (hasOffcut && !hasRestock) return { icon: '✂️', color: '#06b6d4', label: 'Offcuts added' };
        if (hasRestock && !hasOffcut) return { icon: '📦', color: '#22c55e', label: 'Stock restocked' };
    }
    return activityMeta(item.entity_type);
};

export const timeAgo = (iso) => {
    const mins = Math.floor((Date.now() - parseServerDate(iso).getTime()) / 60000);
    if (mins < 1) return 'just now';
    if (mins < 60) return `${mins}m ago`;
    const hours = Math.floor(mins / 60);
    if (hours < 24) return `${hours}h ago`;
    return `${Math.floor(hours / 24)}d ago`;
};

const money = (n) => `KSH ${Math.abs(Number(n) || 0).toLocaleString(undefined, { maximumFractionDigits: 0 })}`;

/** One line/piece of a finalized stock-batch session (see
 * stockSessions/service.py's lines_summary) — shared between the compact
 * activity-log summary and the full per-line "Details" list. */
export const describeStockBatchLine = (line) => {
    const name = [line.product_name, line.variant_name].filter(Boolean).join(' · ');
    if (line.type === 'offcut') {
        const size = line.width != null ? `${line.width}×${line.height}mm` : `${line.length} length`;
        const qty = line.quantity ?? '?';
        return `${name}: +${qty} offcut${qty === 1 ? '' : 's'} (${size})`;
    }
    return `${name}: +${line.entered_quantity ?? '?'}${line.entered_unit ? ` ${line.entered_unit}` : ''}`;
};

/** A short one-line "what happened" string, covering every entity_type this
 * app writes to edit_history so the log rarely has to fall back to raw JSON. */
export const summarizeActivity = (item) => {
    const before = item.before_snapshot || {};
    const after = item.after_snapshot || {};
    switch (item.entity_type) {
        case 'cutting_report':
            return after.confirmed_during_order
                ? `Item #${after.item_id} ${after.cutting_completed === false ? 'back on the cutting queue: confirmed not cut' : 'confirmed cut'} while order #${after.confirmed_during_order_no ?? after.confirmed_during_order} was changed`
                : `Item #${after.item_id} confirmed cut`;
        case 'order_undo':
            return `Undid a ${String(before.kind || 'change').replace(/_/g, ' ')}${item.notes ? ` — ${item.notes}` : ''}${after.money_note ? `. ${after.money_note}` : ''}`;
        case 'product_update':
            return `Stock now counted as ${after.unit_stock_mode === 'open_container' ? 'whole packs' : 'pieces'} (was ${before.unit_stock_mode === 'open_container' ? 'whole packs' : 'pieces'})`;
        case 'order':
            return after.financial_note || `Total now ${money(after.total)}`;
        case 'order_status':
            return `${before.status ?? '?'} → ${after.status ?? '?'}`;
        case 'order_cancellation':
            return `Cancelled (was ${before.status ?? 'active'})`;
        case 'restock': {
            const change = after.change;
            const name = [after.product_name, after.variant_name].filter(Boolean).join(' · ');
            if (change == null) return name || null;
            return `${change > 0 ? '+' : ''}${change} → ${after.stock_quantity ?? '?'} in stock${name ? ` · ${name}` : ''}`;
        }
        case 'stock_batch': {
            const lines = after.lines || [];
            if (lines.length === 0) return `${after.item_count ?? '?'} line${after.item_count === 1 ? '' : 's'} finalized`;
            const preview = lines.slice(0, 2).map(describeStockBatchLine).join(', ');
            const rest = lines.length > 2 ? ` +${lines.length - 2} more` : '';
            return `${preview}${rest}`;
        }
        case 'stock_batch_correction':
            return `Line #${after.item_id ?? '?'} → qty ${after.entered_quantity ?? '?'} (stock now ${after.stock_after ?? '?'})`;
        case 'manual_offcut':
            return `${after.count ?? '?'} offcut${after.count === 1 ? '' : 's'} added to ${after.product_name ?? 'product'}`;
        case 'offcut_correction':
        case 'profile_offcut_correction':
            return `Cutting event corrected on item #${after.item_id ?? '?'}, line ${(after.line_idx ?? 0) + 1}`;
        case 'offcut_admin': {
            // Both shapes of offcut live in one table — 2D (glass) rows carry
            // width x height, 1D (bar/profile) rows a single length.
            const size = (o) => (o?.width != null ? `${o.width}×${o.height}mm` : `${o?.length ?? '?'}`);
            if (item.action === 'delete') {
                const list = before.offcuts || [];
                const preview = list.slice(0, 2).map(o => `${o.product_name ?? '?'} ${size(o)} ×${o.quantity}`).join(', ');
                const rest = list.length > 2 ? ` +${list.length - 2} more` : '';
                return `${after.deleted ?? list.length} offcut row${(after.deleted ?? list.length) === 1 ? '' : 's'} deleted${preview ? `: ${preview}${rest}` : ''}`;
            }
            return `${after.product_name ?? 'Offcut'} #${after.offcut_id ?? '?'}: `
                + `${size(before)} ×${before.quantity ?? '?'} → ${size(after)} ×${after.quantity ?? '?'}`;
        }
        case 'open_container': {
            // Packs are the one stock event with no quantity to diff — what
            // matters is what the pack was labelled, what came out of it, and
            // whether anyone measured it. See openContainers/service._audit.
            const name = [after.product_name, after.variant_name].filter(Boolean).join(' · ');
            const suffix = name ? ` · ${name}` : '';
            const unit = after.unit || '';
            switch (item.action) {
                case 'open':
                    return `Opened 1 pack${after.nominal_quantity ? ` (labelled ${after.nominal_quantity}${unit})` : ''}${suffix}`;
                case 'close':
                    return `Finished after ${after.units_sold ?? 0}${unit} sold`
                        + `${after.actual_quantity != null ? `, measured ${after.actual_quantity}${unit}` : ''}${suffix}`;
                case 'cancel':
                    return `Opened in error — pack returned to stock${suffix}`;
                case 'reopen':
                    return `Reopened — was closed early${suffix}`;
                default:
                    return name || null;
            }
        }
        default:
            return null;
    }
};

/** Flattened { key, before, after, changed } rows for the "before → after" detail
 * table — used instead of a raw JSON dump so the expanded view stays readable.
 * Values that are objects/arrays are compactly stringified rather than nested. */
export const diffSnapshot = (before = {}, after = {}) => {
    const compact = (v) => {
        if (v == null) return '—';
        if (typeof v === 'object') return JSON.stringify(v);
        return String(v);
    };
    const keys = Array.from(new Set([...Object.keys(before), ...Object.keys(after)]));
    return keys.map(key => ({
        key,
        before: compact(before[key]),
        after: compact(after[key]),
        changed: compact(before[key]) !== compact(after[key]),
    }));
};

/** Deterministic pastel-ish color for a username, so the same person always
 * gets the same avatar color across the page without a server-assigned one. */
export const colorForName = (name) => {
    const palette = ['#3b82f6', '#22c55e', '#f59e0b', '#a855f7', '#06b6d4', '#ef4444', '#ec4899', '#14b8a6'];
    let hash = 0;
    for (let i = 0; i < (name || '').length; i++) hash = (hash * 31 + name.charCodeAt(i)) >>> 0;
    return palette[hash % palette.length];
};

export const initials = (name) => (name || '?').trim().split(/\s+/).map(p => p[0]).slice(0, 2).join('').toUpperCase();
