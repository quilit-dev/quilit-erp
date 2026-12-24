// ─── Centralised API client ────────────────────────────────────────────────
const BASE = '';
const MAX_RETRIES   = 3;
const RETRY_DELAY   = 600;
const RETRY_BACKOFF = 1.5;

const sleep = (ms) => new Promise(r => setTimeout(r, ms));

// ─── Branch context (multi-branch) ───────────────────────────────────────────
// "Branch" == a warehouse/location. When the user focuses a single branch via
// the sidebar switcher, every GET is transparently scoped with ?branch_id=. The
// backend ignores the param on endpoints that don't declare it (FastAPI drops
// undeclared query params), so this is a safe, central way to scope reads
// without touching every page. `null` means "all branches" (admin default).
let _branchFilter = null;
try {
  const v = localStorage.getItem('branch_filter');
  _branchFilter = v && v !== 'all' ? v : null;
} catch { /* localStorage unavailable */ }

export function setBranchFilter(id) {
  _branchFilter = (id == null || id === '' || id === 'all') ? null : String(id);
  try {
    if (_branchFilter == null) localStorage.removeItem('branch_filter');
    else localStorage.setItem('branch_filter', _branchFilter);
  } catch { /* ignore */ }
}

export function getBranchFilter() { return _branchFilter; }

async function extractError(res) {
  const clone = res.clone();
  try {
    const body = await res.json();
    if (typeof body.detail === 'string')  return body.detail;
    if (Array.isArray(body.detail))       return body.detail.map(d => d.msg || String(d)).join('; ');
    if (typeof body.message === 'string') return body.message;
    return JSON.stringify(body);
  } catch {
    try { const t = await clone.text(); if (t && t.length < 300) return t; } catch {}
  }
  return `Server error (HTTP ${res.status})`;
}

async function request(method, path, body, signal) {
  let attempt = 0, delay = RETRY_DELAY;
  while (attempt < MAX_RETRIES) {
    attempt++;
    if (signal?.aborted) throw new DOMException('Aborted', 'AbortError');
    const headers = { 'Content-Type': 'application/json' };
    // Scope reads to the focused branch (see the branch-context block above).
    let url = `${BASE}${path}`;
    if (method === 'GET' && _branchFilter != null && !/[?&]branch_id=/.test(path)) {
      url += (path.includes('?') ? '&' : '?') + 'branch_id=' + encodeURIComponent(_branchFilter);
    }
    let res;
    try {
      res = await fetch(url, {
        method, headers, signal, credentials: 'include',
        body: body !== undefined ? JSON.stringify(body) : undefined,
      });
    } catch (err) {
      if (err.name === 'AbortError') throw err;
      if (attempt < MAX_RETRIES) { await sleep(delay); delay *= RETRY_BACKOFF; continue; }
      throw new Error('Cannot reach server. Make sure the app is running.');
    }
    if (res.status === 401) {
      localStorage.removeItem('user');
      window.location.href = '/login';
      throw new Error('Session expired.');
    }
    if (res.status >= 500 && attempt < MAX_RETRIES) {
      await sleep(delay); delay *= RETRY_BACKOFF; continue;
    }
    if (!res.ok) { throw new Error(await extractError(res)); }
    if (res.status === 204) return null;
    try { return await res.json(); } catch { throw new Error('Invalid server response.'); }
  }
  throw new Error('Server is not responding. Please try again.');
}

export const api = {
  get:    (p, s)    => request('GET',    p, undefined, s),
  post:   (p, b, s) => request('POST',   p, b, s),
  put:    (p, b, s) => request('PUT',    p, b, s),
  patch:  (p, b, s) => request('PATCH',  p, b, s),
  delete: (p, s)    => request('DELETE', p, undefined, s),
};

// Build a query-string suffix ("?a=1&b=2" or "") from a params object.
// An absent value is LEFT OUT. URLSearchParams would otherwise send the words
// "undefined" / "null", and an integer filter then fails validation --- which
// is how exporting invoices with no client filter set became a 422.
export const _qs = (params = {}) => {
  const clean = Object.fromEntries(
    Object.entries(params || {}).filter(([, v]) => v !== undefined && v !== null));
  const q = new URLSearchParams(clean).toString();
  return q ? '?' + q : '';
};

// Auth — login bypasses the shared interceptor so a 401 (wrong password)
// is shown as "Invalid credentials" instead of "Session expired."
export async function login(username, password) {
  const res = await fetch('/api/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    credentials: 'include',
    body: JSON.stringify({ username, password }),
  });
  if (res.status === 401) throw new Error('Invalid credentials. Please check your username and password.');
  if (res.status === 403) throw new Error('Account is disabled. Contact your administrator.');
  if (!res.ok) throw new Error(await extractError(res));
  return res.json();
}
export const logout = () => api.post('/api/auth/logout');
export const getMe  = () => api.get('/api/auth/me');

// Dashboard
export const getDashboard = (s) => api.get('/api/dashboard/', s);

// Clients
export const getClients      = (params = {}, s) => api.get(`/api/clients/${_qs(params)}`, s);
export const unarchiveClient = (id) => api.patch(`/api/clients/${id}/unarchive`);
export const getClient       = (id) => api.get(`/api/clients/${id}`);
// Statement of account: charges, payments and a running balance over a
// window, with everything before it folded into the opening balance.
// One payment against the customer, settling their oldest invoices first.
// The server splits it into one invoice_payments row per invoice touched.
// The dates a customer agreed to clear their account on.
export const getClientPlan   = (id) => api.get(`/api/clients/${id}/plan`);
export const createClientPlan = (id, body, replace = false) =>
  api.post(`/api/clients/${id}/plan${replace ? '?replace=true' : ''}`, body);
export const cancelClientPlan = (id) => api.delete(`/api/clients/${id}/plan`);
export const recordCustomerPayment = (id, body) =>
  api.post(`/api/clients/${id}/payments`, body);
export const getClientStatement = (id, params = {}) =>
  api.get(`/api/clients/${id}/statement${_qs(params)}`);
export const createClient    = (d) => api.post('/api/clients/', d);
export const updateClient    = (id, d) => api.put(`/api/clients/${id}`, d);
export const archiveClient   = (id, reason) => api.patch(`/api/clients/${id}/archive`, { reason });
// Each module owns a per-module unarchive helper (e.g. unarchiveClient above)
// powering its in-module "Show archived" restore. The generic
// `unarchiveItem(module, id)` remains as a cross-module fallback; the central
// Archives page itself is now a read-only overview.

// Projects
export const getProjects       = (params = {}, s) => api.get(`/api/projects/${_qs(params)}`, s);
export const getProject        = (id) => api.get(`/api/projects/${id}`);
export const createProject     = (d) => api.post('/api/projects/', d);
export const updateProject     = (id, d) => api.put(`/api/projects/${id}`, d);
export const archiveProject    = (id, reason) => api.patch(`/api/projects/${id}/archive`, { reason });
export const unarchiveProject  = (id) => api.patch(`/api/projects/${id}/unarchive`);

// Quotations (proposals only — no payments)
export const getQuotations       = (params = {}, s) => api.get(`/api/quotations/${_qs(params)}`, s);
export const getQuotation        = (id) => api.get(`/api/quotations/${id}`);
export const createQuotation     = (d)  => api.post('/api/quotations/', d);
export const updateQuotation     = (id, d) => api.put(`/api/quotations/${id}`, d);
export const voidQuotation       = (id, reason) => api.patch(`/api/quotations/${id}/void`, { reason });
export const unvoidQuotation     = (id) => api.patch(`/api/quotations/${id}/unvoid`);
export const archiveQuotation    = (id, reason) => api.patch(`/api/quotations/${id}/archive`, { reason });
export const unarchiveQuotation  = (id) => api.patch(`/api/quotations/${id}/unarchive`);
export const convertToInvoice    = (id) => api.post(`/api/quotations/${id}/convert-to-invoice`);

