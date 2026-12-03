import { useEffect, useMemo, useState } from 'react'
import { getCalendar } from '../lib/api'
import { go } from '../lib/router'
import { useMarket } from '../lib/store'
import { Skeleton } from './ui'
import { track } from '../lib/analytics'

export const EVENT_TYPES = {
  holiday: { label: '휴장', cls: 'ev-holiday', dot: '#f04452' },
  rate: { label: '금리', cls: 'ev-rate', dot: '#dc2626' },
  macro: { label: '경제지표', cls: 'ev-macro', dot: '#0891b2' },
  expiry: { label: '만기', cls: 'ev-expiry', dot: '#ea580c' },
  event: { label: '행사', cls: 'ev-event', dot: '#db2777' },
  earnings: { label: '실적', cls: 'ev-earnings', dot: '#16a34a' },
  us_earnings: { label: '美실적', cls: 'ev-earnings', dot: '#16a34a' },
  ir: { label: 'IR', cls: 'ev-meeting', dot: '#3182f6' },
  ipo: { label: '공모청약', cls: 'ev-ipo', dot: '#4b3bf5' },
  listing: { label: '신규상장', cls: 'ev-listing', dot: '#059669' },
  dividend: { label: '배당', cls: 'ev-dividend', dot: '#b45309' },
  bonus: { label: '무상증자', cls: 'ev-bonus', dot: '#059669' },
  meeting: { label: '주총', cls: 'ev-meeting', dot: '#3182f6' },
  capdec: { label: '감자', cls: 'ev-capdec', dot: '#7c3aed' },
  merger: { label: '합병·분할', cls: 'ev-merger', dot: '#7c3aed' },
}
const SCOPES = [
  { id: 'all', label: '전체' },
  { id: 'economy', label: '경제·행사' },
  { id: 'earnings', label: '실적' },
  { id: 'market', label: '공모·휴장' },
  { id: 'stock', label: '종목' },
]
const DAYS = ['일', '월', '화', '수', '목', '금', '토']

// 중요 일정: 시장 전체가 움직일 수 있는 일정만 (금리·휴장·만기·주요 물가·고용 지표·대형주 실적)
const KEY_MACRO = /CPI|소비자물가|고용보고서|PCE|GDP|금융통화위원회|금통위/
const KEY_US = /\b(NVDA|AVGO|MU|ORCL|AAPL|MSFT|GOOGL|AMZN|META|TSLA|TSM|AMD)\b/
const KEY_KR = new Set(['005930', '000660', '373220', '207940', '005380', '000270', '068270', '035420', '012450', '005490'])
export const isKey = (e) => ['rate', 'holiday', 'expiry'].includes(e.type)
  || (e.type === 'macro' && KEY_MACRO.test(e.title))
  || (e.type === 'us_earnings' && KEY_US.test(e.detail || ''))
  || (e.type === 'earnings' && KEY_KR.has(e.code))

// 달력 칸에 넣을 짧은 이름 (칸이 좁아 3~4글자)
function shortLabel(e) {
  if (e.type === 'holiday') return '휴장'
  if (e.type === 'expiry') return e.title.includes('동시') ? '동시만기' : '만기'
  if (e.type === 'rate') return /FOMC/.test(e.title) ? 'FOMC' : '금통위'
  if (e.type === 'macro') {
    const m = e.title.match(/CPI|PCE|GDP/)
    if (m) return m[0]
    if (/고용/.test(e.title)) return '고용'
    return '지표'
  }
  return e.title.replace(/ (실적 발표|실적발표).*$/, '').slice(0, 4)
}

// 같은 날 결산배당 기준일이 몰리면(10곳 이상) 칸에 '배당'으로 표시
function dayLabel(list) {
  const keys = list.filter(isKey)
  if (keys.length) return { text: shortLabel(keys.find((e) => e.type === 'holiday') || keys[0]), key: true, more: keys.length - 1 }
  if (list.filter((e) => e.type === 'dividend').length >= 10) return { text: '배당', key: false, more: 0 }
  return null
}

// 중요 일정을 위로
const keyFirst = (events) => [...events].sort((a, b) => isKey(b) - isKey(a))
const iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
const fmtDay = (s) => {
  const d = new Date(s + 'T00:00:00')
  return `${d.getMonth() + 1}월 ${d.getDate()}일 (${DAYS[d.getDay()]})`
}

