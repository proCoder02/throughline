// Pay-me links on the web (server: pay/requests.py). The user asks someone
// for money with a link; on the other person's phone it opens their UPI app
// with the amount filled in. Money goes bank to bank; Throughline only makes
// the link and remembers whether it was opened and paid.
// Hidden entirely on a server without /pay/requests, so it can't break Home.
import { useCallback, useEffect, useState } from 'react';
import { apiJson, post } from '../api.js';
import { showToast } from '../lib/notify.js';
import '../styles/pay.css';

const inr = (n) => '₹' + Number(n).toLocaleString('en-IN', { maximumFractionDigits: 2 });
const day = (iso) => new Date(iso).toLocaleDateString('en-IN', { day: 'numeric', month: 'short' });
const waHref = (text) => `https://wa.me/?text=${encodeURIComponent(text)}`;

async function copy(text, what = 'Link') {
  try {
    await navigator.clipboard.writeText(text);
    showToast(`${what} copied`, 'success');
  } catch {
    showToast("Couldn't copy. Select the link and copy it.", 'error');
  }
}

function ShareButtons({ req }) {
  const canShare = typeof navigator !== 'undefined' && !!navigator.share;
  return (
    <>
      {canShare && (
        <button type="button" className="pay-btn primary" onClick={() => navigator.share({ text: req.share_text }).catch(() => {})}>
          Share
        </button>
      )}
      <a className={'pay-btn' + (canShare ? '' : ' primary')} href={waHref(req.share_text)} target="_blank" rel="noopener noreferrer">WhatsApp</a>
      <button type="button" className="pay-btn" onClick={() => copy(req.share_text, 'Message and link')}>Copy</button>
    </>
  );
}