// Invoices + cumulative payments
export const getInvoices       = (params = {}, s) => api.get(`/api/invoices/${_qs(params)}`, s);
export const getInvoice        = (id)   => api.get(`/api/invoices/${id}`);
export const createInvoice     = (d)    => api.post('/api/invoices/', d);
export const updateInvoice     = (id, d) => api.put(`/api/invoices/${id}`, d);
export const archiveInvoice    = (id, reason) => api.patch(`/api/invoices/${id}/archive`, { reason });
export const unarchiveInvoice  = (id) => api.patch(`/api/invoices/${id}/unarchive`);
export const voidInvoice       = (id, reason) => api.patch(`/api/invoices/${id}/void`, { reason });
// Allocates the receipt voucher number on first call and returns the SAME one
// thereafter — the voucher is one reprintable document per invoice, not a new
// one per printing. See backend/routers/invoices.py:issue_receipt_voucher.
export const issueReceiptVoucher = (id) => api.post(`/api/invoices/${id}/receipt-voucher`);
// The same, for one CUSTOMER payment: a single receipt naming every
// invoice the money reached. Also allocates once and reprints the same.
export const listCustomerPayments = (id) => api.get(`/api/clients/${id}/payments`);
export const issuePaymentVoucher  = (id) => api.post(`/api/clients/payments/${id}/voucher`);
// Undo a customer payment whole: every slice comes off its invoice with its
// ledger reversal, and the payment is kept, marked voided, with the reason.
export const voidCustomerPayment  = (id, reason) => api.post(`/api/clients/payments/${id}/void`, { reason });
export const unvoidInvoice     = (id)         => api.patch(`/api/invoices/${id}/unvoid`);
// Payment plans. The schedule is stored; which instalments are SETTLED is
// derived from the invoice's payments on every read, so it can never disagree
// with the balance. See backend/installments.py.
export const getPaymentPlan    = (id)    => api.get(`/api/invoices/${id}/plan`);
export const createPaymentPlan = (id, d) => api.post(`/api/invoices/${id}/plan`, d);
// A rebuild (POST) is refused once money has arrived, because regenerating the
// schedule re-reads what has already been settled. The edit states the rows
// instead, and the server freezes the ones payments have reached.
export const editPaymentPlan   = (id, d) => api.patch(`/api/invoices/${id}/plan`, d);
export const deletePaymentPlan = (id)    => api.delete(`/api/invoices/${id}/plan`);

export const addInvoicePayment    = (id, d)       => api.post(`/api/invoices/${id}/payments`, d);
export const deleteInvoicePayment = (invId, payId) => api.delete(`/api/invoices/${invId}/payments/${payId}`);
// An invoice that takes its stock lines out of stock, and the undo.
export const takeInvoiceStock    = (id) => api.post(`/api/invoices/${id}/stock`);
export const putBackInvoiceStock = (id) => api.delete(`/api/invoices/${id}/stock`);

// Inventory
export const getInventory           = (params = {}, s) => api.get(`/api/inventory/${_qs(params)}`, s);
export const getInventoryByWarehouse = (itemId) => api.get(`/api/inventory/${itemId}/by-warehouse`);
// Stock held for a named customer — who, how much, and giving it back.
export const getStockReservations    = (params = {}) => api.get(`/api/inventory/reservations${_qs(params)}`);
export const createStockReservation  = (d)    => api.post('/api/inventory/reservations', d);
export const releaseStockReservation = (id, d) => api.patch(`/api/inventory/reservations/${id}/release`, d);
export const getInventoryByWarehouseReport = () => api.get('/api/reports/inventory-by-warehouse');
export const createInventoryItem    = (d)    => api.post('/api/inventory/', d);
export const updateInventoryItem    = (id, d) => api.put(`/api/inventory/${id}`, d);
export const archiveInventoryItem   = (id)   => api.patch(`/api/inventory/${id}/archive`);
export const unarchiveInventoryItem = (id)   => api.patch(`/api/inventory/${id}/unarchive`);
// Hard delete, for an item nothing refers to. `getInventoryItemUsage` is what
// the screen asks first, so the operator is offered the button only when it
// will work — and told what is in the way when it will not.
export const getInventoryItemUsage  = (id)   => api.get(`/api/inventory/${id}/usage`);
export const deleteInventoryItem    = (id)   => api.delete(`/api/inventory/${id}`);
// Emptying the whole inventory (vendor superadmin): the plan, then the deed.
export const getInventoryWipePlan   = ()     => api.get('/api/inventory/wipe/plan');
export const wipeInventory          = (d)    => api.post('/api/inventory/wipe', d);
export const updateStock            = (id, d) => api.patch(`/api/inventory/${id}/stock`, d);
export const getStockMovements      = (id)   => api.get(`/api/inventory/${id}/movements`);
export const deductToProject        = (id, d) => api.post(`/api/inventory/${id}/deduct-to-project`, d);
// Products & variants
export const getProducts            = (params = {}, s) => api.get(`/api/products/${_qs(params)}`, s);
export const getProduct             = (id)   => api.get(`/api/products/${id}`);
export const createProduct          = (d)    => api.post('/api/products/', d);
export const updateProduct          = (id, d) => api.put(`/api/products/${id}`, d);
export const archiveProduct         = (id)   => api.patch(`/api/products/${id}/archive`);
export const addProductVariant      = (id, d) => api.post(`/api/products/${id}/variants`, d);
// Owner-defined category registry (per domain: inventory/expense/asset/project)
export const getCategories          = (domain) => api.get(`/api/categories${domain ? `?domain=${encodeURIComponent(domain)}` : ''}`);
export const createCategory         = (d)     => api.post('/api/categories', d);
export const updateCategory         = (id, d) => api.put(`/api/categories/${id}`, d);
export const archiveCategory        = (id)    => api.patch(`/api/categories/${id}/archive`);
export const getAttributeDefs       = (params = {}) => api.get(`/api/products/attribute-defs${_qs(params)}`);
export const createAttributeDef     = (d)    => api.post('/api/products/attribute-defs', d);
export const updateAttributeDef     = (id, d) => api.put(`/api/products/attribute-defs/${id}`, d);
export const deleteAttributeDef     = (id)   => api.delete(`/api/products/attribute-defs/${id}`);
// Promotions (automatic POS discounts)
export const getPromotions          = (params = {}) => api.get(`/api/promotions/${_qs(params)}`);
export const getActivePromotions    = ()     => api.get('/api/promotions/active');
export const createPromotion        = (d)    => api.post('/api/promotions/', d);
export const updatePromotion        = (id, d) => api.put(`/api/promotions/${id}`, d);
export const togglePromotion        = (id)   => api.patch(`/api/promotions/${id}/toggle`);
export const archivePromotion       = (id)   => api.patch(`/api/promotions/${id}/archive`);
// Batch / lot tracking
export const getLots                = (params = {}) => api.get(`/api/inventory/lots${_qs(params)}`);
export const getLot                 = (id)   => api.get(`/api/inventory/lots/${id}`);

// Purchases
export const getPurchases         = (qs)   => api.get(`/api/purchases/${qs || ''}`);
// ── Returns: credit notes (customers) and debit notes (suppliers) ─────────
export const getSalesReturns       = (params = {}) => api.get(`/api/returns/sales${_qs(params)}`);
export const getSalesReturn        = (id) => api.get(`/api/returns/sales/${id}`);
export const getInvoiceReturnable  = (invoiceId) => api.get(`/api/returns/sales/invoice/${invoiceId}/returnable`);
export const createSalesReturn     = (d) => api.post('/api/returns/sales', d);
export const voidSalesReturn       = (id, reason) => api.patch(`/api/returns/sales/${id}/void`, { reason });
export const getPurchaseReturns    = (params = {}) => api.get(`/api/returns/purchases${_qs(params)}`);
export const getPurchaseReturn     = (id) => api.get(`/api/returns/purchases/${id}`);
export const getPurchaseReturnable = (purchaseId) => api.get(`/api/returns/purchases/purchase/${purchaseId}/returnable`);
export const createPurchaseReturn  = (d) => api.post('/api/returns/purchases', d);
export const voidPurchaseReturn    = (id, reason) => api.patch(`/api/returns/purchases/${id}/void`, { reason });
export const getCustomerCredit     = (clientId) => api.get(`/api/returns/credit/customer/${clientId}`);
export const getSupplierCredit     = (params = {}) => api.get(`/api/returns/credit/supplier${_qs(params)}`);
export const getPurchase          = (id)   => api.get(`/api/purchases/${id}`);
export const getPurchaseStats     = ()     => api.get('/api/purchases/stats');
export const createPurchase       = (d)    => api.post('/api/purchases/', d);
export const updatePurchase       = (id, d) => api.put(`/api/purchases/${id}`, d);
// `payout` is only meaningful on the move to Paid: how it was settled
// and out of which account. Omitted, the server behaves as it always
// did and posts to cash.
export const updatePurchaseStatus = (id, status, payout = null) =>
  api.patch(`/api/purchases/${id}/status`, { status, ...(payout || {}) });