export function EventRows({ events, showName = true }) {
  const { stockList } = useMarket()
  // KIND처럼 회사명만 오는 일정은 종목 목록에서 코드를 찾아 연결
  const byName = useMemo(() => new Map(stockList.map(([code, name]) => [name, code])), [stockList])
  return (
    <div className="card list">
      {events.map((e, i) => {
        const t = EVENT_TYPES[e.type] || { label: e.type, cls: '' }
        const code = e.code || (e.name && byName.get(e.name))
        const clickable = showName && code && /^[0-9A-Z]{6}$/.test(code)
        const Row = clickable ? 'button' : 'div'
        return (
          <Row key={i} className={`cal-row${isKey(e) ? ' key' : ''}`} onClick={clickable ? () => go(`/stock/${code}`) : undefined}>
            <span className={`ev-type ${t.cls}`}>{t.label}</span>
            <span className="cal-main">
              <b>{isKey(e) && <em className="key-badge">중요</em>}{e.title}</b>
              {e.detail && <small>{e.detail}</small>}
            </span>
          </Row>
        )
      })}
    </div>
  )
}

// 달력(월) 보기: 날짜별 점 표시, 누르면 그날 일정
function MonthGrid({ events, today, selected, onSelect }) {
  const [cursor, setCursor] = useState(() => new Date(today.slice(0, 7) + '-01T00:00:00'))
  const byDate = useMemo(() => {
    const m = {}
    for (const e of events) (m[e.date] ||= []).push(e)
    return m
  }, [events])
  const y = cursor.getFullYear(), mo = cursor.getMonth()
  const first = new Date(y, mo, 1)
  const cells = []
  for (let i = 0; i < first.getDay(); i++) cells.push(null)
  for (let d = 1; d <= new Date(y, mo + 1, 0).getDate(); d++) cells.push(new Date(y, mo, d))
  const move = (n) => setCursor(new Date(y, mo + n, 1))
  return (
    <div className="card month">
      <div className="month-head">
        <button className="icon-btn" onClick={() => move(-1)} aria-label="이전 달">‹</button>
        <b>{y}년 {mo + 1}월</b>
        <button className="icon-btn" onClick={() => move(1)} aria-label="다음 달">›</button>
      </div>
      <div className="month-grid">
        {DAYS.map((d, i) => <span key={d} className={`dow ${i === 0 ? 'sun' : i === 6 ? 'sat' : ''}`}>{d}</span>)}
        {cells.map((d, i) => {
          if (!d) return <span key={`e${i}`} />
          const k = iso(d)
          const list = byDate[k] || []
          const dots = [...new Set(list.map((e) => EVENT_TYPES[e.type]?.dot || '#999'))].slice(0, 3)
          const label = dayLabel(list)
          const cls = ['day', k === today ? 'today' : '', k === selected ? 'sel' : '', d.getDay() === 0 ? 'sun' : d.getDay() === 6 ? 'sat' : '', list.some((e) => e.type === 'holiday') ? 'closed' : '', label?.key ? 'has-key' : ''].join(' ')
          return (
            <button key={k} className={cls} onClick={() => onSelect(k === selected ? null : k)} aria-label={`${k} 일정 ${list.length}건${label?.key ? ', 중요 일정 있음' : ''}`}>
              <span>{d.getDate()}</span>
              {label ? <em className={`day-label${label.key ? ' key' : ''}`}>{label.text}{label.more > 0 && <sup>+{label.more}</sup>}</em>
                : <i className="dots">{dots.map((c) => <b key={c} style={{ background: c }} />)}</i>}
              {list.length > 0 && <small className="day-count">{list.length}</small>}
            </button>
          )
        })}
      </div>
    </div>
  )
}