export default function PayAskCard({ compact = false }) {
  const [ready, setReady] = useState(false);
  const [requests, setRequests] = useState([]);
  const [me, setMe] = useState(null);
  const [open, setOpen] = useState(false);
  const [editMe, setEditMe] = useState(false);
  const [form, setForm] = useState({ amount: '', note: '', to_name: '', vpa: '', name: '' });
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [made, setMade] = useState(null);
  const [confirming, setConfirming] = useState(null); // request id awaiting "Withdraw?"

  const load = useCallback(async () => {
    try {
      const [r, m] = await Promise.all([apiJson('/pay/requests'), apiJson('/pay/me')]);
      setRequests(r.requests || []);
      setMe(m);
      setForm((f) => ({ ...f, vpa: f.vpa || m.vpa || '', name: f.name || m.name || '' }));
      setReady(true);
    } catch {
      setReady(false); // older server or offline: show nothing
    }
  }, []);
  useEffect(() => { load(); }, [load]);

  if (!ready) return null;

  const needMe = !me?.vpa || editMe;
  const set = (k) => (e) => setForm((f) => ({ ...f, [k]: e.target.value }));
  const openReqs = requests.filter((r) => r.status === 'open');

  const submit = async (e) => {
    e.preventDefault();
    setError('');
    const amount = Number(form.amount);
    if (!(amount > 0)) { setError('Enter an amount above zero.'); return; }
    setSaving(true);
    try {
      if (needMe) {
        const m = await apiJson('/pay/me', { method: 'PUT', body: JSON.stringify({ vpa: form.vpa.trim(), name: form.name.trim() }) });
        setMe(m);
        setEditMe(false);
      }
      const req = await post('/pay/requests', { amount, note: form.note.trim() || null, to_name: form.to_name.trim() || null });
      setMade(req);
      setForm((f) => ({ ...f, amount: '', note: '', to_name: '' }));
      load();
    } catch (err) {
      if (err.data?.code === 'no_vpa') setEditMe(true);
      setError(err.message || "Couldn't make the link. Try again.");
    } finally {
      setSaving(false);
    }
  };

  const close = async (r, how) => {
    setRequests((list) => list.map((x) => (x.id === r.id ? { ...x, status: how === 'received' ? 'received' : 'cancelled' } : x)));
    try {
      await post(`/pay/requests/${r.id}/${how}`, {});
      showToast(how === 'received' ? 'Marked as paid.' : "Withdrawn. The link now says it's closed.", 'success');
    } catch (err) {
      showToast(err.message || "Couldn't update that.", 'error');
      load();
    }
  };

  return (
    <section className={'pay-card' + (compact ? ' compact' : '')} aria-labelledby="pay-ask-h">
      <div className="pay-head">
        <h2 id="pay-ask-h">Get paid</h2>
        <span className="pay-sub">Send a link that opens their UPI app with the amount filled in</span>
        {!open && (
          <button type="button" className="pay-btn primary pay-head-btn" onClick={() => { setOpen(true); setMade(null); }}>
            Ask for money
          </button>
        )}
      </div>

      {open && !made && (
        <form className="pay-form" onSubmit={submit}>
          {needMe ? (
            <div className="pay-form-row">
              <label htmlFor="pay-ask-vpa">Your UPI ID<input id="pay-ask-vpa" value={form.vpa} onChange={set('vpa')} placeholder="amit@okaxis" autoComplete="off" required /></label>
              <label htmlFor="pay-ask-name">Your name on the link<input id="pay-ask-name" value={form.name} onChange={set('name')} maxLength={60} required /></label>
            </div>
          ) : (
            <p className="pay-meta">Money goes to <b>{me.vpa}</b> ({me.name}). <button type="button" className="pay-link" onClick={() => setEditMe(true)}>Change</button></p>
          )}
          <div className="pay-form-row">
            <label htmlFor="pay-ask-amount">Amount (₹)<input id="pay-ask-amount" inputMode="decimal" value={form.amount} onChange={set('amount')} placeholder="500" required /></label>
            <label htmlFor="pay-ask-note">For<input id="pay-ask-note" value={form.note} onChange={set('note')} maxLength={80} placeholder="movie tickets" /></label>
            <label htmlFor="pay-ask-to">Who (optional)<input id="pay-ask-to" value={form.to_name} onChange={set('to_name')} maxLength={60} placeholder="Ravi" /></label>
          </div>
          {error && <p className="pay-error" role="alert">{error}</p>}
          <div className="pay-actions">
            <button type="submit" className="pay-btn primary" disabled={saving}>{saving ? 'Making link…' : 'Make link'}</button>
            <button type="button" className="pay-link" onClick={() => { setOpen(false); setError(''); }}>Cancel</button>
          </div>
        </form>
      )}

      {made && (
        <div className="pay-made">
          <p className="pay-title">Link ready. Send it to {made.to_name || 'them'}:</p>
          <p className="pay-share-text">{made.share_text}</p>
          <div className="pay-actions">
            <ShareButtons req={made} />
            <button type="button" className="pay-link" onClick={() => { setMade(null); setOpen(false); }}>Done</button>
          </div>
        </div>
      )}

      {openReqs.length > 0 && (
        <>
          <div className="pay-head"><h3>Waiting for</h3></div>
          <ul className="pay-list">
            {openReqs.map((r) => (
              <li key={r.id} className="pay-item">
                <div className="pay-main">
                  <div className="pay-title">{r.to_name || 'Someone'}{r.note ? ` · ${r.note}` : ''}</div>
                  <div className="pay-meta">
                    Sent {day(r.created_at)} · {r.opens > 0 ? `Opened ${r.opens === 1 ? 'once' : `${r.opens} times`}` : 'Not opened yet'}
                  </div>
                </div>
                <div className="pay-amount">{inr(r.amount)}</div>
                {confirming === r.id ? (
                  <div className="pay-actions pay-confirm" role="group" aria-label="Withdraw this request?">
                    <span className="pay-meta">Withdraw it? The link will say it's closed.</span>
                    <button type="button" className="pay-btn danger" onClick={() => { setConfirming(null); close(r, 'cancel'); }}>Withdraw</button>
                    <button type="button" className="pay-btn" onClick={() => setConfirming(null)}>Keep</button>
                  </div>
                ) : (
                  <div className="pay-actions">
                    <button type="button" className="pay-btn primary" onClick={() => close(r, 'received')}>I got paid</button>
                    <a className="pay-btn" href={waHref(r.share_text)} target="_blank" rel="noopener noreferrer">Remind on WhatsApp</a>
                    <button type="button" className="pay-link" onClick={() => copy(r.url)}>Copy link</button>
                    <button type="button" className="pay-link" onClick={() => setConfirming(r.id)}>Withdraw</button>
                  </div>
                )}
              </li>
            ))}
          </ul>
        </>
      )}
    </section>
  );
}