// Voiding reverses a purchase: goods off the shelf, entry mirrored in the
// ledger, expense voided. Refused with a 409 naming the shortfall when the
// goods have already moved on — surface that message rather than a generic one.
export const voidPurchase         = (id, reason) =>
  api.patch(`/api/purchases/${id}/void`, { reason });
// Paying is its own event now, and it does not move stock: a pre-ordered
// delivery is paid for when the money goes and received when the lorry comes.
// Any number of instalments — a deposit on order, the balance on delivery.
export const getPurchasePayments  = (id)   => api.get(`/api/purchases/${id}/payments`);
export const payPurchase          = (id, d) => api.post(`/api/purchases/${id}/payments`, d);
export const voidPurchasePayment  = (id, paymentId, reason) =>
  api.patch(`/api/purchases/${id}/payments/${paymentId}/void`, { reason });
export const archivePurchase      = (id)   => api.patch(`/api/purchases/${id}/archive`);
export const unarchivePurchase    = (id)   => api.patch(`/api/purchases/${id}/unarchive`);

// Finance
export const getMonthlyReport = (s) => api.get('/api/finance/monthly', s);
export const getExpenses        = (params = {}, s) =>
  api.get(`/api/finance/expenses${_qs(params)}`, s);
export const createExpense      = (d) => api.post('/api/finance/expenses', d);
export const updateExpense      = (id, d) => api.put(`/api/finance/expenses/${id}`, d);
export const voidExpense        = (id, reason) => api.patch(`/api/finance/expenses/${id}/void`, { reason });
// Payments against an expense recorded as owed (on credit).
export const getExpensePayments = (id) => api.get(`/api/finance/expenses/${id}/payments`);
export const addExpensePayment  = (id, d) => api.post(`/api/finance/expenses/${id}/payments`, d);
export const voidExpensePayment = (id, pid, reason) =>
  api.patch(`/api/finance/expenses/${id}/payments/${pid}/void`, { reason });

// Finance — range-based endpoints
export const getFinanceRangeSummary = (params = {}, s) => api.get(`/api/finance/range-summary${_qs(params)}`, s);
export const getFinanceRangeMonthly = (params = {}, s) => api.get(`/api/finance/range-monthly${_qs(params)}`, s);
export const getFinanceRangeDetail  = (params = {}, s) => api.get(`/api/finance/range-detail${_qs(params)}`, s);

// Distinct category values actually used on inventory rows (not the registry).
// Kept for back-compat where a "categories in use" list is wanted.
export async function getUsedCategories() {
  const res = await fetch('/api/inventory/categories', { credentials: 'include' });
  if (!res.ok) throw new Error('Failed to load categories');
  return res.json();
}
// Users (admin only)
export const getUsers            = (params = {}) => api.get(`/api/users/${_qs(params)}`);
export const getUser             = (id)    => api.get(`/api/users/${id}`);
export const createUser          = (d)     => api.post('/api/users/', d);
export const updateUser          = (id, d) => api.put(`/api/users/${id}`, d);
export const deleteUser          = (id)    => api.delete(`/api/users/${id}`);
export const resetUserPassword   = (id, d) => api.post(`/api/users/${id}/reset-password`, d);
export const toggleUserActive    = (id)    => api.patch(`/api/users/${id}/toggle-active`);
export const getUserSessions     = ()      => api.get('/api/users/sessions');
export const getOnlineUsers      = ()      => api.get('/api/users/online');
export const revokeSession       = (id)    => api.delete(`/api/users/sessions/${id}`);

// Roles (admin only)
export const getRoles            = ()      => api.get('/api/roles/');
export const getRole             = (id)    => api.get(`/api/roles/${id}`);
export const createRole          = (d)     => api.post('/api/roles/', d);
export const updateRole          = (id, d) => api.put(`/api/roles/${id}`, d);
export const deleteRole          = (id)    => api.delete(`/api/roles/${id}`);
export const setRolePermissions  = (id, d) => api.put(`/api/roles/${id}/permissions`, d);

// Suppliers
export const getSuppliers      = (params = {}) => api.get(`/api/suppliers/${_qs(params)}`);
export const getSupplier       = (id)    => api.get(`/api/suppliers/${id}`);
export const createSupplier    = (d)     => api.post('/api/suppliers/', d);
export const updateSupplier    = (id, d) => api.put(`/api/suppliers/${id}`, d);
export const archiveSupplier   = (id)    => api.patch(`/api/suppliers/${id}/archive`);
export const unarchiveSupplier = (id)    => api.patch(`/api/suppliers/${id}/unarchive`);

// Bulk import wizard (clients / suppliers / inventory)
export const getImportSchema = (entity, mode) => api.get(`/api/imports/${entity}/schema${mode === 'update' ? '?mode=update' : ''}`);
export const validateImport  = (entity, body) => api.post(`/api/imports/${entity}/validate`, body);
export const commitImport    = (entity, body) => api.post(`/api/imports/${entity}/commit`, body);

// Audit log
export const getAuditLog = (params = {}) => api.get(`/api/audit/${_qs(params)}`);
export const getAuditFilters = () => api.get('/api/audit/filters');
export const verifyAuditChain = () => api.get('/api/audit/verify');
export const purgeAuditLog = (olderThanDays) =>
  api.delete(`/api/audit/purge?older_than_days=${olderThanDays}`);

// Documents — only the writers are used at the moment; list/read/delete
// helpers exist server-side but are wired up per-feature elsewhere.
export const saveDocument       = (d)         => api.post('/api/documents/', d);
export const getDocumentContent = (id)        => api.get(`/api/documents/${id}/content`);

// Global search
export const searchAll = (q, signal) => api.get(`/api/search/?q=${encodeURIComponent(q)}`, signal);

// Settings — backup & integrity
export const getBackupStatus   = ()  => api.get('/api/settings/backup-status');
export const runBackupNow      = ()  => api.post('/api/settings/backup-now');
export const exportBackup      = (d) => api.post('/api/settings/backup-export', d);
export const runIntegrityCheck = ()  => api.get('/api/settings/integrity-check');

// Settings — exchange rate (manual, admin-set)
export const getExchangeRate   = ()  => api.get('/api/settings/exchange-rate');
export const setExchangeRate   = (d) => api.post('/api/settings/exchange-rate', d);

// Tax rates (admin-managed configuration)
export const getTaxRates    = (s)     => api.get('/api/tax-rates/', s);
export const createTaxRate  = (d)     => api.post('/api/tax-rates/', d);
export const updateTaxRate  = (id, d) => api.put(`/api/tax-rates/${id}`, d);
export const deleteTaxRate  = (id)    => api.delete(`/api/tax-rates/${id}`);

// Setup wizard (no auth). These bypass the shared `request()` interceptor, so
// they must parse defensively: a 500 returns plain text ("Internal Server
// Error"), which a naive r.json() turns into a confusing
// "Unexpected token 'I'…" instead of a real message.
async function _readSetupJson(res) {
  const text = await res.text();
  let body = null;
  if (text) { try { body = JSON.parse(text); } catch { /* non-JSON error page */ } }
  if (!res.ok) {
    throw new Error(
      (body && (body.detail || body.message)) ||
      (res.status >= 500
        ? 'Server error during setup. If you just reset the database, restart the app and try again.'
        : `Setup failed (HTTP ${res.status}).`)
    );
  }
  return body ?? {};
}
export const getSetupStatus  = ()  => fetch('/api/settings/setup-status').then(_readSetupJson);
export const completeSetup   = (d) => fetch('/api/settings/complete-setup', {
  method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(d),
}).then(_readSetupJson);

