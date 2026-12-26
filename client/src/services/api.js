import axios from 'axios';
import { showToast, extractErrorMessage } from '../utils/toast';

// Base URL configuration.
// - VITE_API_URL explicitly set (e.g. split deployment) always wins.
// - Dev server (`npm run dev`) falls back to localhost:8000.
// - Production build falls back to '' (same-origin) since the API is served
//   from the same FastAPI process as the built frontend — this makes the
//   build work unchanged from any LAN client, no IP baked in.
const API_URL = import.meta.env.VITE_API_URL || (import.meta.env.DEV ? 'http://localhost:8000' : '');

// Create Axios Instance
const api = axios.create({
    baseURL: API_URL,
    headers: {
        'Content-Type': 'application/json',
    },
});

// Interceptor: attach auth token
api.interceptors.request.use((config) => {
    const token = localStorage.getItem('token');
    if (token) {
        config.headers.Authorization = `Bearer ${token}`;
    }
    return config;
});

// Interceptor: global error toasts — every failed request shows a message
api.interceptors.response.use(
    (response) => response,
    (error) => {
        const status = error.response?.status;
        const url = error.config?.url || '';

        // A wrong password at sign-in is a 401 too — the Login page explains it inline.
        if (url.includes('/users/token')) {
            return Promise.reject(error);
        }
        if (status === 401) {
            // The session is over (expired 8-hour token, account deactivated). End it once —
            // AuthContext drops the token and the login screen takes over, keeping the cart.
            // Requests failing in the same moment find the token already gone and stay quiet.
            if (localStorage.getItem('token')) {
                localStorage.removeItem('token');
                showToast('Your session has ended. Please sign in again.', 'warning');
                window.dispatchEvent(new Event('pos:session-expired'));
            }
            return Promise.reject(error);
        }
        if (status === 403 && error.response?.data?.detail === 'PASSWORD_CHANGE_REQUIRED') {
            // The account still has a temporary password; only the change-password screen
            // works until it's replaced (App routes there on its own).
            if (window.location.pathname !== '/change-password') window.location.assign('/change-password');
            return Promise.reject(error);
        }
        if (status === 403) {
            // A 403 with its own reason (e.g. "Incorrect PIN.") says so; only the bare role
            // check falls back to the generic message.
            const detail = error.response?.data?.detail;
            showToast(typeof detail === 'string' && detail !== 'Operation not permitted'
                ? detail : 'You do not have permission to perform this action.', 'warning');
            return Promise.reject(error);
        }

        const message = extractErrorMessage(error);
        showToast(message, status >= 500 ? 'error' : 'warning');
        return Promise.reject(error);
    }
);

