// A customer payment recorded wrongly is voided whole from the Payments tab.
import { describe, test, expect } from 'vitest';
import tabSrc from '../pages/clients/PaymentsTab.jsx?raw';
import detailSrc from '../pages/ClientDetail.jsx?raw';
import apiSrc from '../api/client.js?raw';
import voucherSrc from '../utils/receiptVoucher.js?raw';
import en from '../locales/en.js';
import ar from '../locales/ar.js';

describe('voiding a customer payment', () => {
  test('the API call sends the reason', () => {
    expect(apiSrc).toContain(
      "export const voidCustomerPayment  = (id, reason) => api.post(`/api/clients/payments/${id}/void`, { reason });");
  });

  test('the button needs the delete permission and is gone once voided', () => {
    expect(tabSrc).toContain("{!p.voided_at && can('invoices', 'delete') && (");
  });

  test('a reason is required before it can be confirmed', () => {
    expect(tabSrc).toContain('disabled={saving || !reason.trim()}');
    expect(tabSrc).toContain('if (!reason.trim()) return;');
  });

  test('a voided payment is marked, and only an already-printed receipt can be reprinted', () => {
    expect(tabSrc).toContain("t('clients.voidedBadge')");
    expect(tabSrc).toContain('{(!p.voided_at || p.voucher_number) && (');
    expect(voucherSrc).toContain('payment.voided_at ? `<div class="rv-void">VOIDED');
  });

  test('the customer page refreshes its balances afterwards', () => {
    expect(tabSrc).toContain('onChanged?.();');
    expect(detailSrc).toMatch(/<PaymentsTab clientId=\{id\}\s+onChanged=/);
  });

  test('every string exists in both languages', () => {
    for (const k of ['voidPayment', 'voidPaymentTitle', 'voidPaymentWarning', 'voidPaymentReason',
                     'voidPaymentReasonHint', 'voidPaymentBtn', 'paymentVoided', 'voidedBadge']) {
      expect(en.clients[k], k).toBeTruthy();
      expect(ar.clients[k], k).toBeTruthy();
      expect(ar.clients[k]).not.toBe(en.clients[k]);
    }
    expect(en.clients.voidPaymentWarning).toContain('{{amount}}');
    expect(ar.clients.voidPaymentWarning).toContain('{{amount}}');
  });
});
