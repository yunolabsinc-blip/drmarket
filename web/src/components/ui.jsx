import { createContext, useContext, useEffect, useState } from 'react'
import { useMarket } from '../lib/store'
import { fmtPrice, fmtRate, fmtTime, marketPhase, tone } from '../lib/format'
import { back, go } from '../lib/router'
import { LogoMark } from './Logo'

// 어느 화면에서든 상단 검색창을 누르면 검색을 연다 (App 이 여는 함수를 넣어 줌)
export const SearchContext = createContext(() => {})

function SearchTrigger() {
  const openSearch = useContext(SearchContext)
  return (
    <button className="search-trigger" onClick={openSearch} aria-label="종목·테마 검색">
      <SearchIcon />
      <span className="st-long">종목명, 종목코드, 테마 검색</span><span className="st-short">종목·테마 검색</span>
    </button>
  )
}

export function TopBar({ onMenu }) {
  return (
    <header className="topbar main">
      <a href="#/" className="topbar-logo" aria-label="닥터마켓 홈"><LogoMark size={28} /><span className="logo-text topbar-word">닥터마켓</span></a>
      <SearchTrigger />
      <button className="icon-btn" onClick={onMenu} aria-label="메뉴"><MenuIcon /></button>
    </header>
  )
}

// 상세 화면 상단: 뒤로 · 검색창 · (오른쪽 버튼). 화면 제목은 본문 첫 줄에 둔다
export function SubBar({ right }) {
  // ESC로 상세 화면 닫기 (입력 중일 때는 제외)
  useEffect(() => {
    const onKey = (e) => {
      if (e.key !== 'Escape') return
      if (['INPUT', 'TEXTAREA'].includes(document.activeElement?.tagName)) {
        document.activeElement.blur()
        return
      }
      back()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])
  return (
    <header className="topbar sub">
      <button className="icon-btn" onClick={back} aria-label="뒤로"><BackIcon /></button>
      <SearchTrigger />
      {right}
    </header>
  )
}

// 1초마다 가는 시계. 장중에 시세가 20초 넘게 안 들어오면 몇 초 전 시세인지 함께 보여 줌
export function StatusLine() {
  const { status, updatedAt, refresh } = useMarket()
  const [now, setNow] = useState(() => new Date())
  useEffect(() => {
    let t
    const tick = () => { setNow(new Date()); t = setTimeout(tick, 1000 - (Date.now() % 1000)) }   // 초가 바뀌는 순간에 맞춤
    tick()
    return () => clearTimeout(t)
  }, [])
  const phase = marketPhase()
  const age = updatedAt ? Math.floor((now - updatedAt) / 1000) : 0
  const stale = phase.key === 'open' && age >= 20 ? ` · ${age < 60 ? `${age}초` : `${Math.floor(age / 60)}분`} 전 시세` : ''
  const label = {
    live: updatedAt ? `${fmtTime(now)}${stale}` : '불러오는 중',
    connecting: '연결 중',
    error: '시세 서버 연결이 원활하지 않습니다',
    demo: '시세 서버 점검 중',
  }[status]
  return (
    <div className="status-line">
      <span className={`phase phase-${phase.key}`}>{phase.label}</span>
      <span className={`status status-${status}`}>{label}</span>
      <button className="text-btn" onClick={refresh}>새로고침</button>
    </div>
  )
}

export const TABS = [
  { id: 'home', path: '/', label: '홈', icon: HomeIcon },
  { id: 'calendar', path: '/market/calendar', label: '일정', icon: CalendarIcon },
  { id: 'rank', path: '/rank', label: '순위', icon: ChartIcon },
  { id: 'market', path: '/market', label: '시장', icon: GlobeIcon },
  { id: 'watch', path: '/watch', label: '관심', icon: StarIcon },
]

// 테마 화면들은 홈 소속, 시장 > 일정은 일정 탭
export const activeTab = (page, param) => (page === 'market' && param === 'calendar' ? 'calendar'
  : ['themes', 'theme'].includes(page) ? 'home' : page)

export function TabBar({ page, param }) {
  const active = activeTab(page, param)
  return (
    <nav className="tabbar" aria-label="주요 메뉴">
      {TABS.map((t) => (
        <a key={t.id} href={`#${t.path}`} className={`tab ${active === t.id ? 'active' : ''}`}>
          <t.icon />
          <span>{t.label}</span>
        </a>
      ))}
    </nav>
  )
}

export function Rate({ value, className = '' }) {
  return <span className={`rate ${tone(value)} ${className}`}>{fmtRate(value)}</span>
}

export function RatePill({ value }) {
  return <span className={`rate-pill ${tone(value)}`}>{fmtRate(value)}</span>
}

// 종목 오른쪽의 작은 십자: 세로선 = 고가~저가, 가로 몸통 = 시가~현재가, 가운데 줄 = 전일 종가
export const crossPct = (s) => {
  const pct = (v) => ((v - s.prev_close) / s.prev_close) * 100
  return { open: pct(s.open), now: pct(s.price), high: pct(Math.max(s.high, s.open, s.price)), low: pct(Math.min(s.low, s.open, s.price)) }
}
export const hasCross = (s) => s.prev_close > 0 && s.open > 0 && s.high > 0 && s.low > 0   // 장 시작 전에는 시가가 없어 그리지 않음

// range를 주지 않으면 종목별 눈금 (작은 등락이 부풀어 보이지 않게 최소 ±3%). 값이 없을 때도 자리는 남겨 목록 숫자가 어긋나지 않게
export function MiniCross({ stock, range }) {
  if (!hasCross(stock)) return <span className="ts-cross ts-none" aria-hidden="true" />
  const { open, now, high, low } = crossPct(stock)
  const r = range || Math.max(3, Math.abs(high), Math.abs(low))
  const y = (p) => Math.round(18.5 - (p / r) * 16)   // 정수 픽셀로 맞춰야 작은 크기에서도 번지지 않음
  let top = y(Math.max(open, now)), bottom = y(Math.min(open, now))
  if (bottom - top < 4) { top = Math.min(33, Math.max(0, Math.round((top + bottom) / 2) - 2)); bottom = top + 4 }   // 몸통은 최소 4px
  const hi = Math.min(y(high), top), lo = Math.max(y(low), bottom)
  return (
    <svg className={`ts-cross ${tone(stock.change_rate)}`} viewBox="0 0 14 37" aria-hidden="true">
      <rect className="ts-slot" width="14" height="37" rx="3" />
      <rect className="ts-zero" y="18" width="14" height="1" />
      <rect x="6" y={hi} width="2" height={lo - hi} fill="currentColor" />
      <rect x="1" y={top} width="12" height={bottom - top} rx="1" fill="currentColor" />
    </svg>
  )
}

// 평일 09:00 전, 오늘 아직 체결이 없는 종목(넥스트레이드 프리마켓에 없는 종목 등)은 0.00% 대신 '9시 시작'
// 08:30~08:40 장전 시간외(전일 종가)만 체결된 경우도 시가가 0이라 여기에 든다
export const beforeOpen = (s) => {
  const p = marketPhase()
  return s.price > 0 && !s.open && !s.change_rate && (p.label === '프리마켓' || p.key === 'pre')
}

export function StockRow({ stock, rank, right, onClick }) {
  const { flash, favorites } = useMarket()
  const f = flash[stock.code]
  return (
    <button className="stock-row" data-stock={stock.code} onClick={onClick || (() => go(`/stock/${stock.code}`))}>
      {rank !== undefined && <span className="rank-no">{rank}</span>}
      <span className="stock-name">
        <b>{stock.name || stock.code}</b>
        {favorites.includes(stock.code) && <span className="fav-dot" aria-label="관심종목">★</span>}
      </span>
      <span className="stock-nums">
        <b className={`price ${f ? `flash-${f}` : ''}`}>{stock.price ? fmtPrice(stock.price) : '—'}</b>
        {right ?? (beforeOpen(stock) ? <span className="rate muted pre-open">9시 시작</span> : <Rate value={stock.change_rate} />)}
      </span>
      <MiniCross stock={stock} />
    </button>
  )
}

export function Section({ title, more, children }) {
  return (
    <section className="section">
      {(title || more) && (
        <div className="section-head">
          <h2>{title}</h2>
          {more && <a href={more.href} className="more" onClick={more.onClick}>{more.label} <ChevronIcon /></a>}
        </div>
      )}
      {children}
    </section>
  )
}

export function Skeleton({ rows = 4 }) {
  return (
    <div className="skeleton-list">
      {Array.from({ length: rows }).map((_, i) => <div key={i} className="skeleton" />)}
    </div>
  )
}

export function Empty({ title, desc, action }) {
  return (
    <div className="empty">
      <b>{title}</b>
      {desc && <p>{desc}</p>}
      {action}
    </div>
  )
}

export function Disclaimer() {
  return (
    <footer className="disclaimer">
      <p>
        닥터마켓의 시세·테마 정보는 투자 판단을 돕기 위한 참고 자료이며 특정 종목의 매수·매도를 권유하지 않습니다.
        시세는 지연되거나 오류가 있을 수 있고, 투자에 대한 판단과 결과의 책임은 이용자 본인에게 있습니다.
      </p>
      <p>시세 출처: 한국투자증권 Open API · KRX·넥스트레이드(NXT) 통합 시세 (순위 포함) · 테마 분류: 닥터마켓 자체 분류</p>
      <p className="copyright">© {new Date().getFullYear()} 유노랩스</p>
    </footer>
  )
}

// ── 아이콘 (stroke 기반, currentColor) ──
const I = ({ children, size = 22 }) => (
  <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9"
    strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{children}</svg>
)
export function CalendarIcon() { return <I><rect x="3" y="5" width="18" height="16" rx="2.5" /><path d="M3 10h18M8 3v4M16 3v4" /></I> }
export function MenuIcon() { return <I><path d="M4 7h16M4 12h16M4 17h16" /></I> }
export function GlobeIcon() { return <I><circle cx="12" cy="12" r="9" /><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18" /></I> }
export function SearchIcon() { return <I><circle cx="11" cy="11" r="7" /><path d="m20 20-3.5-3.5" /></I> }
export function BackIcon() { return <I><path d="m15 18-6-6 6-6" /></I> }
export function ChevronIcon() { return <I size={16}><path d="m9 18 6-6-6-6" /></I> }
export function ExternalIcon() { return <I size={16}><path d="M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5" /></I> }
export function CloseIcon() { return <I><path d="M18 6 6 18M6 6l12 12" /></I> }
export function HomeIcon() { return <I><path d="M3 10.5 12 3l9 7.5V20a1 1 0 0 1-1 1h-5v-6H9v6H4a1 1 0 0 1-1-1z" /></I> }
export function GridIcon() { return <I><rect x="3" y="3" width="7" height="7" rx="1.5" /><rect x="14" y="3" width="7" height="7" rx="1.5" /><rect x="3" y="14" width="7" height="7" rx="1.5" /><rect x="14" y="14" width="7" height="7" rx="1.5" /></I> }
export function ChartIcon() { return <I><path d="M4 20V10M10 20V4M16 20v-7M22 20H2" /></I> }
export function StarIcon({ filled }) {
  return <I><path d="m12 3 2.7 5.6 6.1.9-4.4 4.3 1 6.1L12 17l-5.4 2.9 1-6.1L3.2 9.5l6.1-.9z" fill={filled ? 'currentColor' : 'none'} /></I>
}