// How long this business's trial/licence has left. {applicable:false} in
// single-tenant mode, so the banner simply never renders.
export const getLicenceStatus = () => api.get('/api/settings/licence-status');

// Auth — force password change
export const forceChangePassword = (new_password) => api.post('/api/auth/force-change-password', { new_password });

// Auth — a user changing their OWN password. Needs the current one, so this is
// safe for every role: it grants nothing an account holder does not already
// have, unlike the admin reset in the Users screen.
export const changePassword = (old_password, new_password) =>
  api.post('/api/auth/change-password', { old_password, new_password });

// Restore backup (.db file upload)
export function restoreBackup(file) {
  const fd = new FormData();
  fd.append('file', file);
  return fetch('/api/settings/restore', {
    method: 'POST',
    credentials: 'include',
    body: fd,
  }).then(async r => {
    const b = await r.json();
    if (!r.ok) throw new Error(b.detail || 'Restore failed');
    return b;
  });
}

// Reports
export const getReportProjects     = (params = {}, s) => api.get(`/api/reports/projects${_qs(params)}`, s);
export const getReportClients      = (params = {}, s) => api.get(`/api/reports/clients${_qs(params)}`, s);
export const getReportInvoiceAging = (params = {}, s) => api.get(`/api/reports/invoice-aging${_qs(params)}`, s);
export const getReportPaymentPlans = (params = {}, s) => api.get(`/api/reports/payment-plans${_qs(params)}`, s);
export const getReportSalesByAddress = (params = {}, s) => api.get(`/api/reports/sales-by-address${_qs(params)}`, s);
export const getReportExpenses     = (params = {}, s) => api.get(`/api/reports/expenses${_qs(params)}`, s);
export const getReportProfitSummary = (params = {}, s) => api.get(`/api/reports/profit-summary${_qs(params)}`, s);
export const getReportTopItems      = (params = {}, s) => api.get(`/api/reports/top-items${_qs(params)}`, s);
export const getReportItemLedger    = (params = {}, s) => api.get(`/api/reports/item-ledger${_qs(params)}`, s);
export const getReportPipeline     = (params = {}, s) => api.get(`/api/reports/pipeline${_qs(params)}`, s);
export const getReportVAT          = (params = {}, s) => api.get(`/api/reports/vat${_qs(params)}`, s);
export const getBranchComparison   = (params = {}, s) => api.get(`/api/reports/branch-comparison${_qs(params)}`, s);

// CRM
export const getCRMDashboard   = (s)              => api.get('/api/crm/dashboard', s);
export const getCRMLeads       = (params = {}, s) => api.get(`/api/crm/leads${_qs(params)}`, s);
export const getCRMLead        = (id)             => api.get(`/api/crm/leads/${id}`);
export const createCRMLead     = (d)              => api.post('/api/crm/leads', d);
export const updateCRMLead     = (id, d)          => api.put(`/api/crm/leads/${id}`, d);
export const archiveCRMLead    = (id)             => api.patch(`/api/crm/leads/${id}/archive`);
export const unarchiveCRMLead  = (id)             => api.patch(`/api/crm/leads/${id}/unarchive`);
export const convertCRMLead    = (id, d)          => api.post(`/api/crm/leads/${id}/convert`, d);
export const getCRMContacts    = (params = {}, s) => api.get(`/api/crm/contacts${_qs(params)}`, s);
export const createCRMContact  = (d)              => api.post('/api/crm/contacts', d);
export const updateCRMContact  = (id, d)          => api.put(`/api/crm/contacts/${id}`, d);
export const deleteCRMContact  = (id)             => api.delete(`/api/crm/contacts/${id}`);
export const getCRMActivities  = (params = {}, s) => api.get(`/api/crm/activities${_qs(params)}`, s);
export const createCRMActivity = (d)              => api.post('/api/crm/activities', d);
export const updateCRMActivity = (id, d)          => api.put(`/api/crm/activities/${id}`, d);
export const toggleActivityDone = (id)            => api.patch(`/api/crm/activities/${id}/done`);
export const deleteCRMActivity = (id)             => api.delete(`/api/crm/activities/${id}`);
export const getCRMDeals       = (params = {}, s) => api.get(`/api/crm/deals${_qs(params)}`, s);
export const createCRMDeal     = (d)              => api.post('/api/crm/deals', d);
export const updateCRMDeal     = (id, d)          => api.put(`/api/crm/deals/${id}`, d);
export const updateDealStage   = (id, d)          => api.patch(`/api/crm/deals/${id}/stage`, d);
export const archiveCRMDeal    = (id)             => api.patch(`/api/crm/deals/${id}/archive`);
export const unarchiveCRMDeal  = (id)             => api.patch(`/api/crm/deals/${id}/unarchive`);
export const getCRMDropdownClients    = ()         => api.get('/api/crm/dropdown/clients');
export const getCRMDropdownQuotations = ()         => api.get('/api/crm/dropdown/quotations');
export const getCRMDropdownUsers      = ()         => api.get('/api/crm/dropdown/users');

// Planning
export const getPlanningProjects    = (params = {}, s) => api.get(`/api/planning/projects${_qs(params)}`, s);
export const createPlanningProject  = (d)              => api.post('/api/planning/projects', d);
export const updatePlanningProject  = (id, d)          => api.put(`/api/planning/projects/${id}`, d);
export const archivePlanningProject = (id)             => api.patch(`/api/planning/projects/${id}/archive`);
export const unarchivePlanningProject = (id)           => api.patch(`/api/planning/projects/${id}/unarchive`);
export const getPlanningTasks       = (params = {}, s) => api.get(`/api/planning/tasks${_qs(params)}`, s);
export const createPlanningTask     = (d)              => api.post('/api/planning/tasks', d);
export const updatePlanningTask     = (id, d)          => api.put(`/api/planning/tasks/${id}`, d);
export const updateTaskDates        = (id, d)          => api.patch(`/api/planning/tasks/${id}/dates`, d);
export const updateTaskStatus       = (id, d)          => api.patch(`/api/planning/tasks/${id}/status`, d);
export const updateTaskProgress     = (id, d)          => api.patch(`/api/planning/tasks/${id}/progress`, d);
export const archivePlanningTask    = (id)             => api.patch(`/api/planning/tasks/${id}/archive`);
export const unarchivePlanningTask  = (id)             => api.patch(`/api/planning/tasks/${id}/unarchive`);
export const getPlanningMilestones  = (params = {}, s) => api.get(`/api/planning/milestones${_qs(params)}`, s);
export const getPlanningSummary     = (s)              => api.get('/api/planning/summary', s);
export const getPlanningDropdownClients = ()           => api.get('/api/planning/dropdown/clients');
export const getPlanningDropdownUsers   = ()           => api.get('/api/planning/dropdown/users');

// Standalone calendar events (independent of projects/tasks)
export const getPlanningEvents      = (params = {}, s) => api.get(`/api/planning/events${_qs(params)}`, s);
export const createPlanningEvent    = (d)              => api.post('/api/planning/events', d);
export const updatePlanningEvent    = (id, d)          => api.put(`/api/planning/events/${id}`, d);
export const deletePlanningEvent    = (id)             => api.delete(`/api/planning/events/${id}`);

// Finance — accounting periods + reconciliation
// The cross-module scan behind the insight panel: one request, aggregated
// in SQL across every module the caller may see.
export const getBusinessSignals = (params = {}) =>
  api.get(`/api/insights/${_qs(params)}`);
export const getFinancePeriods   = ()              => api.get('/api/finance/periods');
export const lockPeriod          = (year, month)   => api.post(`/api/finance/periods/${year}/${month}/lock`);
export const unlockPeriod        = (year, month)   => api.post(`/api/finance/periods/${year}/${month}/unlock`);
export const getReconciliation   = ()              => api.get('/api/finance/reconciliation');

// Notifications
export const getNotifications      = (params = {}) => api.get(`/api/notifications/${_qs(params)}`);
export const getNotificationCount  = ()            => api.get('/api/notifications/count');
export const markNotificationRead  = (id)          => api.patch(`/api/notifications/${id}/read`);
export const markAllNotificationsRead = ()          => api.patch('/api/notifications/mark-all-read');
export const deleteNotification    = (id)          => api.delete(`/api/notifications/${id}`);
export const clearReadNotifications = ()           => api.delete('/api/notifications/clear-read');