export const OrderService = {
    // Transactional Order Creation
    createOrder: async (orderData) => {
        const response = await api.post('/orders/', orderData);
        return response.data;
    },
    getOrder: async (id) => {
        const response = await api.get(`/orders/${id}`);
        return response.data;
    },
    /** By the number people know it by (receipt / order card) - not its internal id. */
    getOrderByNumber: async (orderNo) => {
        const response = await api.get(`/orders/by-number/${orderNo}`);
        return response.data;
    },
    getAllOrders: async (skip = 0, limit = 100, search = null) => {
        const params = new URLSearchParams({ skip, limit });
        if (search) params.append('search', search);
        const response = await api.get(`/orders/?${params}`);
        return response.data;
    },
    getCustomerOrders: async (customerId) => {
        const response = await api.get(`/orders/customer/${customerId}`);
        return response.data;
    },
    /** Orders with an outstanding balance — feeds the Collect Payments page. */
    // Ordered oldest-first on the server, so a low cap hid the NEWEST debts once there
    // were more than it. Debts are a short list; 1000 covers it.
    getOutstandingOrders: async (skip = 0, limit = 1000) => {
        const response = await api.get(`/orders/with-balance?skip=${skip}&limit=${limit}`);
        return response.data;
    },
    updateWorkflowStatus: async (id, status) => {
        const response = await api.put(`/orders/${id}/workflow-status?new_status=${status}`);
        return response.data;
    },
    getOrderItems: async (id) => {
        const response = await api.get(`/orders/${id}/items`);
        return response.data;
    },
    editOrder: async (id, orderData) => {
        const response = await api.put(`/orders/${id}/edit`, orderData);
        return response.data;
    },
    /** What editing or cancelling this order would do to its cut material, and which cut
     * lines still need a physical yes/no from the floor. Read-only — call it before
     * showing the edit or cancel screen (see ResolveCutsModal). When
     * `all_defaults_safe` is true nothing needs confirming and the modal is skipped. */
    getReversalPlan: async (id) => {
        const response = await api.get(`/orders/${id}/reversal-plan`);
        return response.data;
    },
    /** Same, narrowed to the items the given cart would actually change — so an edit only
     * asks about cut material it actually disturbs. `items` is the mapped backend payload
     * (see OrderContext.mapItemForBackend). Read-only. */
    previewReversalPlan: async (id, items) => {
        const response = await api.post(`/orders/${id}/reversal-plan`, { items });
        return response.data;
    },
    /** CEO/admin-only activity feed spanning every module that writes to edit_history
     * (restocks, stock-batch sessions, offcut corrections, order edits/status/cancellations).
     * since/until are inclusive YYYY-MM-DD bounds. */
    getAuditHistory: async (entityType = null, skip = 0, limit = 100, userId = null, since = null, until = null) => {
        const params = new URLSearchParams({ skip, limit });
        if (entityType) params.append('entity_type', entityType);
        if (userId) params.append('user_id', userId);
        if (since) params.append('since', since);
        if (until) params.append('until', until);
        const response = await api.get(`/orders/audit/history?${params}`);
        return response.data;
    },
    /** refund: { method: 'cash'|'mpesa'|'split', details?: { cash, mpesa } } — how the
     * cashier is handing back whatever was already collected. Omit when nothing was paid.
     * cutConfirmations: { [line_ref]: { physicalState, resolution } } from
     * ResolveCutsModal — omit when the plan said nothing needed confirming. */
    /** The offcut pool as it will be once this item of an order being edited is reversed
     * with the given cut answers - including the pieces the edit hands back (the joined
     * piece, the line's own cut piece...). Each returned row carries `returned[].ref`,
     * sent back on an offcut pick as `returned_ref`. Read-only. */
    projectedOffcuts: async (orderId, itemId, answers, variantId = null) => {
        const response = await api.post(`/orders/${orderId}/items/${itemId}/projected-offcuts`, {
            answers: answers || {},
            variantId,
        });
        return response.data;
    },
    /** Every recorded change to an order (sale, edits, cancel, undos), newest first. */
    getOperations: async (orderId) => {
        const response = await api.get(`/orders/${orderId}/operations`);
        return response.data;
    },
    undoPreview: async (opId) => {
        const response = await api.post(`/orders/operations/${opId}/undo-preview`);
        return response.data;
    },
    /** moneyHandled: asked only when the change moved money - did it really change hands? */
    undoOperation: async (opId, pin, reason, moneyHandled = null) => {
        const response = await api.post(`/orders/operations/${opId}/undo`, { pin, reason, moneyHandled });
        return response.data;
    },
    getCorrectionPlan: async (opId) => {
        const response = await api.get(`/orders/operations/${opId}/correction-plan`);
        return response.data;
    },
    correctPreview: async (opId, cutConfirmations) => {
        const response = await api.post(`/orders/operations/${opId}/correct-preview`, { cutConfirmations });
        return response.data;
    },
    correctOperation: async (opId, pin, reason, cutConfirmations) => {
        const response = await api.post(`/orders/operations/${opId}/correct`, { pin, reason, cutConfirmations });
        return response.data;
    },
    cancelOrder: async (id, pin, refund = null, cutConfirmations = null, planToken = null) => {
        const response = await api.put(`/orders/${id}/cancel`, {
            pin,
            refundMethod: refund?.method || null,
            refundDetails: refund?.details || null,
            // The refund the cashier was shown; the server refuses (409) if it changed.
            expectedRefund: refund?.expected ?? null,
            cutConfirmations,
            planToken,
        });
        return response.data;
    },
    /** payload: { item_id, line_idx, event_idx, new_remainders, failed_cuts, forced_offcut_id, notes,
     * source_unused, source_fate, remeasure, force_new_source, use_original } — see
     * CorrectOffcutRequest on the server. */
    correctOffcutEvent: async (orderId, payload) => {
        const response = await api.put(`/orders/${orderId}/correct-offcut`, payload);
        return response.data;
    },
    /** Dry run of correctOffcutEvent with the same payload: { events, candidates, original, error }.
     * A refusal comes back as `error` (200), not as a toast. */
    previewOffcutCorrection: async (orderId, payload) => {
        const response = await api.post(`/orders/${orderId}/correct-offcut/preview`, payload);
        return response.data;
    },
    /** 1D (bar/profile) analogue of correctOffcutEvent — corrects a single
     * offcut_sources entry's remainder, and/or replaces the source it came from, or says the
     * source was never used. payload: see CorrectProfileOffcutRequest. */
    correctProfileOffcutEvent: async (orderId, payload) => {
        const response = await api.put(`/orders/${orderId}/correct-profile-offcut`, payload);
        return response.data;
    },
    /** Dry run of correctProfileOffcutEvent: { event, candidates, original, error }. */
    previewProfileOffcutCorrection: async (orderId, payload) => {
        const response = await api.post(`/orders/${orderId}/correct-profile-offcut/preview`, payload);
        return response.data;
    },
    /** Batch-report a set of OrderItems as cut. Used by OrderSummaryPage's
     * single-item quick-mark. */
    markCuttingDone: async (itemIds) => {
        const response = await api.put('/orders/cutting-queue/mark-done', { item_ids: itemIds });
        return response.data;
    },
    /** Marks every still-pending item on one order as cut. */
    markOrderCuttingDone: async (orderId) => {
        const response = await api.put(`/orders/${orderId}/mark-cutting-done`);
        return response.data;
    },
    /** Cutting-queue report: these orders' pending items are cut - or only `itemIds`, as an
     * order can be half cut. */
    markOrdersCuttingDone: async (orderIds, itemIds = null) => {
        const response = await api.put('/orders/cutting-queue/mark-orders-done', { order_ids: orderIds, item_ids: itemIds });
        return response.data;
    },
    /** Takes items of orders over a week old off the queue WITHOUT recording them as cut. */
    clearOldCutting: async (itemIds) => {
        const response = await api.put('/orders/cutting-queue/clear-old', { item_ids: itemIds });
        return response.data;
    },
    /** { recent, old }: how many orders await a cutting report. */
    getCuttingQueueCount: async () => {
        const response = await api.get('/orders/cutting-queue/count');
        return response.data;
    },
    /** Orders with at least one item still awaiting a cutting report, newest first. */
    getCuttingQueue: async (skip = 0, limit = 500) => {
        const response = await api.get(`/orders/cutting-queue?skip=${skip}&limit=${limit}`);
        return response.data;
    },
};

