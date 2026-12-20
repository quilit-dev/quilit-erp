// An invoice's issue date can be set when it is raised and changed on edit.
// The server moves the ledger with it; the form's job is to send a date only
// when the operator actually changed it, so saving an untouched form never
// re-dates anything.
import { describe, test, expect } from 'vitest';
import invoicesSrc from '../pages/Invoices.jsx?raw';
import en from '../locales/en.js';
import ar from '../locales/ar.js';

describe('the invoice date', () => {
  test('a new invoice opens on today, in the operator\'s own calendar', () => {
    expect(invoicesSrc).toContain('setForm({ ...EMPTY_FORM, invoice_date: today }); setOpenedDate(today);');
    expect(invoicesSrc).toContain('d.getFullYear()');
  });

  test('an edit loads the stored date', () => {
    expect(invoicesSrc).toContain("invoice_date: String(full.created_at || '').slice(0, 10),");
    expect(invoicesSrc).toContain("setOpenedDate(String(full.created_at || '').slice(0, 10));");
  });

  test('only a changed date is sent', () => {
    expect(invoicesSrc).toContain(
      'if (form.invoice_date && form.invoice_date !== openedDate) payload.invoice_date = form.invoice_date;');
  });

  test('the field refuses the future and warns before a move', () => {
    expect(invoicesSrc).toContain('max={todayLocal()}');
    expect(invoicesSrc).toContain("t('invoices.invoiceDateMoves', { date: form.invoice_date })");
  });

  test('every string exists in both languages', () => {
    for (const k of ['invoiceDateLabel', 'invoiceDateMoves']) {
      expect(en.invoices[k], k).toBeTruthy();
      expect(ar.invoices[k], k).toBeTruthy();
      expect(ar.invoices[k]).not.toBe(en.invoices[k]);
    }
    expect(en.invoices.invoiceDateMoves).toContain('{{date}}');
    expect(ar.invoices.invoiceDateMoves).toContain('{{date}}');
  });
});