// Approval Policies
export const getApprovalPolicies    = ()        => api.get('/api/approval-policies/');
export const getApprovalPolicyMeta  = ()        => api.get('/api/approval-policies/meta/modules');
export const createApprovalPolicy   = (d)       => api.post('/api/approval-policies/', d);
export const updateApprovalPolicy   = (id, d)   => api.put(`/api/approval-policies/${id}`, d);
export const toggleApprovalPolicy   = (id)      => api.patch(`/api/approval-policies/${id}/toggle`);
export const deleteApprovalPolicy   = (id)      => api.delete(`/api/approval-policies/${id}`);

// Approval Requests
export const getApprovalRequests    = (params = {}) => api.get(`/api/approval-requests/${_qs(params)}`);
export const getApprovalRequest     = (id)          => api.get(`/api/approval-requests/${id}`);
export const approveRequest         = (id, d = {})  => api.post(`/api/approval-requests/${id}/approve`, d);
export const rejectRequest          = (id, d = {})  => api.post(`/api/approval-requests/${id}/reject`, d);
export const forceApproveRequest    = (id, d = {})  => api.post(`/api/approval-requests/${id}/force-approve`, d);
export const cancelApprovalRequest  = (id, d = {})  => api.post(`/api/approval-requests/${id}/cancel`, d);

// Human Resources
export const getHRSummary        = ()            => api.get('/api/hr/summary');
export const getDepartments      = (params = {}) => api.get(`/api/hr/departments${_qs(params)}`);
export const createDepartment    = (d)           => api.post('/api/hr/departments', d);
export const updateDepartment    = (id, d)       => api.put(`/api/hr/departments/${id}`, d);
export const archiveDepartment   = (id)          => api.patch(`/api/hr/departments/${id}/archive`);
export const unarchiveDepartment = (id)          => api.patch(`/api/hr/departments/${id}/unarchive`);
export const getEmployees        = (params = {}) => api.get(`/api/hr/employees${_qs(params)}`);
export const getEmployee         = (id)          => api.get(`/api/hr/employees/${id}`);
export const createEmployee      = (d)           => api.post('/api/hr/employees', d);
export const updateEmployee      = (id, d)       => api.put(`/api/hr/employees/${id}`, d);
export const archiveEmployee     = (id)          => api.patch(`/api/hr/employees/${id}/archive`);
export const unarchiveEmployee   = (id)          => api.patch(`/api/hr/employees/${id}/unarchive`);
// Attendance (daily)
export const getAttendance        = (date)        => api.get(`/api/hr/attendance?date=${encodeURIComponent(date)}`);
export const saveAttendanceBulk   = (d)           => api.post('/api/hr/attendance/bulk', d);
export const getAttendanceSummary = (month)       => api.get(`/api/hr/attendance/summary?month=${encodeURIComponent(month)}`);
export const deriveAttendance     = (d)           => api.post('/api/hr/attendance/derive', d);
// The fingerprint clock. Devices, the enrolment numbers they report, and what a
// normal working day looks like. The device token itself never comes back from
// a read -- it is shown once, when the device is created or rotated.
export const getTimeDevices       = ()            => api.get('/api/hr/timeclock/devices');
export const createTimeDevice     = (d)           => api.post('/api/hr/timeclock/devices', d);
export const rotateTimeDevice     = (id)          => api.post(`/api/hr/timeclock/devices/${id}/rotate`, {});
export const revokeTimeDevice     = (id)          => api.delete(`/api/hr/timeclock/devices/${id}`);
export const getDeviceUsers       = ()            => api.get('/api/hr/timeclock/device-users');
export const getPunches           = (p = {})      => api.get(`/api/hr/timeclock/punches${_qs(p)}`);
export const setDeviceUser        = (id, d)       => api.put(`/api/hr/timeclock/device-users/${id}`, d);
export const getWorkSchedules     = ()            => api.get('/api/hr/timeclock/schedules');
export const createWorkSchedule   = (d)           => api.post('/api/hr/timeclock/schedules', d);
export const updateWorkSchedule   = (id, d)       => api.put(`/api/hr/timeclock/schedules/${id}`, d);
export const archiveWorkSchedule  = (id)          => api.delete(`/api/hr/timeclock/schedules/${id}`);
export const getLeaveRequests    = (params = {}) => api.get(`/api/hr/leave${_qs(params)}`);
export const createLeaveRequest  = (d)           => api.post('/api/hr/leave', d);
export const approveLeave        = (id, d = {})  => api.post(`/api/hr/leave/${id}/approve`, d);
export const rejectLeave         = (id, d = {})  => api.post(`/api/hr/leave/${id}/reject`, d);
export const deleteLeaveRequest  = (id)          => api.delete(`/api/hr/leave/${id}`);

// ── HR: employee file attachments (CV / contract / other) ─────────────────
// Uploads go through a raw fetch because they're multipart, not JSON. We
// keep the cookie-credentialed pattern so HttpOnly auth stays consistent
// with the rest of the API.
export async function uploadEmployeeFile(empId, kind, file) {
  const fd = new FormData();
  fd.append('kind', kind);
  fd.append('file', file);
  const res = await fetch(`/api/hr/employees/${empId}/files`, {
    method: 'POST', body: fd, credentials: 'include',
  });
  if (res.status === 401) {
    localStorage.removeItem('user');
    window.location.href = '/login';
    throw new Error('Session expired.');
  }
  if (!res.ok) { throw new Error(await extractError(res)); }
  return res.json();
}
export const getEmployeeFiles    = (empId)     => api.get(`/api/hr/employees/${empId}/files`);
export const deleteEmployeeFile  = (fileId)    => api.delete(`/api/hr/files/${fileId}`);
export const employeeFileURL     = (fileId)    => `/api/hr/files/${fileId}/download`;

// ── HR: payroll runs ───────────────────────────────────────────────────────
export const getPayrollRuns      = (params = {}) => api.get(`/api/hr/payroll/runs${_qs(params)}`);
export const getPayrollRun       = (id)          => api.get(`/api/hr/payroll/runs/${id}`);
export const createPayrollRun    = (d)           => api.post('/api/hr/payroll/runs', d);
export const updatePayrollLine   = (lineId, d)   => api.put(`/api/hr/payroll/lines/${lineId}`, d);
export const approvePayrollRun   = (id)          => api.post(`/api/hr/payroll/runs/${id}/approve`);
// `payout` says how the staff were paid and out of which account. Omitted,
// the server posts to cash, which is what this call always meant.
export const markPayrollRunPaid  = (id, payout = null) =>
  api.post(`/api/hr/payroll/runs/${id}/mark-paid`, payout || {});
export const cancelPayrollRun    = (id)          => api.post(`/api/hr/payroll/runs/${id}/cancel`);
// Pay ONE employee on an approved run; the rest can follow with the run.
export const payPayrollLine      = (lineId, payout = null) =>
  api.post(`/api/hr/payroll/lines/${lineId}/pay`, payout || {});

// ── HR: contracts ──────────────────────────────────────────────────────────
export const getContracts          = (params = {}) => api.get(`/api/hr/contracts/${_qs(params)}`);
// Salary advances --- money handed over before payday, recovered by the next run.
export const getAdvances           = (params = {}) => api.get(`/api/hr/advances${_qs(params)}`);
export const createAdvance         = (d)           => api.post('/api/hr/advances', d);
export const voidAdvance           = (id, d)       => api.patch(`/api/hr/advances/${id}/void`, d);
export const getContract           = (id)          => api.get(`/api/hr/contracts/${id}`);
export const createContract        = (d)           => api.post('/api/hr/contracts/', d);
export const updateContract        = (id, d)       => api.put(`/api/hr/contracts/${id}`, d);
export const setContractStatus     = (id, d)       => api.post(`/api/hr/contracts/${id}/status`, d);
export const archiveContract       = (id)          => api.patch(`/api/hr/contracts/${id}/archive`);
export const getContractPrintData  = (id)          => api.get(`/api/hr/contracts/${id}/print-data`);