export const ProductService = {
    getAll: async () => {
        const response = await api.get('/products/');
        return response.data;
    },
    create: async (productData) => {
        const response = await api.post('/products/', productData);
        return response.data;
    },
    update: async (id, data) => {
        const response = await api.put(`/products/${id}`, data);
        return response.data;
    },
    delete: async (id) => {
        const response = await api.delete(`/products/${id}`);
        return response.data;
    },
    updateStock: async (id, stockData) => {
        const response = await api.put(`/products/${id}/stock`, stockData);
        return response.data;
    },
    checkAvailability: async (id, qty) => {
        const response = await api.get(`/products/${id}/availability?qty=${qty}`);
        return response.data;
    },
    getAllCategories: async () => {
        const response = await api.get('/products/categories');
        return response.data;
    },
    createCategory: async (categoryData) => {
        const response = await api.post('/products/categories', categoryData);
        return response.data;
    },
    addSubCategory: async (categoryDbId, name) => {
        const response = await api.post(`/products/categories/${categoryDbId}/subcategories`, { name });
        return response.data;
    },
    // Refused (409) while products are still filed under it.
    deleteCategory: async (categoryDbId) => {
        const response = await api.delete(`/products/categories/${categoryDbId}`);
        return response.data;
    },
    deleteSubCategory: async (categoryDbId, subId) => {
        const response = await api.delete(`/products/categories/${categoryDbId}/subcategories/${encodeURIComponent(subId)}`);
        return response.data;
    },
    addVariant: async (productId, variantData) => {
        const response = await api.post(`/products/${productId}/variants`, variantData);
        return response.data;
    },
    addVariantsBulk: async (productId, variantsData) => {
        const response = await api.post(`/products/${productId}/variants/bulk`, variantsData);
        return response.data;
    },
    updateVariant: async (variantId, updateData) => {
        const response = await api.put(`/products/variants/${variantId}`, updateData);
        return response.data;
    },
    deleteVariant: async (variantId) => {
        const response = await api.delete(`/products/variants/${variantId}`);
        return response.data;
    },
    /** Get available offcut pieces for a product. Pass variantId to filter. holdOrderId: the
     * cashier's own open sale window (its order id) — its private leftovers are then listed too.
     * forItemId: the window line being reopened — leftovers it (or a later line) made are left
     * out, since they don't exist yet when the window is rebuilt up to this line. */
    getOffcuts: async (productId, variantId = null, holdOrderId = null, forItemId = null) => {
        const params = new URLSearchParams();
        if (variantId) params.append('variant_id', variantId);
        if (holdOrderId) params.append('hold_order_id', holdOrderId);
        if (holdOrderId && forItemId) params.append('for_item_id', forItemId);
        const qs = params.toString();
        const response = await api.get(`/products/${productId}/offcuts${qs ? `?${qs}` : ''}`);
        return response.data;
    },
    /**
     * Manager-entered offcuts — leftover pieces measured by hand rather than
     * produced by a cutting job. offcuts: [{ variant_id, length, width, height, quantity }].
     */
    addOffcutsBulk: async (productId, offcuts) => {
        const response = await api.post(`/products/${productId}/offcuts/bulk`, offcuts);
        return response.data;
    },
    /**
     * CEO-only: every offcut in the system (scrap included), each carrying its
     * product/variant identity — backs the Offcut Management page, which groups
     * them by category/sub-category itself. Unlike getOffcuts this isn't scoped
     * to a pool and isn't for picking from.
     */
    getAllOffcuts: async () => {
        const response = await api.get('/products/offcuts/all');
        return response.data;
    },
    /** CEO-only: correct one offcut's size and/or piece count. Only the fields
     * passed are changed — { length } for 1D products, { width, height } for 2D. */
    updateOffcut: async (offcutId, changes) => {
        const response = await api.patch(`/products/offcuts/${offcutId}`, changes);
        return response.data;
    },
    /** CEO-only: permanently delete offcut rows whose pieces no longer exist.
     * All-or-nothing — a stale id rejects the whole batch. */
    bulkDeleteOffcuts: async (offcutIds) => {
        const response = await api.post('/products/offcuts/bulk-delete', { offcut_ids: offcutIds });
        return response.data;
    },
    /**
     * Dry-run preview of how the 2D glass offcut engine would fulfil a set of
     * cuts — same scoring/batching as a real sale, nothing is persisted.
     * cuts: [{ l, w, qty, u }]. Returns { groups, optimization } — groups is one
     * merged entry per physical sheet/offcut touched; optimization summarizes the
     * multi-strategy search (which packing heuristics were tried and which won).
     */
    /** `edit` (optional): { orderId, itemId, answers } while editing a saved order - the
     * preview then gives that item's material back first, as the edit will.
     * `holdOrderId` (optional): the active sale window's order, so its own held remainders
     * count (the server checks it is the caller's own open window). */
    previewGlassCuts: async (productId, variantId, cuts, edit = null, holdOrderId = null) => {
        const response = await api.post(`/products/${productId}/glass-cut-preview`, {
            variant_id: variantId, cuts,
            edit_order_id: edit?.orderId ?? null,
            edit_item_id: edit?.itemId ?? null,
            edit_answers: edit?.answers ?? null,
            hold_order_id: holdOrderId ?? null,
        });
        return response.data;
    },
    /**
     * Dry-run whether the given line items — profile full/half/custom-cut,
     * glass sheet-full/sheet-half/glass-cut, etc. — can be fulfilled from
     * current stock — reuses the same deduction logic a real checkout would
     * run, but nothing is persisted. Returns { ok: boolean, message:
     * string|null }. Unlike previewGlassCuts, an "insufficient stock" result
     * is a normal 200 (not a 422): this is called automatically on every
     * debounced keystroke via ProfileCalculator/GlassCalculator, and a
     * routine "not enough stock yet" state shouldn't trigger the global
     * error-toast interceptor above.
     */
    checkCutFeasibility: async (productId, variantId, lineItems, editOrderId = null, editItemId = null, editAnswers = null) => {
        const response = await api.post(`/products/${productId}/cut-feasibility`, {
            variant_id: variantId,
            line_items: lineItems,
            // Set while editing a saved order: the check then gives that order's own
            // material back first, as the edit will - the item open in the calculator
            // reversed with the cut answers given there.
            edit_order_id: editOrderId ?? null,
            edit_item_id: editItemId ?? null,
            edit_answers: editAnswers ?? null,
        });
        return response.data;
    },
    getRestockHistory: async (skip = 0, limit = 100, productId = null) => {
        const params = new URLSearchParams({ skip, limit });
        if (productId) params.append('product_id', productId);
        const response = await api.get(`/products/restock-history?${params}`);
        return response.data;
    },
    /**
     * Dry-run: given cut pieces whose recorded source turned out to be wrong
     * (the cutter missed), what replacement offcut/sheet would the engine use
     * to supply them, and what would it leave behind? Nothing is persisted.
     * pieces: [{ width, height }] (mm). forcedOffcutId overrides the
     * auto-suggestion with a specific existing offcut. Returns { events }.
     */
    previewOffcutReplacement: async (productId, { variantId, pieces, forcedOffcutId } = {}) => {
        const response = await api.post(`/products/${productId}/offcut-replacement-preview`, {
            variant_id: variantId, pieces, forced_offcut_id: forcedOffcutId,
        });
        return response.data;
    },
};

