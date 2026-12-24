// What this customer has paid, as they paid it.
//
// The ledger stores a payment as one row per invoice it settled, because that
// is what keeps every balance and statement working. Nobody remembers paying
// that way: they handed over one sum. This lists the sums, each with the
// invoices it reached, and lets the slip be printed again — the number is
// issued once by the server, so a reprint is the same receipt on fresh paper
// rather than a second claim on the same money.
//
// A payment recorded wrongly (2,200 typed for 2,000) is voided whole: the
// server takes every slice off its invoice with its ledger reversal and keeps
// the payment here, marked voided, so the history still says what happened.
import { useState, useEffect } from 'react';
import { listCustomerPayments, issuePaymentVoucher, voidCustomerPayment } from '../../api/client';
import { printPaymentVoucher } from '../../utils/receiptVoucher';
import { LoadingSpinner, ErrorAlert, EmptyState, Modal, fmt, fmtDate, toast } from '../../components/shared';
import { useLocale } from '../../hooks/useLocale.jsx';
import { usePermissions } from '../../hooks/usePermissions';

export default function PaymentsTab({ clientId, onChanged }) {
  const { t, tEnumValue } = useLocale();
  const { can } = usePermissions();
  const [rows, setRows] = useState(null);
  const [error, setError] = useState(null);
  const [busyId, setBusyId] = useState(null);
  const [voiding, setVoiding] = useState(null);     // the payment being voided
  const [reason, setReason] = useState('');
  const [saving, setSaving] = useState(false);
  const [reloadKey, setReloadKey] = useState(0);

  useEffect(() => {
    let alive = true;
    listCustomerPayments(clientId)
      .then(d => { if (alive) setRows(d); })
      .catch(e => { if (alive) setError(e.message); });
    return () => { alive = false; };
  }, [clientId, reloadKey]);

  async function confirmVoid() {
    if (!reason.trim()) return;
    setSaving(true);
    try {
      await voidCustomerPayment(voiding.id, reason.trim());
      toast(t('clients.paymentVoided'));
      setVoiding(null); setReason('');
      setReloadKey(k => k + 1);
      onChanged?.();
    } catch (err) {
      toast(err.message, 'red');
    } finally {
      setSaving(false);
    }
  }

  async function print(id) {
    setBusyId(id);
    try {
      const voucher = await issuePaymentVoucher(id);
      await printPaymentVoucher(voucher);
      // The number is allocated on first print; show it from then on.
      setRows(rs => rs.map(r => r.id === id
        ? { ...r, voucher_number: voucher.number } : r));
    } catch (err) {
      toast(err.message, 'red');
    } finally {
      setBusyId(null);
    }
  }

  if (error) return <ErrorAlert message={error} />;
  if (!rows) return <LoadingSpinner />;
  if (!rows.length) return <EmptyState message={t('clients.noPayments')} />;

  return (
    <div className="card">
      <div className="card-header">
        <span className="card-title">{t('clients.paymentsReceived')}</span>
      </div>
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th>{t('clients.movementDate')}</th>
              <th>{t('invoices.methodLabel')}</th>
              <th>{t('clients.appliedTo')}</th>
              <th style={{ textAlign: 'right' }}>{t('common.total')}</th>
              <th>{t('invoices.receiptVoucher')}</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {rows.map(p => (
              <tr key={p.id} style={p.voided_at ? { opacity: 0.6 } : undefined}>
                <td>
                  {fmtDate(p.created_at)}
                  {p.voided_at && (
                    <div style={{ marginTop: 3 }} title={p.void_reason || ''}>
                      <span className="badge badge-red">{t('clients.voidedBadge')}</span>
                    </div>
                  )}
                </td>
                <td>
                  {tEnumValue(p.method || '—')}
                  {/* What they actually handed over, when that was not the
                      company currency. */}
                  {p.currency && p.currency !== 'USD' && (
                    <div style={{ fontSize: 11, color: 'var(--text-3)', marginTop: 2 }}>
                      {p.currency} {Number(p.paid_amount || 0).toLocaleString()}
                    </div>
                  )}
                </td>
                <td>
                  <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                    {(p.allocated || []).map(a => (
                      <span key={a.invoice_id} className="badge badge-gray"
                        style={{ fontWeight: 500 }}>
                        {a.invoice_number} {fmt(a.applied)}
                      </span>
                    ))}
                  </div>
                </td>
                <td style={{ textAlign: 'right', fontWeight: 600,
                             textDecoration: p.voided_at ? 'line-through' : undefined }}>
                  {fmt(p.amount)}
                </td>
                <td>
                  {/* A voided payment gets no new receipt; one already
                      printed can be reprinted, stamped VOIDED. */}
                  {(!p.voided_at || p.voucher_number) && (
                    <button className="btn btn-sm btn-secondary"
                      onClick={() => print(p.id)} disabled={busyId === p.id}>
                      {busyId === p.id ? t('common.saving')
                        : p.voucher_number || t('invoices.printReceipt')}
                    </button>
                  )}
                </td>
                <td>
                  {!p.voided_at && can('invoices', 'delete') && (
                    <button className="btn btn-sm btn-danger"
                      onClick={() => { setVoiding(p); setReason(''); }}>
                      {t('clients.voidPayment')}
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {voiding && (
        <Modal title={t('clients.voidPaymentTitle')}
          onClose={() => { if (!saving) { setVoiding(null); setReason(''); } }}>
          <div className="modal-body">
            <div className="alert alert-red" style={{ marginBottom: 16 }}>
              {t('clients.voidPaymentWarning', { amount: fmt(voiding.amount) })}
            </div>
            <div className="form-group">
              <label className="form-label">{t('clients.voidPaymentReason')}</label>
              <input className="form-control" required autoFocus value={reason}
                placeholder={t('clients.voidPaymentReasonHint')}
                onChange={e => setReason(e.target.value)} />
            </div>
          </div>
          <div className="modal-footer">
            <button className="btn btn-secondary" disabled={saving}
              onClick={() => { setVoiding(null); setReason(''); }}>
              {t('common.cancel')}
            </button>
            <button className="btn btn-danger" onClick={confirmVoid}
              disabled={saving || !reason.trim()}>
              {saving ? t('invoices.voiding') : t('clients.voidPaymentBtn')}
            </button>
          </div>
        </Modal>
      )}
    </div>
  );
}
