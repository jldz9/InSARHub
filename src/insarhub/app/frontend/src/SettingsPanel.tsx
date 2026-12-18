import { useState, useEffect, useRef, useId } from 'react'
import { useTranslation } from 'react-i18next'
import type { Theme } from './theme'
import { API } from './api'


// ── Types ──────────────────────────────────────────────────────────────────

interface FieldMeta {
  key:      string
  label:    string
  type:     'select' | 'bool' | 'bool_str' | 'number' | 'auto_number' | 'text'
  default:  any
  options?: string[]
  min?:     number
  max?:     number
  step?:    number
  hint?:    string
}

interface ComponentMeta {
  label:                string
  description:          string
  fields:               FieldMeta[]
  groups?:              Array<{ label: string; fields: string[] }>
  compatible_downloader?: string | null
  compatible_processor?:  string | string[] | null
}

interface WorkflowsData {
  downloaders: Record<string, ComponentMeta>
  processors:  Record<string, ComponentMeta>
  analyzers:   Record<string, ComponentMeta>
}

interface ServerSettings {
  version:              string
  workdir:              string
  downloader:           string
  downloader_config:    Record<string, any>
  processor:            string
  processor_config:     Record<string, any>
  analyzer:             string
  analyzer_configs:     Record<string, Record<string, any>>
}

// Failure reasons from /api/auth-status (see routes/auth.py). All optional:
// an older backend sends none of them and the panel falls back to the plain
// connected / not-connected display.
type AccountErrorKind = 'invalid_credentials' | 'service_unavailable' | 'no_credentials' | 'unknown'
type EarthdataStatus  = 'ok' | AccountErrorKind

interface PoolAccount {
  username:           string
  credits_remaining?: number
  credits_per_month?: number
  error?:             string
  error_kind?:        AccountErrorKind | null
  error_detail?:      string | null
}

interface AuthStatus {
  earthdata_connected?: boolean
  earthdata_status?:    EarthdataStatus
  earthdata_detail?:    string
  cdse_connected?:      boolean
  cds_connected?:       boolean
  credit_pool_exists?:  boolean
  hyp3?:                PoolAccount
  credit_pool:          PoolAccount[]
}

interface Props {
  theme:                   Theme
  onClose:                 () => void
  downloaderType:          string
  onDownloaderTypeChange:  (type: string) => void
  startDate:               string
  endDate:                 string
  aoiWkt:                  string | null
  onDatesChange:           (start: string, end: string) => void
  onAoiWktChange:          (wkt: string | null) => void
  initialTab?:             Tab
  initialAnalyzerType?:    string
}

type Tab = 'general' | 'auth' | 'downloader'



type StatusTone = 'ok' | 'warn' | 'bad' | 'muted'

// Status colours. Green/red match the rest of the panel; the theme has no
// warning token, so amber is derived here with enough contrast for both themes.
function toneColor(tone: StatusTone, t: Theme): string {
  switch (tone) {
    case 'ok':    return '#4caf50'
    case 'bad':   return '#e53935'
    case 'warn':  return t.isDark ? '#ffb74d' : '#b26a00'
    default:      return t.textMuted
  }
}

interface StatusInfo { label: string; tone: StatusTone; detail?: string | null }

// Short label for a failed HyP3 account (main or pool). Returns null for a
// missing/unknown error_kind so callers keep the pre-error_kind behaviour.
function accountStatus(kind: string | null | undefined, detail: string | null | undefined,
                       tr: (k: string) => string): StatusInfo | null {
  switch (kind) {
    case 'service_unavailable': return { label: tr('settings.earthdataUnavailable'),     tone: 'warn',  detail }
    case 'invalid_credentials': return { label: tr('settings.wrongPassword'),    tone: 'bad',   detail }
    case 'no_credentials':      return { label: tr('settings.notConfigured'),    tone: 'muted', detail }
    case 'unknown':             return { label: tr('settings.statusError'),      tone: 'bad',   detail }
    default:                    return null
  }
}

// Label for the Earthdata Login row. Same rule: null means "use the old check".
function earthdataStatus(status: string | undefined, detail: string | undefined,
                         tr: (k: string) => string): StatusInfo | null {
  switch (status) {
    case 'ok':                  return { label: tr('settings.connected'),                tone: 'ok',    detail }
    case 'service_unavailable': return { label: tr('settings.earthdataUnavailable'),     tone: 'warn',  detail }
    case 'invalid_credentials': return { label: tr('settings.earthdataInvalid'),         tone: 'bad',   detail }
    case 'no_credentials':      return { label: tr('settings.notConfigured'),            tone: 'muted', detail }
    case 'unknown':             return { label: tr('settings.statusError'),              tone: 'bad',   detail }
    default:                    return null
  }
}