export const AttributeService = {
    getAll: async () => {
        const response = await api.get('/attributes/');
        return response.data;
    },
    createClass: async (name, type = 'list') => {
        const response = await api.post('/attributes/', { name, type });
        return response.data;
    },
    renameClass: async (classId, name) => {
        const response = await api.put(`/attributes/${classId}`, { name });
        return response.data;
    },
    deleteClass: async (classId) => {
        const response = await api.delete(`/attributes/${classId}`);
        return response.data;
    },
    addValue: async (classId, value) => {
        const response = await api.post(`/attributes/${classId}/values`, { value });
        return response.data;
    },
    renameValue: async (valueId, value) => {
        const response = await api.put(`/attributes/values/${valueId}`, { value });
        return response.data;
    },
    deleteValue: async (valueId) => {
        const response = await api.delete(`/attributes/values/${valueId}`);
        return response.data;
    },
};

export const FinancialService = {
    /** paymentData: { orderId, amount, paymentMethod, paymentDetails? } — paymentDetails is the
     * cash/mpesa split breakdown (e.g. { cash: 100, mpesa: 200 }), only meaningful when paymentMethod is 'split'. */
    createPayment: async (paymentData) => {
        const response = await api.post('/financials/payments', paymentData);
        return response.data;
    },
    /** Aggregate outstanding balances across all customers — feeds the Dues page. */
    getOutstandingCredits: async () => {
        const response = await api.get('/financials/credits/outstanding');
        return response.data;
    },
    /** Full payment history (every reason — order/debt/refund) for one order —
     * feeds the Dues Follow-Up debt-detail view. */
    getPaymentsForOrder: async (orderId) => {
        const response = await api.get(`/financials/payments/order/${orderId}`);
        return response.data;
    },
    getTodayCash: async () => {
        const response = await api.get('/financials/payments/cash/today');
        return response.data;
    },
    getDateCash: async (date) => {
        const response = await api.get(`/financials/payments/cash/${date}`);
        return response.data;
    },
    /** CEO oversight: money received in a day/month/year, by payment method, plus order
     * volume/status counts for the same window. date (YYYY-MM-DD) defaults to today. */
    getSummary: async (period = 'day', date = null) => {
        const params = new URLSearchParams({ period });
        if (date) params.append('date', date);
        const response = await api.get(`/financials/summary?${params}`);
        return response.data;
    },
    getCustomerCredits: async (customerId) => {
        const response = await api.get(`/financials/credits/customer/${customerId}`);
        return response.data;
    }
};