export default function Calendar() {
  const [events, setEvents] = useState(() => getCalendar.peek()?.events || null)
  const [filter, setFilter] = useState('all')
  const [scope, setScope] = useState('all')
  const [view, setView] = useState(() => { try { return localStorage.getItem('drm.calView') || 'list' } catch { return 'list' } })
  const [selected, setSelected] = useState(() => iso(new Date()))   // 달력을 열면 오늘 일정이 바로 보이게
  const changeView = (v) => { setView(v); if (v === 'month') track('calendar_month'); try { localStorage.setItem('drm.calView', v) } catch {} }

  useEffect(() => {
    let alive = true
    getCalendar().then((d) => alive && setEvents(d.events || [])).catch(() => alive && setEvents((e) => e || []))
    return () => { alive = false }
  }, [])

  const today = iso(new Date())
  const scoped = useMemo(() => (events || []).filter((e) => scope === 'all' || e.scope === scope), [events, scope])
  const list = useMemo(() => (filter === 'all' ? scoped : filter === 'key' ? scoped.filter(isKey) : scoped.filter((e) => e.type === filter)), [scoped, filter])
  const groups = useMemo(() => {
    const map = new Map()
    for (const e of list) {
      if (!map.has(e.date)) map.set(e.date, [])
      map.get(e.date).push(e)
    }
    return [...map.entries()]
  }, [list])
  const counts = useMemo(() => {
    const c = {}
    for (const e of scoped) c[e.type] = (c[e.type] || 0) + 1
    return c
  }, [scoped])

  if (events === null) return <Skeleton rows={6} />
  const dayEvents = selected ? list.filter((e) => e.date === selected) : []
  return (
    <>
      <div className="cal-tools">
        <div className="segmented small" role="tablist">
          {SCOPES.map((s) => (
            <button key={s.id} role="tab" aria-selected={scope === s.id} className={scope === s.id ? 'on' : ''}
              onClick={() => { setScope(s.id); setFilter('all') }}>{s.label}</button>
          ))}
        </div>
        <button className="view-toggle" onClick={() => changeView(view === 'list' ? 'month' : 'list')}>
          {view === 'list' ? '달력 보기' : '목록 보기'}
        </button>
      </div>
      <div className="chips wrap" style={{ marginBottom: 12 }}>
        <button className={`chip ${filter === 'all' ? 'chip-on' : ''}`} onClick={() => setFilter('all')}>전체 {scoped.length}</button>
        {scoped.some(isKey) && <button className={`chip chip-key ${filter === 'key' ? 'chip-on' : ''}`} onClick={() => setFilter('key')}>중요 {scoped.filter(isKey).length}</button>}
        {Object.entries(EVENT_TYPES).filter(([k]) => counts[k]).map(([k, t]) => (
          <button key={k} className={`chip ${filter === k ? 'chip-on' : ''}`} onClick={() => setFilter(k)}>{t.label} {counts[k]}</button>
        ))}
      </div>
      {view === 'month' ? (
        <>
          <MonthGrid events={list} today={today} selected={selected} onSelect={setSelected} />
          {selected && (
            <section className="cal-day today" style={{ marginTop: 14 }}>
              <h3>{fmtDay(selected)}{selected === today && <span className="cal-today">오늘</span>}</h3>
              {dayEvents.length ? <EventRows events={keyFirst(dayEvents)} /> : <div className="card muted-box">이 날은 등록된 일정이 없습니다</div>}
            </section>
          )}
          {!selected && <p className="page-desc" style={{ marginTop: 10 }}>날짜를 누르면 그날의 일정이 나옵니다. 빨간 글자는 중요 일정, 오른쪽 위 숫자는 그날 일정 수입니다.</p>}
        </>
      ) : !groups.length ? <div className="card muted-box">앞으로 60일 안에 등록된 일정이 없습니다</div> : groups.map(([date, evs]) => (
        <section key={date} className={`cal-day ${date === today ? 'today' : ''}`}>
          <h3>{fmtDay(date)}{date === today && <span className="cal-today">오늘</span>}</h3>
          <EventRows events={keyFirst(evs)} />
        </section>
      ))}
      <p className="page-desc" style={{ marginTop: 10 }}>출처: 미국 연준·BLS·BEA, 한국은행, 산업통상자원부, 한국예탁결제원·한국거래소(한국투자증권 Open API), 금융감독원 DART(국내 실적·IR 공시), Nasdaq(미국 실적). 미국 지표는 미국 날짜 기준이며 한국 시각으로는 밤~새벽입니다. 일정은 각 기관 사정으로 바뀔 수 있습니다.</p>
    </>
  )
}
