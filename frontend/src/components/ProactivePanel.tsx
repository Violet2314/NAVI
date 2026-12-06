import { useCallback, useEffect, useRef, useState } from 'react';
import { ProactiveFeedbackControls } from './ProactiveFeedback';
import type { ProactiveFeedback } from './ProactiveFeedback';
import './proactive-feedback.css';

const API = 'http://localhost:8000/api/proactive';
interface Topic { trigger_type: string; label: string; enabled: boolean }
interface Suggestion { candidate_id: string; content: string; suggested_task: string; feedback?: ProactiveFeedback }
interface Followup { task_id: string; title: string; due_at: string; status: string }
interface Waiting { candidate_id: string; trigger_type: string; expires_at: string }
async function call<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch(API + path, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '暂时无法保存，请重试');
  return data;
}

export function ProactivePanel() {
  const [topics, setTopics] = useState<Topic[]>([]);
  const [suggestions, setSuggestions] = useState<Suggestion[]>([]);
  const [tasks, setTasks] = useState<Followup[]>([]);
  const [waiting, setWaiting] = useState<Waiting[]>([]);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [title, setTitle] = useState('');
  const [due, setDue] = useState('');
  const refreshVersion = useRef(0);
  const refresh = useCallback(async () => {
    const version = ++refreshVersion.current;
    try {
      const [preferences, inbox, followups, queued] = await Promise.all([
        call<Topic[]>('/preferences'), call<Suggestion[]>('/inbox'),
        call<Followup[]>('/followups'), call<Waiting[]>('/opportunities?status=queued'),
      ]);
      if (![preferences, inbox, followups, queued].every(Array.isArray)) throw new Error('主动对话数据暂不可用');
      if (version !== refreshVersion.current) return;
      setTopics(preferences); setSuggestions(inbox); setTasks(followups.filter(task => task.status === 'pending'));
      setWaiting(queued); setError('');
    } catch (failure) { if (version === refreshVersion.current) setError(failure instanceof Error ? failure.message : '读取失败'); }
  }, []);
  useEffect(() => {
    void refresh();
    const timer = setInterval(() => { if (document.visibilityState === 'visible') void refresh(); }, 30000);
    window.addEventListener('navi:quiet-changed', refresh);
    return () => { clearInterval(timer); window.removeEventListener('navi:quiet-changed', refresh); };
  }, [refresh]);
  const mutate = async (path: string, method: string, body?: unknown): Promise<boolean> => {
    ++refreshVersion.current;
    setBusy(true); setError('');
    try {
      await call(path, { method, ...(body ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {}) });
      await refresh(); return true;
    } catch (failure) { setError(failure instanceof Error ? failure.message : '保存失败，请重试'); return false; }
    finally { setBusy(false); }
  };
  return <div className="proactive-panel">
    <details>
      <summary>陪伴偏好与待看建议{suggestions.length > 0 ? ` · ${suggestions.length}` : ''}</summary>
      <div className="proactive-panel-content">
        {error && <div className="proactive-feedback-error" role="alert">{error} <button onClick={() => void refresh()}>重试</button></div>}
        <section aria-label="提醒偏好">
          <strong>哪些时候需要我</strong>
          <p>关闭的提醒会一直保持关闭，直到你重新开启。</p>
          <div className="proactive-topic-options">{topics.map(topic => <label key={topic.trigger_type}>
            <input type="checkbox" checked={topic.enabled} disabled={busy}
              onChange={() => void mutate(`/preferences/${topic.trigger_type}`, 'PUT', { enabled: !topic.enabled })} />
            {topic.label}
          </label>)}</div>
        </section>
        <section aria-label="待看建议">
          <strong>留给你慢慢看</strong>
          <p>这些建议没有弹窗或语音，也不要求你回复。</p>
          {suggestions.length === 0 ? <p>暂时没有待看的建议。</p> : suggestions.map(suggestion => <article key={suggestion.candidate_id}>
            {suggestion.suggested_task && <b>{suggestion.suggested_task}</b>}
            <p>{suggestion.content}</p>
            {suggestion.feedback && <ProactiveFeedbackControls feedback={suggestion.feedback} />}
            <button disabled={busy} onClick={() => void mutate(`/opportunities/${suggestion.candidate_id}`, 'DELETE')}>收起这条</button>
          </article>)}
        </section>
        <section aria-label="约定的跟进">
          <strong>约好之后再聊</strong>
          <p>到了时间会重新判断。你正忙时先等一等，超过有效时间就作罢；准点提醒请使用定时任务。</p>
          <form onSubmit={async event => {
            event.preventDefault();
            if (!title.trim() || !due) return;
            if (await mutate('/followups', 'POST', { title: title.trim(), due_at: due })) { setTitle(''); setDue(''); }
          }}>
            <label>到时聊什么<input value={title} maxLength={500} required onChange={event => setTitle(event.target.value)} placeholder="例如：问问我的面试准备得怎么样" /></label>
            <label>什么时候<input type="datetime-local" required value={due} onChange={event => setDue(event.target.value)} /></label>
            <button disabled={busy} type="submit">约一个跟进</button>
          </form>
          {tasks.map(task => <div className="proactive-followup-row" key={task.task_id}>
            <span>{task.title}<small>{new Date(task.due_at).toLocaleString('zh-CN')}</small></span>
            <button disabled={busy} onClick={() => void mutate(`/followups/${task.task_id}`, 'DELETE')}>取消跟进</button>
          </div>)}
        </section>
        {waiting.length > 0 && <section aria-label="等待中的建议"><strong>先留一点空间</strong>
          <p>有 {waiting.length} 条建议正在等合适时机，你可以让它们作罢。</p>
          {waiting.map(item => <div className="proactive-followup-row" key={item.candidate_id}>
            <span>{topics.find(topic => topic.trigger_type === item.trigger_type)?.label ?? '待判断的建议'}</span>
            <button disabled={busy} onClick={() => void mutate(`/opportunities/${item.candidate_id}`, 'DELETE')}>不用再等</button>
          </div>)}
        </section>}
      </div>
    </details>
  </div>;
}