export const UserService = {
    login: async (formData) => {
        // Form Data for OAuth2
        const params = new URLSearchParams();
        params.append('username', formData.username);
        params.append('password', formData.password);

        const response = await api.post('/users/token', params, {
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' }
        });
        return response.data;
    },
    register: async (userData) => {
        const response = await api.post('/users/register', userData);
        return response.data;
    },
    getMe: async () => {
        const response = await api.get('/users/me');
        return response.data;
    },
    createCustomer: async (customerData) => {
        const response = await api.post('/users/customers', customerData);
        return response.data;
    },
    getAllUsers: async () => {
        const response = await api.get('/users/');
        return response.data;
    },
    getUser: async (id) => {
        const response = await api.get(`/users/${id}`);
        return response.data;
    },
    deleteUser: async (id) => {
        const response = await api.delete(`/users/${id}`);
        return response.data;
    },
    getCustomers: async () => {
        const response = await api.get('/users/customers');
        return response.data;
    },
    resetPassword: async (userId, data) => {
        // data: { currentPassword, newPassword, confirmNewPassword }
        const response = await api.post(`/users/${userId}/password-reset`, data);
        return response.data;
    },
    changePassword: async (userId, data) => {
        // data: { currentPassword (the temporary one), newPassword, confirmNewPassword }
        const response = await api.post(`/users/${userId}/change-password`, data);
        return response.data;
    },
    adminResetPassword: async (userId, newPassword) => {
        const response = await api.post(`/users/${userId}/admin-reset-password`, { newPassword });
        return response.data;
    },
    updateRole: async (userId, role) => {
        const response = await api.put(`/users/${userId}/role`, { role });
        return response.data;
    },
    updateStatus: async (userId, isActive) => {
        const response = await api.put(`/users/${userId}/status`, { isActive });
        return response.data;
    },
};