// A status label with an optional "?" help button whose tooltip holds the
// backend's readable reason. Same interaction as the granule-file help in
// SearchFilters: opens on hover / focus / click, closes on leave / blur / Escape
// (Escape works document-wide while open).
function StatusTip({ info, theme: t, size = 12, weight = 600 }: {
  info: StatusInfo; theme: Theme; size?: number; weight?: number
}) {
  const { t: tr } = useTranslation()
  const [open, setOpen] = useState(false)
  const tipId = useId()
  const color = toneColor(info.tone, t)
  // Escape dismisses a hover-opened tooltip too (WCAG 1.4.13).
  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setOpen(false) }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [open])
  return (
    <span style={{ position: 'relative', display: 'inline-flex', alignItems: 'center', gap: 5 }}
      onMouseEnter={() => setOpen(true)}
      onMouseLeave={() => setOpen(false)}>
      <span style={{ fontSize: size, fontWeight: weight, color }}>{info.label}</span>
      {info.detail && (<>
        <button
          type="button"
          aria-label={tr('settings.statusDetailsLabel', { status: info.label })}
          aria-describedby={tipId}
          aria-expanded={open}
          onClick={e => { e.stopPropagation(); setOpen(true) }}
          onFocus={() => setOpen(true)}
          onBlur={() => setOpen(false)}
          style={{
            width: 16, height: 16, padding: 0, borderRadius: '50%',
            background: 'transparent', border: `1px solid ${t.textMuted}`,
            color: t.textMuted, fontSize: 10, fontWeight: 700, lineHeight: '14px',
            cursor: 'help', textAlign: 'center', flexShrink: 0,
          }}
        >?</button>
        {/* Always rendered so aria-describedby resolves; hidden while closed. */}
        {(
          <div id={tipId} role="tooltip" hidden={!open} style={{
            display: open ? 'block' : 'none',
            position: 'absolute', top: 'calc(100% + 6px)', right: -8, zIndex: 10,
            width: 260, padding: '8px 10px', borderRadius: 4,
            background: t.isDark ? '#1a1a2e' : '#ffffff',
            border: `1px solid ${t.border}`, color: t.text,
            boxShadow: '0 2px 8px rgba(0,0,0,0.3)',
            fontSize: 11, lineHeight: 1.5, fontWeight: 400, textAlign: 'left',
            whiteSpace: 'normal', wordBreak: 'break-word',
          }}>{info.detail}</div>
        )}
      </>)}
    </span>
  )
}

