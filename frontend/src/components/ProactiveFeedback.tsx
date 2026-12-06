import { useCallback, useEffect, useRef, useState } from 'react';
import './proactive-feedback.css';

const API = 'http://localhost:8000';
export interface ProactiveFeedback {
  event_id: string;
  status: 'pending' | 'accept' | 'reject' | 'ignore' | 'expired' | 'cancelled';
  feedback_source?: string;
  revision?: number;
  can_feedback?: boolean;
  effect?: { silent_until?: string | null; topic_paused_until?: string | null } | null;
}

export function notifyProactiveFeedback(data: ProactiveFeedback) {
  window.dispatchEvent(new CustomEvent('navi:proactive-feedback', { detail: data }));
}

function mergeFeedback(previous: ProactiveFeedback, next: ProactiveFeedback): ProactiveFeedback {
  // A slow heartbeat or GET may finish after a successful click. A terminal
  // event never goes back to pending just because network responses reorder.
  if (previous.event_id === next.event_id && (previous.revision ?? 0) > (next.revision ?? 0)) return previous;
  if (previous.event_id === next.event_id && previous.status !== 'pending' && next.status === 'pending'
    && (next.revision ?? 0) <= (previous.revision ?? 0)) return previous;
  return next;
}

async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch(`${API}/api/proactive${path}`, options);
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(typeof data.detail === 'string' ? data.detail : '暂时无法保存，请重试');
  }
  return response.json();
}

function useVisibleReceipt(eventId: string, pending: boolean) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!pending || !ref.current) return;
    let inView = false;
    let inFlight = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let controller: AbortController | undefined;
    const clear = () => { clearTimeout(timer); timer = undefined; };
    const observe = () => {
      clear();
      // Receipt needs dwell time, a foreground document and actual intersection.
      // Hidden tabs, scrollback and a received WebSocket packet don't count as seen.
      if (inFlight || !inView || document.visibilityState !== 'visible' || !document.hasFocus()) return;
      timer = setTimeout(() => {
        inFlight = true;
        controller = new AbortController();
        request<ProactiveFeedback>(`/events/${encodeURIComponent(eventId)}/seen`, { method: 'POST', signal: controller.signal })
          .then(notifyProactiveFeedback).catch(() => {})
          .finally(() => { inFlight = false; });
      }, 800);
    };
    const observer = new IntersectionObserver(([entry]) => {
      inView = entry.isIntersecting && entry.intersectionRatio >= 0.6;
      observe();
    }, { threshold: [0, 0.6, 1] });
    observer.observe(ref.current);
    const heartbeat = setInterval(observe, 30000);
    document.addEventListener('visibilitychange', observe);
    window.addEventListener('focus', observe);
    window.addEventListener('blur', clear);
    return () => {
      clear(); clearInterval(heartbeat); controller?.abort(); observer.disconnect();
      document.removeEventListener('visibilitychange', observe);
      window.removeEventListener('focus', observe);
      window.removeEventListener('blur', clear);
    };
  }, [eventId, pending]);
  return ref;
}