export const InvoiceService = {
    /** Create a new invoice (quotation/draft). */
    create: async (invoiceData) => {
        const response = await api.post('/invoices/', invoiceData);
        return response.data;
    },
    /** List all invoices. Pass status to filter: 'draft'|'sent'|'converted'|'cancelled' */
    getAll: async (skip = 0, limit = 500, status = null) => { // quotations: 100 hid older ones
        const params = new URLSearchParams({ skip, limit });
        if (status) params.append('status', status);
        const response = await api.get(`/invoices/?${params}`);
        return response.data;
    },
    /** Get a single invoice by ID. */
    get: async (id) => {
        const response = await api.get(`/invoices/${id}`);
        return response.data;
    },
    /** Update a draft invoice (items, customer, totals, or mark sent/cancelled). */
    update: async (id, data) => {
        const response = await api.put(`/invoices/${id}`, data);
        return response.data;
    },
    /**
     * Convert an invoice into a confirmed sales order.
     * data: { amount_paid, payment_method, payment_details?, discount? }
     */
};

export const MessagingService = {
    send: async (msgData) => {
        const response = await api.post('/messages/', msgData);
        return response.data;
    },
    getInbox: async () => {
        const response = await api.get('/messages/inbox');
        return response.data;
    },
    markRead: async (id, statusData) => {
        const response = await api.put(`/messages/${id}/read`, statusData);
        return response.data;
    }
};

export const ToolService = {
    /** Tool catalog. Pass status to filter: 'available'|'taken'|'non_functional' */
    getAll: async (status = null) => {
        const params = status ? `?status=${status}` : '';
        const response = await api.get(`/tools/${params}`);
        return response.data;
    },
    create: async (toolData) => {
        const response = await api.post('/tools/', toolData);
        return response.data;
    },
    update: async (toolId, toolData) => {
        const response = await api.put(`/tools/${toolId}`, toolData);
        return response.data;
    },
    /** Loans (checkouts). params: { status, worker, skip, limit } */
    getLoans: async (params = {}) => {
        const query = new URLSearchParams();
        Object.entries(params).forEach(([k, v]) => { if (v !== null && v !== undefined && v !== '') query.append(k, v); });
        const response = await api.get(`/tools/loans?${query}`);
        return response.data;
    },
    /** data: { workerName, toolIds, notes } */
    createLoan: async (data) => {
        const response = await api.post('/tools/loans', data);
        return response.data;
    },
    /** data: { items: [{ toolId, defectNote, markNonFunctional }] } */
    returnLoan: async (loanId, data) => {
        const response = await api.put(`/tools/loans/${loanId}/return`, data);
        return response.data;
    },
    /** Item condition report — every reported defect + who had it out. CEO only. */
    getIssues: async () => {
        const response = await api.get('/tools/issues');
        return response.data;
    },
};