export default function SettingsPanel({ theme: t, onClose, downloaderType,
  startDate, endDate, aoiWkt, onDatesChange, onAoiWktChange,
  initialTab, initialAnalyzerType }: Props) {
  const [tab,         setTab]         = useState<Tab>(initialTab ?? 'general')
  const [loading,     setLoading]     = useState(true)
  const [authLoading, setAuthLoading] = useState(false)
  const [expandedCred, setExpandedCred] = useState<'earthdata'|'cdse'|'cds'|'hyp3'|'pool'|null>(null)
  const [credUser,  setCredUser]  = useState('')
  const [credPass,  setCredPass]  = useState('')
  const [credToken, setCredToken] = useState('')
  const [credSaving, setCredSaving] = useState(false)
  const [credMsg,   setCredMsg]   = useState('')
  const { t: tr } = useTranslation()
  const [saving,      setSaving]      = useState(false)
  const [saveMsg,     setSaveMsg]     = useState('')
  const [saveMsgIsError, setSaveMsgIsError] = useState(false)

  // General
  const [workdir,    setWorkdir]    = useState('')
  const [version,    setVersion]    = useState('')

  // Downloader (downloaderType is controlled by parent via prop)
  const [downloaderConfig, setDownloaderConfig] = useState<Record<string, any>>({})

  // Processor
  const [processorType,   setProcessorType]   = useState('Hyp3_S1')
  const [processorConfig, setProcessorConfig] = useState<Record<string, any>>({})

  // Analyzer — each type stores its own config independently
  const [analyzerType,       setAnalyzerType]       = useState('Hyp3_Mintpy_SBAS')
  const [analyzerConfig,     setAnalyzerConfig]     = useState<Record<string, any>>({})

  // Workflow/component metadata from server
  const [meta, setMeta] = useState<WorkflowsData | null>(null)

  // Auth
  const [auth,   setAuth]   = useState<AuthStatus>({ credit_pool: [] })
  const esRef = useRef<EventSource | null>(null)

  function startAuthStream() {
    esRef.current?.close()
    setAuth({ credit_pool: [] })
    setAuthLoading(true)
    const es = new EventSource(`${API}/api/auth-status/stream`)
    esRef.current = es
    es.onmessage = (e) => {
      const msg = JSON.parse(e.data)
      if (msg.type === 'netrc') {
        setAuth(prev => ({ ...prev, earthdata_connected: msg.earthdata_connected,
          earthdata_status: msg.earthdata_status, earthdata_detail: msg.earthdata_detail,
          cdse_connected: msg.cdse_connected, credit_pool_exists: msg.credit_pool_exists }))
      } else if (msg.type === 'cds') {
        setAuth(prev => ({ ...prev, cds_connected: msg.data.connected }))
      } else if (msg.type === 'main') {
        setAuth(prev => ({ ...prev, hyp3: msg.data }))
      } else if (msg.type === 'pool') {
        setAuth(prev => ({ ...prev, credit_pool: [...prev.credit_pool, msg.data] }))
      } else if (msg.type === 'done') {
        setAuthLoading(false); es.close()
      }
    }
    es.onerror = () => { setAuthLoading(false); es.close() }
  }

  useEffect(() => {
    // Fetch settings, metadata in parallel
    fetch(`${API}/api/settings`).then(r => r.json()).then((s: ServerSettings) => {
      setWorkdir(s.workdir)
      setVersion(s.version ?? '')
      setDownloaderConfig(s.downloader_config)
      setProcessorType(s.processor)
      setProcessorConfig(s.processor_config)
      const allCfgs = s.analyzer_configs ?? {}
      const activeType = initialAnalyzerType ?? s.analyzer
      setAnalyzerType(activeType)
      setAnalyzerConfig(allCfgs[activeType] ?? {})
      setLoading(false)
    }).catch(() => setLoading(false))

    fetch(`${API}/api/workflows`).then(r => r.json()).then(setMeta).catch(() => {})

    startAuthStream()
    return () => esRef.current?.close()
  }, [])



  async function handleSave() {
    setSaving(true); setSaveMsg(''); setSaveMsgIsError(false)
    try {
      const res = await fetch(`${API}/api/settings`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          workdir,
          downloader: downloaderType,
          downloader_config: effectiveDownloaderConfig,
          processor: processorType,
          processor_config: processorConfig,
          analyzer: analyzerType,
          analyzer_config: analyzerConfig,
        }),
      })
      if (!res.ok) throw new Error(await res.text())
      const updated: ServerSettings = await res.json()
      setWorkdir(updated.workdir)
      setSaveMsg(tr('jobQueue.saved'))
      setTimeout(() => setSaveMsg(''), 2500)
    } catch (e) {
      setSaveMsg(tr('jobQueue.errorColon', { error: e }))
      setSaveMsgIsError(true)
    } finally {
      setSaving(false)
    }
  }

  // ── Styles ────────────────────────────────────────────────────────────────
  const inputStyle: React.CSSProperties = {
    boxSizing: 'border-box', padding: '5px 9px', fontSize: 12,
    background: t.inputBg, color: t.text,
    border: `1px solid ${t.inputBorder}`, borderRadius: 4, outline: 'none',
  }
  const labelStyle: React.CSSProperties = {
    display: 'block', color: t.textMuted, fontSize: 11, marginBottom: 4,
  }
  const paramLabelStyle: React.CSSProperties = {
    display: 'block', color: t.textMuted, fontSize: 11,
    fontFamily: 'monospace', marginBottom: 4,
  }
  const fieldStyle: React.CSSProperties = { marginBottom: 14 }
  const hintStyle:  React.CSSProperties = { color: t.textMuted, fontSize: 11, marginTop: 3 }

  const tabBtn = (id: Tab, label: string) => (
    <button key={id} onClick={() => setTab(id)} style={{
      padding: '6px 14px', fontSize: 12, fontWeight: 500,
      background: tab === id ? t.btnActiveBg : 'transparent',
      color:      tab === id ? t.accent       : t.textMuted,
      border: 'none',
      borderBottom: tab === id ? `2px solid ${t.accent}` : '2px solid transparent',
      cursor: 'pointer', whiteSpace: 'nowrap',
    }}>{label}</button>
  )

  // ── Dynamic field renderer ─────────────────────────────────────────────────
  function renderField(f: FieldMeta, config: Record<string, any>,
                        setter: (k: string, v: any) => void) {
    const val = config[f.key] ?? f.default
    return (
      <div key={f.key} style={fieldStyle}>
        <label style={{ ...paramLabelStyle, display: 'flex', alignItems: 'center', gap: 4 }}>
          {f.label}
          {f.hint && (
            <span title={f.hint} style={{
              cursor: 'help', color: t.textMuted, fontSize: 10,
              border: `1px solid ${t.divider}`, borderRadius: '50%',
              width: 13, height: 13, lineHeight: '13px', textAlign: 'center',
              display: 'inline-block', flexShrink: 0, userSelect: 'none',
            }}>?</span>
          )}
        </label>
        {f.type === 'select' && (
          <select
            value={val ?? ''}
            onChange={e => setter(f.key, e.target.value)}
            style={{ ...inputStyle, width: '100%' }}
          >
            {f.options!.map(o => <option key={o} value={o}>{o === '' ? tr('jobQueue.any') : o}</option>)}
          </select>
        )}
        {f.type === 'bool' && (
          <label style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: 'pointer' }}>
            <input type="checkbox" checked={!!val}
              onChange={e => setter(f.key, e.target.checked)}
              style={{ accentColor: t.accent, width: 14, height: 14 }} />
          </label>
        )}
        {f.type === 'bool_str' && (
          <label style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: 'pointer' }}>
            <input type="checkbox" checked={val === 'yes'}
              onChange={e => setter(f.key, e.target.checked ? 'yes' : 'no')}
              style={{ accentColor: t.accent, width: 14, height: 14 }} />
          </label>
        )}
        {f.type === 'number' && (
          <input type="number" value={val} min={f.min} max={f.max} step={f.step ?? 1}
            onChange={e => { const n = parseFloat(e.target.value); if (!isNaN(n)) setter(f.key, n) }}
            style={{ ...inputStyle, width: 100 }} />
        )}
        {f.type === 'auto_number' && (
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <input type="number" value={val === 'auto' || val == null ? '' : val}
              min={f.min} max={f.max} step={f.step ?? 1}
              placeholder={tr('jobQueue.auto')}
              onChange={e => setter(f.key, e.target.value === ''
                ? (f.default == null ? null : 'auto')
                : parseFloat(e.target.value))}
              style={{ ...inputStyle, width: 90 }} />
            {val !== 'auto' && val != null && (
              <button onClick={() => setter(f.key, f.default == null ? null : 'auto')}
                style={{ fontSize: 11, color: t.textMuted, background: 'none', border: 'none',
                         cursor: 'pointer', padding: 0 }}>
                {tr('jobQueue.reset')}
              </button>
            )}
          </div>
        )}
        {f.type === 'text' && (
          <input type="text" value={val ?? ''}
            onChange={e => setter(f.key, e.target.value)}
            style={{ ...inputStyle, width: '100%' }} />
        )}
      </div>
    )
  }

  // Merge TopBar values over server config so all three share App.tsx state
  const effectiveDownloaderConfig = {
    ...downloaderConfig,
    start: startDate || downloaderConfig.start,
    end:   endDate   || downloaderConfig.end,
    intersectsWith: aoiWkt ?? downloaderConfig.intersectsWith,
  }

  const setDownloaderField = (k: string, v: any) => {
    if (k === 'start')          { onDatesChange(v, endDate);   return }
    if (k === 'end')            { onDatesChange(startDate, v); return }
    if (k === 'intersectsWith') { onAoiWktChange(v || null);   return }
    setDownloaderConfig(c => ({ ...c, [k]: v }))
  }

  // ── Collapsible group state ────────────────────────────────────────────────
  const [openGroups, setOpenGroups] = useState<Set<string>>(new Set())
  const toggleGroup = (label: string) =>
    setOpenGroups(prev => {
      const next = new Set(prev)
      next.has(label) ? next.delete(label) : next.add(label)
      return next
    })

  // ── Grouped field renderer ─────────────────────────────────────────────────
  function renderGroupedFields(
    compMeta: ComponentMeta,
    config: Record<string, any>,
    setter: (k: string, v: any) => void,
  ) {
    const byKey = Object.fromEntries(compMeta.fields.map(f => [f.key, f]))
    // No groups, or a single group (e.g. the downloader's lone "Download"
    // section): render the fields flat, with no collapsible header.
    if (!compMeta.groups || compMeta.groups.length <= 1) {
      const keys = compMeta.groups?.[0]?.fields ?? compMeta.fields.map(f => f.key)
      return keys.map(key => byKey[key] && renderField(byKey[key], config, setter))
    }
    return compMeta.groups.map(grp => {
      const isOpen = openGroups.has(grp.label)
      return (
        <div key={grp.label} style={{ marginBottom: 4 }}>
          <button
            onClick={() => toggleGroup(grp.label)}
            style={{
              width: '100%', display: 'flex', alignItems: 'center', justifyContent: 'space-between',
              background: 'none', border: 'none', cursor: 'pointer',
              padding: '6px 0', marginBottom: isOpen ? 8 : 0,
              borderBottom: `1px solid ${t.divider}`,
            }}
          >
            <span style={{
              color: t.textMuted, fontSize: 10, textTransform: 'uppercase',
              letterSpacing: '0.07em', fontWeight: 700,
            }}>{grp.label}</span>
            <span style={{ color: t.textMuted, fontSize: 10 }}>{isOpen ? '▲' : '▼'}</span>
          </button>
          {isOpen && (
            <div style={{ paddingTop: 4, marginBottom: 12 }}>
              {grp.fields.map(key => byKey[key] && renderField(byKey[key], config, setter))}
            </div>
          )}
        </div>
      )
    })
  }

  // ── Auth helpers ──────────────────────────────────────────────────────────
  const hyp3       = auth.hyp3
  const creditPool = auth.credit_pool
  const poolExists = auth.credit_pool_exists

  const openCred = (key: typeof expandedCred) => {
    setExpandedCred(expandedCred === key ? null : key)
    setCredUser(''); setCredPass(''); setCredToken(''); setCredMsg('')
  }

  const saveCred = async (endpoint: string, body: Record<string, string>) => {
    setCredSaving(true); setCredMsg('')
    try {
      const res = await fetch(`${API}${endpoint}`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      })
      if (!res.ok) { const d = await res.json(); setCredMsg(d.detail ?? tr('scenePanel.error')); return }
      setCredMsg(tr('jobQueue.saved')); setExpandedCred(null)
      startAuthStream()
    } catch (e) { setCredMsg(String(e)) }
    finally { setCredSaving(false) }
  }

  const inp2: React.CSSProperties = {
    background: t.inputBg, border: `1px solid ${t.inputBorder}`, color: t.text,
    borderRadius: 4, padding: '4px 8px', fontSize: 12, width: '100%',
    boxSizing: 'border-box', colorScheme: t.isDark ? 'dark' : 'light',
  }

  // Right-hand status of a credential row. undefined = still checking.
  const renderCredStatus = (key: typeof expandedCred) => {
    let info: StatusInfo | null | undefined
    if (key === 'earthdata') {
      if (auth.earthdata_connected === undefined) info = undefined
      else info = earthdataStatus(auth.earthdata_status, auth.earthdata_detail, tr)
        ?? { label: auth.earthdata_connected ? tr('settings.connected') : tr('settings.notConnected'),
             tone: auth.earthdata_connected ? 'ok' : 'bad' }
    } else if (key === 'hyp3') {
      if (hyp3 === undefined) info = undefined
      else if (!hyp3.error) info = { label: tr('settings.connected'), tone: 'ok' }
      else info = accountStatus(hyp3.error_kind, hyp3.error_detail, tr)
        ?? { label: tr('settings.notConnected'), tone: 'bad' }
    } else {
      const connected = key === 'cdse' ? auth.cdse_connected : key === 'cds' ? auth.cds_connected : (auth.credit_pool_exists ?? undefined)
      info = connected === undefined ? undefined
        : { label: connected ? tr('settings.connected') : tr('settings.notConnected'), tone: connected ? 'ok' : 'bad' }
    }
    return info === undefined
      ? <span style={{ color: t.textMuted, fontSize: 12 }}>{tr('settings.checkingEllipsis')}</span>
      : <StatusTip info={info!} theme={t} />
  }

  // One banner when the login service is down for every account: the per-row labels stay,
  // but the user is told once that it is not a credentials problem. Waits for
  // the stream to finish so it does not flash while pool results trickle in.
  const outageDetail = (!authLoading && hyp3?.error_kind === 'service_unavailable' && hyp3.error_detail
    && creditPool.length > 0
    && creditPool.every(a => a.error_kind === 'service_unavailable' && a.error_detail === hyp3.error_detail))
    ? hyp3.error_detail.replace(/[.\s]+$/, '') : null

  const credForm = (key: typeof expandedCred, fields: React.ReactNode, onSave: () => void, last = false) => (
    <div style={{ borderBottom: last ? 'none' : `1px solid ${t.divider}` }}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between',
                    padding: '9px 14px', cursor: 'pointer' }} onClick={() => openCred(key)}>
        <span style={{ color: t.text, fontSize: 13 }}>{key === 'earthdata' ? 'NASA Earthdata Login' : key === 'cdse' ? 'Copernicus Data Space (CDSE)' : key === 'cds' ? 'Copernicus Climate Data Store (CDS)' : key === 'hyp3' ? 'HyP3 (NASA ASF)' : 'HyP3 Credit Pool'}</span>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
          {expandedCred !== key && renderCredStatus(key)}
          <span style={{ color: t.textMuted, fontSize: 11 }}>{expandedCred === key ? '▲' : '▼'}</span>
        </div>
      </div>
      {expandedCred === key && (
        <div style={{ padding: '0 14px 12px', display: 'flex', flexDirection: 'column', gap: 6 }}>
          {fields}
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 2 }}>
            <button onClick={onSave} disabled={credSaving} style={{
              padding: '4px 14px', background: t.btnActiveBg, color: t.accent,
              border: `1px solid ${t.btnActiveBorder}`, borderRadius: 5, fontSize: 12,
              fontWeight: 600, cursor: credSaving ? 'wait' : 'pointer',
            }}>{credSaving ? tr('jobQueue.savingEllipsis') : tr('jobQueue.save')}</button>
            <button onClick={() => setExpandedCred(null)} style={{
              padding: '4px 10px', background: 'transparent', color: t.textMuted,
              border: `1px solid ${t.border}`, borderRadius: 5, fontSize: 12, cursor: 'pointer',
            }}>{tr('searchFilters.cancel')}</button>
            {credMsg && <span style={{ fontSize: 11, color: credMsg === tr('jobQueue.saved') ? '#4caf50' : '#e53935' }}>{credMsg}</span>}
          </div>
        </div>
      )}
    </div>
  )


  // ── Render ─────────────────────────────────────────────────────────────────
  return (
    <>
      <div onClick={onClose} style={{
        position: 'fixed', inset: 0, background: 'rgba(0,0,0,0.4)', zIndex: 200,
      }} />

      <div style={{
        position: 'fixed', top: '50%', left: '50%',
        transform: 'translate(-50%, -50%)',
        width: 500, maxHeight: '85vh',
        background: t.bg, border: `1px solid ${t.border}`, borderRadius: 10,
        display: 'flex', flexDirection: 'column',
        boxShadow: '0 8px 40px rgba(0,0,0,0.4)', zIndex: 201, overflow: 'hidden',
      }}>

        {/* Header */}
        <div style={{
          display: 'flex', alignItems: 'center', justifyContent: 'space-between',
          padding: '13px 18px', borderBottom: `1px solid ${t.border}`,
          background: t.bg2, flexShrink: 0,
        }}>
          <span style={{ color: t.text, fontWeight: 700, fontSize: 15 }}>{tr('settings.title')}</span>
          <button onClick={onClose} style={{
            background: 'none', border: 'none', cursor: 'pointer',
            color: t.textMuted, fontSize: 20, lineHeight: 1, padding: '0 4px',
          }}>×</button>
        </div>

        {/* Tabs */}
        <div style={{
          display: 'flex', borderBottom: `1px solid ${t.border}`,
          background: t.bg2, flexShrink: 0, overflowX: 'auto',
        }}>
          {tabBtn('general',    tr('settings.tabGeneral'))}
          {tabBtn('auth',       tr('settings.tabAuth'))}
          {tabBtn('downloader', tr('topBar.downloader'))}
        </div>

        {/* Tab content */}
        <div style={{ overflowY: 'auto', padding: '18px 20px 8px', flex: 1 }}>
          {loading && tab !== 'auth' ? (
            <div style={{ color: t.textMuted, textAlign: 'center', padding: '40px 0' }}>{tr('jobQueue.loading')}</div>

          ) : tab === 'general' ? (
            <div style={fieldStyle}>
              <label style={labelStyle}>{tr('settings.workDirectory')}</label>
              <div style={{ display: 'flex', gap: 6 }}>
                <input style={{ ...inputStyle, flex: 1 }} value={workdir}
                  onChange={e => setWorkdir(e.target.value)} placeholder="/path/to/workdir" />
                <button
                  onClick={() =>
                    fetch(`${API}/api/pick-folder`)
                      .then(r => r.json())
                      .then(d => { if (d.path) setWorkdir(d.path) })
                  }
                  title={tr('settings.browseForFolder')}
                  style={{ ...inputStyle, width: 'auto', padding: '0 10px', cursor: 'pointer', flexShrink: 0 }}
                >{tr('settings.browseEllipsis')}</button>
              </div>
              <div style={hintStyle}>{tr('settings.workDirHint')}</div>
            </div>

          ) : tab === 'auth' ? (<>
            <div style={{ display: 'flex', justifyContent: 'flex-end', marginBottom: 12 }}>
              <button onClick={startAuthStream} disabled={authLoading} style={{
                display: 'inline-flex', alignItems: 'center', gap: 5,
                padding: '5px 12px', fontSize: 12, background: 'transparent',
                color: authLoading ? t.textMuted : t.accent,
                border: `1px solid ${authLoading ? t.border : t.btnActiveBorder}`,
                borderRadius: 5, cursor: authLoading ? 'wait' : 'pointer',
              }}>
                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor"
                     strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round">
                  <path d="M23 4v6h-6"/><path d="M1 20v-6h6"/>
                  <path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/>
                </svg>
                {authLoading ? tr('settings.checkingEllipsis') : tr('jobQueue.refresh')}
              </button>
            </div>
            <div style={{ background: t.bg2, borderRadius: 6, border: `1px solid ${t.border}`,
                          marginBottom: 16 }}>
              {credForm('earthdata',
                <>
                  <input style={inp2} placeholder="Username" value={credUser} onChange={e => setCredUser(e.target.value)} autoComplete="username" />
                  <input style={inp2} placeholder="Password" type="password" value={credPass} onChange={e => setCredPass(e.target.value)} autoComplete="current-password" />
                </>,
                () => saveCred('/api/credentials/earthdata', { username: credUser, password: credPass })
              )}
              {credForm('cdse',
                <>
                  <input style={inp2} placeholder="Username" value={credUser} onChange={e => setCredUser(e.target.value)} autoComplete="username" />
                  <input style={inp2} placeholder="Password" type="password" value={credPass} onChange={e => setCredPass(e.target.value)} autoComplete="current-password" />
                </>,
                () => saveCred('/api/credentials/cdse', { username: credUser, password: credPass })
              )}
              {credForm('cds',
                <input style={inp2} placeholder="API Token" value={credToken} onChange={e => setCredToken(e.target.value)} />,
                () => saveCred('/api/credentials/cds', { token: credToken })
              )}
              {credForm('hyp3',
                <>
                  <input style={inp2} placeholder="Username" value={credUser} onChange={e => setCredUser(e.target.value)} autoComplete="username" />
                  <input style={inp2} placeholder="Password" type="password" value={credPass} onChange={e => setCredPass(e.target.value)} autoComplete="current-password" />
                </>,
                () => saveCred('/api/credentials/earthdata', { username: credUser, password: credPass })
              )}
              {credForm('pool',
                <>
                  <input style={inp2} placeholder="Username" value={credUser} onChange={e => setCredUser(e.target.value)} autoComplete="username" />
                  <input style={inp2} placeholder="Password" type="password" value={credPass} onChange={e => setCredPass(e.target.value)} autoComplete="current-password" />
                </>,
                () => saveCred('/api/credentials/credit-pool', { username: credUser, password: credPass }),
                true
              )}
            </div>
            <div style={{ color: t.textMuted, fontSize: 11, marginBottom: 16, lineHeight: 1.6 }}>
              {tr('settings.credentialsReadFrom')} <code>~/.netrc</code>.
            </div>
            {hyp3 && (!hyp3.error || accountStatus(hyp3.error_kind, null, tr)) && (
              <>
                <div style={{ color: t.textMuted, fontSize: 10, textTransform: 'uppercase',
                              letterSpacing: '0.06em', marginBottom: 6, fontWeight: 600 }}>
                  {tr('settings.hyp3MainAccount')}
                </div>
                <div style={{ background: t.bg2, borderRadius: 6, border: `1px solid ${t.border}`,
                              marginBottom: 16 }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between',
                                padding: '8px 14px', borderBottom: `1px solid ${t.divider}` }}>
                    <span style={{ color: t.textMuted, fontSize: 12 }}>{tr('settings.user')}</span>
                    <span style={{ color: t.text, fontSize: 12 }}>{hyp3.username}</span>
                  </div>
                  <div style={{ display: 'flex', justifyContent: 'space-between', padding: '8px 14px' }}>
                    <span style={{ color: t.textMuted, fontSize: 12 }}>{tr('settings.creditsRemaining')}</span>
                    {hyp3.error
                      ? <StatusTip info={accountStatus(hyp3.error_kind, hyp3.error_detail, tr)!} theme={t} size={12} />
                      : <span style={{ color: t.accent, fontSize: 13, fontWeight: 700 }}>
                          {hyp3.credits_remaining?.toLocaleString() ?? '—'}
                        </span>}
                  </div>
                </div>
              </>
            )}
            {poolExists && (creditPool.length > 0 || authLoading) && (
              <>
                <div style={{ color: t.textMuted, fontSize: 10, textTransform: 'uppercase',
                              letterSpacing: '0.06em', marginBottom: 6, fontWeight: 600 }}>
                  {tr('settings.hyp3CreditPool')}
                </div>
                {outageDetail && (
                  <div role="status" style={{
                    marginBottom: 8, padding: '8px 12px', borderRadius: 6, fontSize: 12, lineHeight: 1.5,
                    color: t.text, background: t.isDark ? 'rgba(255,183,77,0.12)' : 'rgba(178,106,0,0.10)',
                    border: `1px solid ${toneColor('warn', t)}`,
                  }}>{tr('settings.serviceOutageBanner', { detail: outageDetail })}</div>
                )}
                <div style={{ background: t.bg2, borderRadius: 6, border: `1px solid ${t.border}` }}>
                  <div style={{ display: 'grid', gridTemplateColumns: '1fr auto',
                                gap: '0 16px', padding: '6px 14px', borderBottom: `1px solid ${t.divider}` }}>
                    <span style={{ color: t.textMuted, fontSize: 11, fontWeight: 600 }}>{tr('settings.username')}</span>
                    <span style={{ color: t.textMuted, fontSize: 11, fontWeight: 600, textAlign: 'right' }}>{tr('settings.remaining')}</span>
                  </div>
                  {creditPool.map((acct, i) => (
                    <div key={acct.username} style={{
                      display: 'grid', gridTemplateColumns: '1fr auto',
                      gap: '0 16px', padding: '7px 14px', alignItems: 'center',
                      borderBottom: i < creditPool.length - 1 ? `1px solid ${t.divider}` : 'none',
                    }}>
                      <span style={{ color: t.text, fontSize: 12, fontFamily: 'monospace' }}>{acct.username}</span>
                      {acct.error
                        ? (() => {
                            const info = accountStatus(acct.error_kind, acct.error_detail, tr)
                            return info
                              ? <StatusTip info={info} theme={t} size={11} />
                              : <span style={{ color: '#e53935', fontSize: 11 }}>{tr('scenePanel.error').toLowerCase()}</span>
                          })()
                        : <span style={{ color: t.accent, fontSize: 12, fontWeight: 700, textAlign: 'right' }}>
                            {acct.credits_remaining?.toLocaleString() ?? '—'}
                          </span>}
                    </div>
                  ))}
                </div>
              </>
            )}
          </>) : tab === 'downloader' ? (<>
            {/* Universal download settings for the active downloader (its type
                is chosen in the TopBar). No type dropdown here -- the panel only
                holds the operational knobs; search parameters live in the
                Search Filters panel. */}
            {meta?.downloaders?.[downloaderType]
              ? renderGroupedFields(meta.downloaders[downloaderType], effectiveDownloaderConfig, setDownloaderField)
              : <div style={{ color: t.textMuted, fontSize: 12 }}>{tr('jobQueue.loading')}</div>}
          </>) : null}
        </div>

        {/* Footer — hidden on auth tab */}
        {tab !== 'auth' && (
          <div style={{
            display: 'flex', alignItems: 'center', justifyContent: 'flex-end',
            gap: 10, padding: '12px 20px',
            borderTop: `1px solid ${t.border}`, background: t.bg2, flexShrink: 0,
          }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginRight: 'auto' }}>
              <a href="https://jldz9.github.io/InSARHub" target="_blank" rel="noopener noreferrer"
                style={{
                  display: 'inline-flex', alignItems: 'center', gap: 5,
                  fontSize: 12, color: t.textMuted, textDecoration: 'none',
                  padding: '4px 10px', border: `1px solid ${t.border}`,
                  borderRadius: 6, cursor: 'pointer',
                }}>
                <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" style={{ width: 13, height: 13, fill: 'currentColor' }}>
                  <path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm1 17h-2v-2h2v2zm2.07-7.75-.9.92C13.45 12.9 13 13.5 13 15h-2v-.5c0-1.1.45-2.1 1.17-2.83l1.24-1.26c.37-.36.59-.86.59-1.41 0-1.1-.9-2-2-2s-2 .9-2 2H8c0-2.21 1.79-4 4-4s4 1.79 4 4c0 .88-.36 1.68-.93 2.25z"/>
                </svg>
                {tr('settings.docs')}
              </a>
              {version && (
                <span style={{
                  fontSize: 12, color: t.textMuted, padding: '4px 8px',
                  border: `1px solid ${t.border}`, borderRadius: 6,
                }}>v{version}</span>
              )}
            </div>
            {saveMsg && (
              <span style={{ fontSize: 12,
                color: saveMsgIsError ? '#e53935' : '#4caf50' }}>
                {saveMsg}
              </span>
            )}
            <button onClick={onClose} style={{
              padding: '6px 18px', background: 'transparent',
              color: t.textMuted, border: `1px solid ${t.border}`,
              borderRadius: 6, fontSize: 12, cursor: 'pointer',
            }}>{tr('searchFilters.cancel')}</button>
            <button onClick={handleSave} disabled={saving} style={{
              padding: '6px 22px', background: t.btnActiveBg, color: t.accent,
              border: `1px solid ${t.btnActiveBorder}`,
              borderRadius: 6, fontSize: 12, fontWeight: 600,
              cursor: saving ? 'wait' : 'pointer',
            }}>
              {saving ? tr('jobQueue.savingEllipsis') : tr('jobQueue.save')}
            </button>
          </div>
        )}
      </div>
    </>
  )
}