// ── Recruitment ────────────────────────────────────────────────────────────
export const getRecruitmentSummary = ()          => api.get('/api/recruitment/summary');
export const getPositions          = (params = {}) => api.get(`/api/recruitment/positions${_qs(params)}`);
export const getPosition           = (id)          => api.get(`/api/recruitment/positions/${id}`);
export const createPosition        = (d)           => api.post('/api/recruitment/positions', d);
export const updatePosition        = (id, d)       => api.put(`/api/recruitment/positions/${id}`, d);
export const archivePosition       = (id)          => api.patch(`/api/recruitment/positions/${id}/archive`);

export const getApplicants         = (params = {}) => api.get(`/api/recruitment/applicants${_qs(params)}`);
export const getApplicant          = (id)          => api.get(`/api/recruitment/applicants/${id}`);
export const createApplicant       = (d)           => api.post('/api/recruitment/applicants', d);
export const updateApplicant       = (id, d)       => api.put(`/api/recruitment/applicants/${id}`, d);
export const changeApplicantStatus = (id, d)       => api.post(`/api/recruitment/applicants/${id}/status`, d);
export const archiveApplicant      = (id)          => api.patch(`/api/recruitment/applicants/${id}/archive`);
export const convertApplicant      = (id, d = {})  => api.post(`/api/recruitment/applicants/${id}/convert`, d);

export const scheduleInterview     = (appId, d)    => api.post(`/api/recruitment/applicants/${appId}/interviews`, d);
export const updateInterview       = (id, d)       => api.put(`/api/recruitment/interviews/${id}`, d);
export const deleteInterview       = (id)          => api.delete(`/api/recruitment/interviews/${id}`);

// Applicant file upload — multipart, parallel to uploadEmployeeFile.
export async function uploadApplicantFile(appId, kind, file) {
  const fd = new FormData();
  fd.append('kind', kind);
  fd.append('file', file);
  const res = await fetch(`/api/recruitment/applicants/${appId}/files`, {
    method: 'POST', body: fd, credentials: 'include',
  });
  if (res.status === 401) {
    localStorage.removeItem('user');
    window.location.href = '/login';
    throw new Error('Session expired.');
  }
  if (!res.ok) { throw new Error(await extractError(res)); }
  return res.json();
}
export const getApplicantFiles    = (appId)   => api.get(`/api/recruitment/applicants/${appId}/files`);
export const deleteApplicantFile  = (fileId)  => api.delete(`/api/recruitment/files/${fileId}`);
export const applicantFileURL     = (fileId)  => `/api/recruitment/files/${fileId}/download`;

// Pre-employment offer letters / draft contracts attached to an applicant.
// Distinct from hr/contracts (which require an employee record).
export const getApplicantOffers   = (appId)        => api.get(`/api/recruitment/applicants/${appId}/offers`);
export const createApplicantOffer = (appId, d)     => api.post(`/api/recruitment/applicants/${appId}/offers`, d);
export const updateOffer          = (offerId, d)   => api.put(`/api/recruitment/offers/${offerId}`, d);
export const changeOfferStatus    = (offerId, d)   => api.post(`/api/recruitment/offers/${offerId}/status`, d);
export const archiveOffer         = (offerId)      => api.patch(`/api/recruitment/offers/${offerId}/archive`);
export const getOfferPrintData    = (offerId)      => api.get(`/api/recruitment/offers/${offerId}/print-data`);

// ── HR Activities ───────────────────────────────────────────────────────────
// Personal HR queue — calls, meetings, interviews, emails, notes — with
// time-deferred reminder notifications. Scoped per user on the backend.
export const getHRActivities          = (params = {}, s) => api.get(`/api/hr-activities${_qs(params)}`, s);
export const getHRActivity            = (id)             => api.get(`/api/hr-activities/${id}`);
export const getHRActivitiesSummary   = ()               => api.get('/api/hr-activities/summary');
export const createHRActivity         = (d)              => api.post('/api/hr-activities', d);
export const updateHRActivity         = (id, d)          => api.put(`/api/hr-activities/${id}`, d);
export const completeHRActivity       = (id, d = {})     => api.patch(`/api/hr-activities/${id}/complete`, d);
export const archiveHRActivity        = (id)             => api.patch(`/api/hr-activities/${id}/archive`);
export const getHRActivityApplicants  = ()               => api.get('/api/hr-activities/dropdown/applicants');
export const getHRActivityEmployees   = ()               => api.get('/api/hr-activities/dropdown/employees');

// Point of Sale
export const getPosSession     = (s)          => api.get('/api/pos/session/current', s);
export const openPosSession    = (d)          => api.post('/api/pos/session/open', d);
export const closePosSession   = (d)          => api.post('/api/pos/session/close', d);
export const getPosSessions    = (params = {}) => api.get(`/api/pos/sessions${_qs(params)}`);
export const posCheckout       = (d)          => api.post('/api/pos/checkout', d);

// Goods a customer has paid for and not yet received. Not under /api/pos: the
// same promise can be made from an invoice, and collecting one is not a
// register event — it happens on another day, often by somebody else.
export const getCommitments    = (params = {}) => api.get(`/api/commitments/${_qs(params)}`);
export const getCommitmentCount = ()          => api.get('/api/commitments/count');
export const deliverCommitment = (id, d = {}) => api.post(`/api/commitments/${id}/deliver`, d);
export const cancelCommitment  = (id, d = {}) => api.post(`/api/commitments/${id}/cancel`, d);
export const allocateCommitments = (invId)    => api.post(`/api/commitments/allocate/${invId}`, {});
export const getPosSales       = (params = {}) => api.get(`/api/pos/sales${_qs(params)}`);
export const getPosSale        = (id)         => api.get(`/api/pos/sales/${id}`);
export const returnPosSale     = (id, reason) => api.post(`/api/pos/sales/${id}/return`, { reason });
// Correcting a completed sale: the same body a checkout takes, plus the
// reason. The server unwinds the original and rings this one in its place.
export const amendPosSale      = (id, d)      => api.post(`/api/pos/sales/${id}/amend`, d);
export const getPosProducts    = (search, s)  => api.get(`/api/pos/products${_qs(search ? { search } : {})}`, s);
export const getPosCashDrawers = ()            => api.get('/api/pos/cash-drawers');

// Cash & Daily Reconciliation
// Bank accounts — where money settled by transfer, cheque or card actually
// sits. Each carries its own code in the chart, so a balance can be held
// against the statement the bank sends.
export const getBankAccounts    = (params = {}) => api.get(`/api/banks/${_qs(params)}`);
export const createBankAccount  = (d)     => api.post('/api/banks/', d);
export const updateBankAccount  = (id, d) => api.put(`/api/banks/${id}`, d);
export const archiveBankAccount = (id)    => api.patch(`/api/banks/${id}/archive`);
export const unarchiveBankAccount = (id)  => api.patch(`/api/banks/${id}/unarchive`);
export const getCashDrawers          = ()           => api.get('/api/cash/drawers');
export const createCashDrawer        = (d)          => api.post('/api/cash/drawers', d);
export const updateCashDrawer        = (id, d)      => api.put(`/api/cash/drawers/${id}`, d);
export const getCashSummary          = (date)       => api.get(`/api/cash/summary${_qs(date ? { date } : {})}`);
export const getCashReconciliations  = (params = {}) => api.get(`/api/cash/reconciliations${_qs(params)}`);
export const getCashReconciliation   = (id)         => api.get(`/api/cash/reconciliations/${id}`);
export const openCashReconciliation  = (d)          => api.post('/api/cash/reconciliations', d);
export const addCashMovement         = (id, d)      => api.post(`/api/cash/reconciliations/${id}/movements`, d);
export const deleteCashMovement      = (id, mid)    => api.delete(`/api/cash/reconciliations/${id}/movements/${mid}`);
export const closeCashReconciliation = (id, d)      => api.post(`/api/cash/reconciliations/${id}/close`, d);
export const reopenCashReconciliation = (id)        => api.post(`/api/cash/reconciliations/${id}/reopen`);