export const SettingsService = {
    setCancelPin: async (pin, currentPassword = null) => {
        // currentPassword (your account password) is required to replace an existing PIN.
        const response = await api.put('/settings/cancel-pin', { pin, currentPassword });
        return response.data;
    },
    getCancelPinStatus: async () => {
        const response = await api.get('/settings/cancel-pin/status');
        return response.data;
    },
    /** { a4MinPanels } - a glass worksheet cutting this many panels prints on A4 (0 = never). */
    getGlassPrint: async () => (await api.get('/settings/glass-print')).data,
    /** CEO/admin. */
    setGlassPrint: async (a4MinPanels) => (await api.put('/settings/glass-print', { a4MinPanels })).data,
};

export const StockSessionService = {
    /** Finalize a batch of Stock Control cart lines (restocks and/or manually-entered
     * offcuts) in one transaction. payload: { notes?,
     * stock_lines: [{ product_id, variant_id?, entered_quantity, entered_unit?, conversion_factor }],
     * offcut_lines: [{ product_id, variant_id?, length?, width?, height?, quantity }] } */
    finalize: async (payload) => {
        const response = await api.post('/stock-sessions/', payload);
        return response.data;
    },
    /** Session list — ceo-only. */
    list: async (skip = 0, limit = 100) => {
        const response = await api.get(`/stock-sessions/?skip=${skip}&limit=${limit}`);
        return response.data;
    },
    getById: async (sessionId) => {
        const response = await api.get(`/stock-sessions/${sessionId}`);
        return response.data;
    },
    /** CEO-only correction of a single finalized line's quantity. */
    correctItem: async (sessionId, itemId, payload) => {
        const response = await api.patch(`/stock-sessions/${sessionId}/items/${itemId}`, payload);
        return response.data;
    },
    /** CEO-only: permanently deletes an offcut line's pool row (only while untouched since finalizing). */
    deleteOffcutItem: async (sessionId, itemId) => {
        const response = await api.delete(`/stock-sessions/${sessionId}/items/${itemId}`);
        return response.data;
    },
};

export const OpenContainerService = {
    // status: 'open' (default) | 'finished' | '' for all
    list: async (status = 'open', productId = null) => {
        const params = new URLSearchParams();
        params.set('status', status ?? '');
        if (productId) params.set('product_id', productId);
        const response = await api.get(`/open-containers/?${params.toString()}`);
        return response.data;
    },
    // Variants of open-container products that still have a sealed pack to break open.
    listOpenable: async () => {
        const response = await api.get('/open-containers/openable');
        return response.data;
    },
    // Break open exactly one sealed pack -- this is when it leaves stock.
    open: async (productId, variantId, notes = null) => {
        const response = await api.post(`/open-containers/products/${productId}`, { variant_id: variantId, notes });
        return response.data;
    },
    // The pack is physically empty. Nothing returns to stock (it left at open time).
    close: async (containerId, { actualQuantity = null, notes = null } = {}) => {
        const response = await api.post(`/open-containers/${containerId}/close`, {
            actual_quantity: actualQuantity, notes,
        });
        return response.data;
    },
    reopen: async (containerId) => {
        const response = await api.post(`/open-containers/${containerId}/reopen`);
        return response.data;
    },
    // Opened in error -- returns the pack to sealed stock. Rejected by the
    // backend once anything has been dispensed from it.
    cancel: async (containerId) => {
        const response = await api.delete(`/open-containers/${containerId}`);
        return response.data;
    },
    // What packs of this variant have actually yielded, vs. what they claim to hold.
    yieldHistory: async (variantId) => {
        const response = await api.get(`/open-containers/yield/${variantId}`);
        return response.data;
    },
    // CEO/admin only -- per-variant rollup of every pack ever opened.
    utilization: async (productId = null) => {
        const q = productId ? `?product_id=${productId}` : '';
        const response = await api.get(`/open-containers/utilization${q}`);
        return response.data;
    },
    // CEO/admin only -- the sales that drew from one specific pack.
    usage: async (containerId) => {
        const response = await api.get(`/open-containers/${containerId}/usage`);
        return response.data;
    },
};

