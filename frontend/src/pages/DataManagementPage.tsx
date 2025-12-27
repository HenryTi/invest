import { useEffect, useMemo, useState } from 'react'

type IngestionSettings = {
  target_set: string
  schedule_time: string
  enabled: boolean
  do_daily: boolean
  do_fundamentals: boolean
  do_dividends: boolean
  mode: string
}

type IngestionRun = {
  id: number
  created_at: string
  target_set: string
  mode: string
  total: number
  succeeded: number
  failed: number
  inserted_daily_bars: number
  inserted_fundamentals: number
  inserted_dividends: number
  done: boolean
  error?: string | null
}

type CoverageSummaryRow = {
  board: string
  total: number
  has_daily: number
  has_fundamentals: number
  has_dividends: number
}

async function fetchJson<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    ...init,
    headers: {
      'Content-Type': 'application/json',
      ...(init?.headers || {}),
    },
  })
  if (!res.ok) {
    const text = await res.text()
    throw new Error(text || `HTTP ${res.status}`)
  }
  return (await res.json()) as T
}

export function DataManagementPage() {
  const [settings, setSettings] = useState<IngestionSettings | null>(null)
  const [runs, setRuns] = useState<IngestionRun[]>([])
  const [coverageSummary, setCoverageSummary] = useState<CoverageSummaryRow[]>([])

  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [message, setMessage] = useState<string | null>(null)

  // editable fields
  const [targetSet, setTargetSet] = useState('hs300_zz500')
  const [scheduleTime, setScheduleTime] = useState('18:30')
  const [enabled, setEnabled] = useState(false)
  const [doDaily, setDoDaily] = useState(true)
  const [doFundamentals, setDoFundamentals] = useState(true)
  const [doDividends, setDoDividends] = useState(true)
  const [mode, setMode] = useState<'resume' | 'force'>('resume')

  async function refreshAll() {
    setLoading(true)
    setError(null)
    setMessage(null)
    try {
      const [s, r, c] = await Promise.all([
        fetchJson<IngestionSettings>('/api/admin/ingestion/settings'),
        fetchJson<IngestionRun[]>('/api/admin/ingestion/runs?limit=20'),
        fetchJson<CoverageSummaryRow[]>('/api/admin/ingestion/coverage/summary'),
      ])
      setSettings(s)
      setRuns(r)
      setCoverageSummary(c)

      setTargetSet(s.target_set)
      setScheduleTime(s.schedule_time)
      setEnabled(Boolean(s.enabled))
      setDoDaily(Boolean(s.do_daily))
      setDoFundamentals(Boolean(s.do_fundamentals))
      setDoDividends(Boolean(s.do_dividends))
      setMode((s.mode || 'resume') === 'force' ? 'force' : 'resume')
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setLoading(false)
    }
  }

  async function saveSettings() {
    setLoading(true)
    setError(null)
    setMessage(null)
    try {
      const updated = await fetchJson<IngestionSettings>('/api/admin/ingestion/settings', {
        method: 'PUT',
        body: JSON.stringify({
          target_set: targetSet,
          schedule_time: scheduleTime,
          enabled,
          do_daily: doDaily,
          do_fundamentals: doFundamentals,
          do_dividends: doDividends,
          mode,
        }),
      })
      setSettings(updated)
      setMessage('Settings saved')
      await refreshAll()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setLoading(false)
    }
  }

  async function triggerRun() {
    setLoading(true)
    setError(null)
    setMessage(null)
    try {
      await fetchJson<IngestionRun>('/api/admin/ingestion/runs', { method: 'POST' })
      setMessage('Ingestion run started')
      await refreshAll()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    refreshAll()
  }, [])

  const totalSymbols = useMemo(() => {
    return coverageSummary.reduce((acc, r) => acc + (r.total || 0), 0)
  }, [coverageSummary])

  return (
    <div>
      <h1>Data Management</h1>
      <p>Configure scheduled imports and review data coverage for the configured universe.</p>

      <div style={{ display: 'flex', gap: 12, marginBottom: 12, flexWrap: 'wrap' }}>
        <button onClick={refreshAll} disabled={loading}>
          Refresh
        </button>
        <button onClick={saveSettings} disabled={loading}>
          Save Settings
        </button>
        <button onClick={triggerRun} disabled={loading}>
          Trigger Run Now
        </button>
      </div>

      {error && (
        <div style={{ padding: 12, background: '#fee', border: '1px solid #f99', marginBottom: 12 }}>
          <strong>Error:</strong> {error}
        </div>
      )}
      {message && (
        <div style={{ padding: 12, background: '#efe', border: '1px solid #9f9', marginBottom: 12 }}>
          {message}
        </div>
      )}

      <h2>Schedule</h2>
      <div style={{ display: 'grid', gridTemplateColumns: '220px 1fr', gap: 8, maxWidth: 720 }}>
        <label>Target set</label>
        <input value={targetSet} onChange={(e) => setTargetSet(e.target.value)} />

        <label>Schedule time (HH:MM)</label>
        <input value={scheduleTime} onChange={(e) => setScheduleTime(e.target.value)} />

        <label>Enabled</label>
        <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />

        <label>Mode</label>
        <select value={mode} onChange={(e) => setMode(e.target.value === 'force' ? 'force' : 'resume')}>
          <option value="resume">resume</option>
          <option value="force">force</option>
        </select>

        <label>Daily bars</label>
        <input type="checkbox" checked={doDaily} onChange={(e) => setDoDaily(e.target.checked)} />

        <label>Fundamentals</label>
        <input
          type="checkbox"
          checked={doFundamentals}
          onChange={(e) => setDoFundamentals(e.target.checked)}
        />

        <label>Dividends</label>
        <input
          type="checkbox"
          checked={doDividends}
          onChange={(e) => setDoDividends(e.target.checked)}
        />
      </div>

      <h2>Coverage</h2>
      {!settings ? (
        <div>Loading...</div>
      ) : (
        <div style={{ marginBottom: 12 }}>
          <div>
            <strong>Universe:</strong> {settings.target_set}
          </div>
          <div>
            <strong>Symbols:</strong> {totalSymbols}
          </div>
        </div>
      )}

      <table style={{ width: '100%', borderCollapse: 'collapse', marginBottom: 16 }}>
        <thead>
          <tr>
            <th style={{ textAlign: 'left', borderBottom: '1px solid #ddd', padding: 8 }}>Board</th>
            <th style={{ textAlign: 'right', borderBottom: '1px solid #ddd', padding: 8 }}>Total</th>
            <th style={{ textAlign: 'right', borderBottom: '1px solid #ddd', padding: 8 }}>Daily</th>
            <th style={{ textAlign: 'right', borderBottom: '1px solid #ddd', padding: 8 }}>Fund</th>
            <th style={{ textAlign: 'right', borderBottom: '1px solid #ddd', padding: 8 }}>Div</th>
          </tr>
        </thead>
        <tbody>
          {coverageSummary.map((s) => {
            return (
              <tr key={s.board}>
                <td style={{ borderBottom: '1px solid #eee', padding: 8 }}>{s.board}</td>
                <td style={{ borderBottom: '1px solid #eee', padding: 8, textAlign: 'right' }}>{s.total}</td>
                <td style={{ borderBottom: '1px solid #eee', padding: 8, textAlign: 'right' }}>{s.has_daily}</td>
                <td style={{ borderBottom: '1px solid #eee', padding: 8, textAlign: 'right' }}>{s.has_fundamentals}</td>
                <td style={{ borderBottom: '1px solid #eee', padding: 8, textAlign: 'right' }}>{s.has_dividends}</td>
              </tr>
            )
          })}
        </tbody>
      </table>

      <h2>Recent Runs</h2>
      <table style={{ width: '100%', borderCollapse: 'collapse' }}>
        <thead>
          <tr>
            <th style={{ textAlign: 'left', borderBottom: '1px solid #ddd', padding: 8 }}>Time (UTC)</th>
            <th style={{ textAlign: 'left', borderBottom: '1px solid #ddd', padding: 8 }}>Target</th>
            <th style={{ textAlign: 'left', borderBottom: '1px solid #ddd', padding: 8 }}>Mode</th>
            <th style={{ textAlign: 'right', borderBottom: '1px solid #ddd', padding: 8 }}>OK</th>
            <th style={{ textAlign: 'right', borderBottom: '1px solid #ddd', padding: 8 }}>Fail</th>
            <th style={{ textAlign: 'left', borderBottom: '1px solid #ddd', padding: 8 }}>Done</th>
          </tr>
        </thead>
        <tbody>
          {runs.map((r) => (
            <tr key={r.id}>
              <td style={{ borderBottom: '1px solid #eee', padding: 8 }}>{r.created_at}</td>
              <td style={{ borderBottom: '1px solid #eee', padding: 8 }}>{r.target_set}</td>
              <td style={{ borderBottom: '1px solid #eee', padding: 8 }}>{r.mode}</td>
              <td style={{ borderBottom: '1px solid #eee', padding: 8, textAlign: 'right' }}>{r.succeeded}</td>
              <td style={{ borderBottom: '1px solid #eee', padding: 8, textAlign: 'right' }}>{r.failed}</td>
              <td style={{ borderBottom: '1px solid #eee', padding: 8 }}>{r.done ? 'yes' : 'no'}</td>
            </tr>
          ))}
        </tbody>
      </table>

      {runs.length === 0 && <div>No runs yet.</div>}

      <div style={{ marginTop: 12, fontSize: 12, color: '#666' }}>
        Note: schedule uses server local time; run timestamps are stored as UTC.
      </div>
    </div>
  )
}