// Manufacturing — versioned BOMs & production-order lifecycle
export const getBoms                  = ()          => api.get('/api/manufacturing/boms');
export const getBom                   = (id)        => api.get(`/api/manufacturing/boms/${id}`);
export const getBomVersions            = (id)        => api.get(`/api/manufacturing/boms/${id}/versions`);
export const createBom                = (d)         => api.post('/api/manufacturing/boms', d);
export const updateBom                = (id, d)     => api.put(`/api/manufacturing/boms/${id}`, d);
export const createBomVersion          = (id, d)     => api.post(`/api/manufacturing/boms/${id}/new-version`, d);
export const archiveBom                = (id)       => api.patch(`/api/manufacturing/boms/${id}/archive`);
export const getProductionOrders       = (params = {}) => api.get(`/api/manufacturing/orders${_qs(params)}`);
export const getProductionOrder        = (id)       => api.get(`/api/manufacturing/orders/${id}`);
export const createProductionOrder     = (d)        => api.post('/api/manufacturing/orders', d);
export const updateProductionOrder     = (id, d)    => api.put(`/api/manufacturing/orders/${id}`, d);
export const confirmProductionOrder    = (id)       => api.post(`/api/manufacturing/orders/${id}/confirm`);
export const startProductionOrder      = (id)       => api.post(`/api/manufacturing/orders/${id}/start`);
export const completeProductionOrder   = (id, d = {}) => api.post(`/api/manufacturing/orders/${id}/complete`, d);
export const cancelProductionOrder     = (id, reason) => api.post(`/api/manufacturing/orders/${id}/cancel`, { reason });
export const archiveProductionOrder    = (id)       => api.patch(`/api/manufacturing/orders/${id}/archive`);
export const getManufacturingProducts  = (params = {}) => api.get(`/api/manufacturing/products${_qs(params)}`);
export const getManufacturingSummary   = ()         => api.get('/api/manufacturing/summary');
export const getManufacturingAnalytics = (params = {}) => api.get(`/api/manufacturing/analytics${_qs(params)}`);
// Manufacturing resources — reusable per-hour cost rates (Labor, Electricity, CNC, …)
export const getResources    = (params = {}) => api.get(`/api/manufacturing/resources${_qs(params)}`);
export const createResource  = (d)     => api.post('/api/manufacturing/resources', d);
export const updateResource  = (id, d) => api.put(`/api/manufacturing/resources/${id}`, d);
export const archiveResource = (id)    => api.patch(`/api/manufacturing/resources/${id}/archive`);
// Quality control — quarantine inspections (release / reject / rework)
export const getQCInspections  = (params = {}) => api.get(`/api/manufacturing/qc${_qs(params)}`);
export const getQCInspection   = (id)    => api.get(`/api/manufacturing/qc/${id}`);
export const resolveQC         = (id, d) => api.post(`/api/manufacturing/qc/${id}/resolve`, d);

// Fixed Assets
export const getAssets          = (params = {}, s) => api.get(`/api/assets${_qs(params)}`, s);
export const getAsset           = (id)       => api.get(`/api/assets/${id}`);
export const getAssetsSummary   = (s)        => api.get('/api/assets/summary', s);
export const createAsset        = (d)        => api.post('/api/assets', d);
export const updateAsset        = (id, d)    => api.put(`/api/assets/${id}`, d);
export const depreciateAsset    = (id, d = {}) => api.post(`/api/assets/${id}/depreciate`, d);
export const runDepreciation    = (d = {})   => api.post('/api/assets/depreciation/run', d);
export const disposeAsset       = (id, d)    => api.post(`/api/assets/${id}/dispose`, d);
export const archiveAsset       = (id)       => api.patch(`/api/assets/${id}/archive`);

// Recurring Expenses
export const getRecurringExpenses   = (params = {}, s) => api.get(`/api/recurring-expenses${_qs(params)}`, s);
export const getRecurringExpense    = (id)    => api.get(`/api/recurring-expenses/${id}`);
export const createRecurringExpense = (d)     => api.post('/api/recurring-expenses', d);
export const updateRecurringExpense = (id, d) => api.put(`/api/recurring-expenses/${id}`, d);
export const toggleRecurringExpense = (id)    => api.patch(`/api/recurring-expenses/${id}/toggle`);
export const runRecurringExpense    = (id)    => api.post(`/api/recurring-expenses/${id}/run`);
export const runDueRecurringExpenses = ()     => api.post('/api/recurring-expenses/run-due');
// Archiving files a CANCELLED document away; the server refuses one that has
// not been voided, so the archive only ever holds things that no longer count.
export const archiveExpense   = (id) => api.patch(`/api/finance/expenses/${id}/archive`);
export const unarchiveExpense = (id) => api.patch(`/api/finance/expenses/${id}/unarchive`);
export const archiveRecurringExpense = (id)   => api.patch(`/api/recurring-expenses/${id}/archive`);
export const unarchiveRecurringExpense = (id) => api.patch(`/api/recurring-expenses/${id}/unarchive`);

// ── Attachments (generic — files on any business entity) ─────────────────────
// One set of helpers backs every module. `entityType` is one of the keys in the
// backend ENTITY_REGISTRY (invoices, purchases, projects, expenses, assets,
// suppliers, clients, quotations, inventory).
export const getAttachments   = (entityType, entityId) =>
  api.get(`/api/attachments/${entityType}/${entityId}`);
export const deleteAttachment = (attachmentId) =>
  api.delete(`/api/attachments/file/${attachmentId}`);
export const attachmentURL    = (attachmentId, download = false) =>
  `/api/attachments/file/${attachmentId}${download ? '?download=true' : ''}`;
// Multipart upload — mirrors uploadEmployeeFile (cookie-credentialed, not JSON).
export async function uploadAttachment(entityType, entityId, file) {
  const fd = new FormData();
  fd.append('file', file);
  const res = await fetch(`/api/attachments/${entityType}/${entityId}`, {
    method: 'POST', body: fd, credentials: 'include',
  });
  if (res.status === 401) {
    localStorage.removeItem('user');
    window.location.href = '/login';
    throw new Error('Session expired.');
  }
  if (!res.ok) { throw new Error(await extractError(res)); }
  return res.json();
}

// ── Accounting (double-entry: Chart of Accounts, Journal, Ledger, statements) ─
export const getAccounts          = (params = {}) => api.get(`/api/accounting/accounts${_qs(params)}`);
// Which chart of accounts this tenant keeps its books on, and moving it.
export const getChartStatus       = ()      => api.get('/api/accounting/chart');
// What removing the retired chart would take away, and what it cannot.
export const getChartPurgePreview = () =>
  api.get('/api/accounting/chart/purge/preview');
export const postChartPurge       = () =>
  api.post('/api/accounting/chart/purge', {});
export const installLebaneseChart = (d = {}) => api.post('/api/accounting/chart/lebanon/install', d);
// Carrying the balances of the chart being left onto the one in use.
export const getChartCutoverPreview = (params = {}) =>
  api.get(`/api/accounting/chart/cutover/preview${_qs(params)}`);
export const postChartCutover     = (d = {}) => api.post('/api/accounting/chart/cutover', d);
export const createAccount        = (d)      => api.post('/api/accounting/accounts', d);
export const updateAccount        = (id, d)  => api.put(`/api/accounting/accounts/${id}`, d);
export const deleteAccount        = (id)     => api.delete(`/api/accounting/accounts/${id}`);
export const getJournalEntries    = (params = {}) => api.get(`/api/accounting/journal-entries${_qs(params)}`);
export const getJournalEntry      = (id)     => api.get(`/api/accounting/journal-entries/${id}`);
export const createJournalEntry   = (d)      => api.post('/api/accounting/journal-entries', d);
export const reverseJournalEntry  = (id)     => api.post(`/api/accounting/journal-entries/${id}/reverse`);
// A wrong account, corrected by a new linked entry --- the posted line is never edited.
export const reclassifyJournalEntry = (id, d) => api.post(`/api/accounting/journal-entries/${id}/reclassify`, d);
// Every posting one document produced — the other direction from the journal.
export const getDocumentPostings  = (doc, id) => api.get(`/api/accounting/for/${doc}/${id}`);
// Mark foreign cash to the closing rate and book the difference (IAS 21).
export const postFxRevaluation    = (d)      => api.post('/api/accounting/fx-revaluation', d);
// Every currency difference in the books, and the accountant's sign-off.
export const getFxDifferences     = (params = {}) =>
  api.get(`/api/accounting/fx-differences${_qs(params)}`);