/**
 * Sale windows — parallel open checkouts (server: core/ordering/windowService.py).
 * A window's stock is held on the server the moment its cart is saved, so every cart
 * change goes through setCart and can be refused (422 not enough stock, 409 the window
 * was changed elsewhere, 410 it expired or closed).
 */
export const WindowService = {
    /** The current cashier's open windows. Does not count as activity. */
    list: async () => (await api.get('/windows/')).data,
    open: async (deviceId = null, label = null) =>
        (await api.post('/windows/', { deviceId, label })).data,
    get: async (windowId) => (await api.get(`/windows/${windowId}`)).data,
    /** Replace the whole cart. payload: { version, items, customerId, customerName,
     * VAT_status, discount, parentOrderId, sourceInvoiceId }. */
    setCart: async (windowId, payload) => (await api.put(`/windows/${windowId}/cart`, payload)).data,
    /** Restart the 15-minute idle clock. */
    touch: async (windowId) => (await api.post(`/windows/${windowId}/touch`)).data,
    /** payload: { version, idempotencyKey, amountPaid, paymentMethod, paymentDetails }.
     * Resend the SAME idempotencyKey when retrying — the retry then returns the original
     * order instead of charging twice. */
    confirm: async (windowId, payload) => (await api.post(`/windows/${windowId}/confirm`, payload)).data,
    /** Close without selling: everything the window held goes back to stock. */
    release: async (windowId) => (await api.delete(`/windows/${windowId}`)).data,
    /** Sign Out: close every open window of the signed-in cashier. */
    releaseMine: async () => (await api.delete('/windows/mine')).data,
    /** Dry run of setCart: { ok, message } - would this cart fit in stock? Nothing is kept. */
    checkCart: async (windowId, payload) => (await api.post(`/windows/${windowId}/cart/check`, payload)).data,
    /** { enabled } - whether sale windows are switched on (CEO/admin switch). */
    getSettings: async () => (await api.get('/windows/settings')).data,
    setSettings: async (enabled) => (await api.put('/windows/settings', { enabled })).data,
    /** Managers: what every open window is holding right now. */
    holds: async () => (await api.get('/windows/holds')).data,
    /** { enabled } - whether open windows' bar leftovers are shared as provisional offcuts. */
    getProvisionalSettings: async () => (await api.get('/windows/provisional-offcuts/settings')).data,
    /** CEO/admin. Refused (409) while any sale window is open. */
    setProvisionalSettings: async (enabled) => (await api.put('/windows/provisional-offcuts/settings', { enabled })).data,
    /** Managers: offcuts that exist only on paper until an open sale window is paid. */
    provisionalOffcuts: async () => (await api.get('/windows/provisional-offcuts')).data,
};

export const FailoverService = {
    /** This machine's identity, peer reachability, last sync timestamps, and history. */
    getStatus: async () => {
        const response = await api.get('/failover/status');
        return response.data;
    },
    /** Dumps this machine's DB, pushes it to the configured peer, and has the
     * peer restore it — the peer's current data is overwritten. No body: the
     * peer URL/secret are server-side config only. */
    pushToPeer: async () => {
        const response = await api.post('/failover/push');
        return response.data;
    },
};

// Attach services to api instance for convenience
api.orderService = OrderService;
api.invoiceService = InvoiceService;
api.productService = ProductService;
api.attributeService = AttributeService;
api.financialService = FinancialService;
api.userService = UserService;
api.messagingService = MessagingService;
api.settingsService = SettingsService;
api.toolService = ToolService;
api.stockSessionService = StockSessionService;
api.openContainerService = OpenContainerService;
api.failoverService = FailoverService;
api.windowService = WindowService;

export default api;