export function ProactiveFeedbackControls({ feedback }: { feedback: ProactiveFeedback }) {
  const [current, setCurrent] = useState(feedback);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [quietRequested, setQuietRequested] = useState(false);
  const submitting = useRef(false);
  const pending = current.status === 'pending';
  const canRespond = current.can_feedback ?? pending;
  const ref = useVisibleReceipt(feedback.event_id, pending);

  useEffect(() => { setCurrent(previous => mergeFeedback(previous, feedback)); }, [feedback]);
  useEffect(() => {
    const update = (event: Event) => {
      const data = (event as CustomEvent<ProactiveFeedback>).detail;
      if (data.event_id === feedback.event_id) setCurrent(previous => mergeFeedback(previous, data));
    };
    window.addEventListener('navi:proactive-feedback', update);
    return () => window.removeEventListener('navi:proactive-feedback', update);
  }, [feedback.event_id]);
  useEffect(() => {
    if (!canRespond) return;
    const controller = new AbortController();
    const timer = setInterval(() => {
      if (document.visibilityState === 'visible') {
        request<ProactiveFeedback>(`/events/${encodeURIComponent(feedback.event_id)}`, { signal: controller.signal })
          .then(data => setCurrent(previous => mergeFeedback(previous, data))).catch(() => {});
      }
    }, 30000);
    return () => { clearInterval(timer); controller.abort(); };
  }, [feedback.event_id, canRespond]);

  const submit = async (outcome: 'accept' | 'reject' | 'ignore', quiet = false) => {
    if (submitting.current) return;
    submitting.current = true;
    setBusy(true); setError('');
    try {
      // Quiet is a current request, independent of whether this event timed out
      // between rendering its button and clicking it.
      if (quiet) {
        await request('/quiet', { method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ duration_minutes: 120 }) });
        setQuietRequested(true);
      }
      const result = await request<ProactiveFeedback>(`/events/${encodeURIComponent(feedback.event_id)}/feedback`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ feedback: outcome, ...((quiet || quietRequested) ? { quiet_hours: 2 } : {}) }),
      });
      setCurrent(previous => mergeFeedback(previous, result));
      notifyProactiveFeedback(result);
      window.dispatchEvent(new Event('navi:quiet-changed'));
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : '暂时无法保存，请重试');
    } finally { submitting.current = false; setBusy(false); }
  };

  const description = quietRequested ? '已暂停主动对话，聊天仍可正常使用。'
    : current.status === 'accept' ? '记住了，这类提醒有帮助；先留一点空闲。'
    : current.status === 'reject' ? (current.effect?.silent_until ? '已暂停主动对话，聊天仍可正常使用。' : '好的，同类提醒先停一会儿。')
    : current.status === 'ignore' ? (current.feedback_source === 'timeout'
      ? '暂未回应，同类提醒先缓一缓。' : '已跳过，这类建议先缓一缓。')
    : current.status === 'expired' ? '这条提醒已过期，没有据此调整你的偏好。'
    : current.status === 'cancelled' ? '这条提醒已取消。' : '';

  return <div ref={ref} className="proactive-feedback" aria-label="这次提醒的反馈" aria-busy={busy}>
    {canRespond && !quietRequested ? <>
      <span className="proactive-feedback-label">{pending ? '这次提醒' : '还可以补充这次反馈'}</span>
      {!pending && <span role="status">{description}</span>}
      <div className="proactive-feedback-actions">
        <button disabled={busy} onClick={() => submit('accept')}>有帮助</button>
        <button disabled={busy} onClick={() => submit('reject')}>这次不用</button>
        <button disabled={busy} onClick={() => submit('ignore')}>先跳过</button>
        <button disabled={busy} onClick={() => submit('reject', true)}>安静 2 小时</button>
      </div>
      {busy && <span role="status">正在保存…</span>}
    </> : <span role="status">{description}</span>}
    {error && <span className="proactive-feedback-error" role="alert">{error}，可以再点一次。
      {quietRequested && canRespond && <button disabled={busy} onClick={() => submit('reject')}>重试记录反馈</button>}
    </span>}
  </div>;
}

interface QuietState { is_silent: boolean; silent_until: string | null }

export function ProactiveQuietControl() {
  const [state, setState] = useState<QuietState | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const refresh = useCallback(() => {
    fetch(`${API}/api/proactive/status`).then(r => {
      if (!r.ok) throw new Error();
      return r.json();
    }).then(data => { if (!data.gate) throw new Error(); setState(data.gate); setError(''); })
      .catch(() => setError('暂时无法读取主动对话状态'));
  }, []);
  useEffect(() => {
    refresh();
    window.addEventListener('navi:quiet-changed', refresh);
    const timer = setInterval(refresh, 30000);
    return () => { clearInterval(timer); window.removeEventListener('navi:quiet-changed', refresh); };
  }, [refresh]);
  const change = async () => {
    setBusy(true); setError('');
    try {
      setState(await request<QuietState>('/quiet', state?.is_silent ? { method: 'DELETE' } : {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ duration_minutes: 120 }),
      }));
    } catch (failure) { setError(failure instanceof Error ? failure.message : '保存失败，请重试'); }
    finally { setBusy(false); }
  };
  return <div className="proactive-quiet-control">
    <div><strong>主动对话</strong><span role="status">{state ? state.is_silent
      ? `安静到 ${state.silent_until ? new Date(state.silent_until).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' }) : '稍后'}`
      : '由你决定什么时候需要陪伴' : '正在读取状态…'}</span></div>
    <button disabled={busy || !state} onClick={change}>{busy ? '正在保存…' : state?.is_silent ? '恢复主动对话' : '安静 2 小时'}</button>
    {error && <span className="proactive-feedback-error" role="alert">{error} <button onClick={refresh}>重试</button></span>}
  </div>;
}