export const reconcileFxDifference = (kind, id, d) =>
  api.post(`/api/accounting/fx-differences/${kind}/${id}/reconcile`, d);
export const getGeneralLedger     = (params = {}) => api.get(`/api/accounting/general-ledger${_qs(params)}`);
export const getTrialBalance      = (params = {}) => api.get(`/api/accounting/trial-balance${_qs(params)}`);
export const getBalanceSheet      = (params = {}) => api.get(`/api/accounting/balance-sheet${_qs(params)}`);
export const getIncomeStatement   = (params = {}) => api.get(`/api/accounting/income-statement${_qs(params)}`);
export const getCashFlow          = (params = {}) => api.get(`/api/accounting/cash-flow${_qs(params)}`);
export const getAccountingSummary = (params = {}) => api.get(`/api/accounting/summary${_qs(params)}`);
// Financial-year closing
export const getFiscalYears   = ()     => api.get('/api/accounting/fiscal-years');
export const closeFiscalYear  = (year) => api.post(`/api/accounting/fiscal-years/${year}/close`);
export const reopenFiscalYear = (year) => api.post(`/api/accounting/fiscal-years/${year}/reopen`);

// Announcements — internal top-down communication
export const getAnnouncements           = (s)            => api.get('/api/announcements/', s);
export const getAnnouncementsSent       = ()             => api.get('/api/announcements/sent');
export const getAnnouncementsUnread     = (s)            => api.get('/api/announcements/unread-count', s);
export const getAnnouncement            = (id)           => api.get(`/api/announcements/${id}`);
export const createAnnouncement         = (d)            => api.post('/api/announcements/', d);
export const archiveAnnouncement        = (id)           => api.delete(`/api/announcements/${id}`);
export const acknowledgeAnnouncement    = (id)           => api.post(`/api/announcements/${id}/acknowledge`);
export const getAnnouncementComments    = (id)           => api.get(`/api/announcements/${id}/comments`);
export const postAnnouncementComment    = (id, body)     => api.post(`/api/announcements/${id}/comments`, { body });
export const deleteAnnouncementComment  = (id, cid)      => api.delete(`/api/announcements/${id}/comments/${cid}`);
export const getAnnouncementAudience    = (id)           => api.get(`/api/announcements/${id}/audience`);
export const getAnnouncementRolesMeta   = ()             => api.get('/api/announcements/meta/roles');
export const getAnnouncementUsersMeta   = ()             => api.get('/api/announcements/meta/users');

// Warehouses — multi-location stock
export const getWarehouses            = (params = {})  => api.get(`/api/warehouses/${_qs(params)}`);
export const getMyWarehouses          = ()             => api.get('/api/warehouses/me/accessible');
export const getBranchContext         = ()             => api.get('/api/warehouses/me/branch-context');
export const getWarehouse             = (id)           => api.get(`/api/warehouses/${id}`);
export const createWarehouse          = (d)            => api.post('/api/warehouses/', d);
export const updateWarehouse          = (id, d)        => api.put(`/api/warehouses/${id}`, d);
export const setDefaultWarehouse      = (id)           => api.post(`/api/warehouses/${id}/set-default`);
export const archiveWarehouse         = (id)           => api.patch(`/api/warehouses/${id}/archive`);
export const unarchiveWarehouse       = (id)           => api.patch(`/api/warehouses/${id}/unarchive`);
export const getWarehouseAccess       = (id)           => api.get(`/api/warehouses/${id}/access`);
export const grantWarehouseAccess     = (id, userId)   => api.post(`/api/warehouses/${id}/access`, { user_id: userId });
export const revokeWarehouseAccess    = (id, userId)   => api.delete(`/api/warehouses/${id}/access/${userId}`);
export const getWarehouseStock        = (id)           => api.get(`/api/warehouses/${id}/stock`);
// Stock transfers
export const getStockTransfers        = (params = {})  => api.get(`/api/warehouses/transfers/${_qs(params)}`);
export const getStockTransfer         = (id)           => api.get(`/api/warehouses/transfers/${id}`);
export const createStockTransfer      = (d)            => api.post('/api/warehouses/transfers/', d);
export const dispatchStockTransfer    = (id)           => api.post(`/api/warehouses/transfers/${id}/dispatch`);
export const receiveStockTransfer     = (id, d = {})   => api.post(`/api/warehouses/transfers/${id}/receive`, d);
export const cancelStockTransfer      = (id, reason)   => api.post(`/api/warehouses/transfers/${id}/cancel`, { reason });

// Support — file a problem report to the vendor's Control Center inbox.
export const reportProblem = (body) => api.post('/api/support/report', body);

// Communications — send an invoice or quotation to the client, and read back
// what was sent. The share link is minted server-side per send; the browser
// never constructs one.
// Price draft lines against live promotions without saving. The server owns
// the rule; re-deriving it in the form would drift and quote prices the
// invoice does not honour.
export const promoPreview  = (lines) => api.post('/api/promotions/preview', { lines });
export const commsStatus   = () => api.get('/api/communications/status');
export const commsSend     = (body) => api.post('/api/communications/send', body);
export const commsLog      = (entity_type, entity_id) =>
  api.get(`/api/communications/log?entity_type=${encodeURIComponent(entity_type)}`
          + `&entity_id=${encodeURIComponent(entity_id)}`);
export const commsHistory  = ({ channel, status, q } = {}) => {
  const p = new URLSearchParams();
  if (channel) p.set('channel', channel);
  if (status)  p.set('status', status);
  if (q)       p.set('q', q);
  const qs = p.toString();
  return api.get(`/api/communications/history${qs ? `?${qs}` : ''}`);
};
export const commsRevoke   = (shareId) =>
  api.post(`/api/communications/shares/${shareId}/revoke`);

// Service — customer equipment and the maintenance/repair jobs done on it.
export const getServiceEquipment    = (params = {}, s) => api.get(`/api/service/equipment${_qs(params)}`, s);
export const getServiceEquipmentOne = (id)      => api.get(`/api/service/equipment/${id}`);
export const createServiceEquipment = (d)       => api.post('/api/service/equipment', d);
export const updateServiceEquipment = (id, d)   => api.put(`/api/service/equipment/${id}`, d);
export const archiveServiceEquipment   = (id)   => api.patch(`/api/service/equipment/${id}/archive`);
export const unarchiveServiceEquipment = (id)   => api.patch(`/api/service/equipment/${id}/unarchive`);

// The people a job can be assigned to. Deliberately not the HR employee list:
// that needs `hr.view`, which a dispatcher has no business holding, and it
// returns salary. This one is a name and a job title.
export const getServiceTechnicians = () => api.get('/api/service/technicians');
export const getServiceJobs   = (params = {}, s) => api.get(`/api/service/jobs${_qs(params)}`, s);
export const getServiceJob    = (id)        => api.get(`/api/service/jobs/${id}`);
export const createServiceJob = (d)         => api.post('/api/service/jobs', d);
export const updateServiceJob = (id, d)     => api.put(`/api/service/jobs/${id}`, d);
// One endpoint per transition, mirroring the backend: a single "set status"
// call would let the UI walk a job to Completed and skip the parts consumption
// that Completed performs.
// `schedule` and `start` are gone with the statuses they set: a job is Open
// from the call until the sheet comes back, and the date and technician are
// ordinary fields on it. `complete` keeps its path — it is the ledger event,
// whatever the button above it says.
export const completeServiceJob = (id)      => api.post(`/api/service/jobs/${id}/complete`);
export const reopenServiceJob   = (id)      => api.post(`/api/service/jobs/${id}/reopen`);
export const cancelServiceJob   = (id, d)   => api.post(`/api/service/jobs/${id}/cancel`, d);
export const invoiceServiceJob  = (id)      => api.post(`/api/service/jobs/${id}/invoice`);
export const archiveServiceJob   = (id)     => api.patch(`/api/service/jobs/${id}/archive`);
export const unarchiveServiceJob = (id)     => api.patch(`/api/service/jobs/${id}/unarchive`);
export const getServiceJobsReport = (params = {}) => api.get(`/api/reports/service-jobs${_qs(params)}`);
