import { useEffect, useMemo, useState } from 'react'
import { useMarket } from '../lib/store'
import { getMarketNews } from '../lib/api'
import { go } from '../lib/router'
import { fmtRate, tone } from '../lib/format'
import ThemeGrid, { SortToggle, ThemeHeadline, loadThemeView, saveThemeView } from '../components/ThemeGrid'
import ThemeMap from '../components/ThemeMap'
import { useThemeNews } from '../lib/themeNews'
import THEMES from '../data/themes.json'
import { useRanking } from './Rank'
import { fmtWonShort } from '../lib/format'
import { Disclaimer, Empty, RatePill, StatusLine, StockRow, SubBar, beforeOpen } from '../components/ui'

export default function Themes() {
  const [sort, setSort] = useState(loadThemeView)
  const changeSort = (v) => { setSort(v); saveThemeView(v) }
  return (
    <main className="page">
      <h1 className="page-title">실시간 테마</h1>
      <p className="page-desc">{sort === 'map'
        ? '원이 클수록 거래대금이 많고, 색이 진할수록 많이 움직인 테마입니다.'
        : sort === 'value'
          ? '테마 소속 종목의 당일 거래대금 합계 순입니다. 돈이 몰리는 테마가 위에 옵니다.'
          : '테마 소속 종목의 평균 등락률 순입니다.'}</p>
      <StatusLine />
      <SortToggle value={sort} onChange={changeSort} />
      {sort === 'map' ? <ThemeMap /> : <ThemeGrid sort={sort} />}
      <Unthemed />
      <Disclaimer />
    </main>
  )
}

export function ThemeDetail({ id }) {
  const { themes } = useMarket()
  const themeNews = useThemeNews()
  const theme = themes.find((t) => t.id === id)
  const [order, setOrder] = useState(() => { try { return localStorage.getItem(ORDER_KEY) === 'value' ? 'value' : 'rate' } catch { return 'rate' } })
  const pickOrder = (k) => { setOrder(k); try { localStorage.setItem(ORDER_KEY, k) } catch { /* 저장 못 해도 화면은 바뀜 */ } }
  if (!theme) {
    return (
      <>
        <SubBar title="테마" />
        <main className="page"><Empty title="테마를 찾을 수 없습니다" action={<a className="btn" href="#/themes">테마 목록으로</a>} /></main>
      </>
    )
  }
  return (
    <>
      <SubBar title={theme.name} />
      <main className="page">
        <div className="hero">
          <span className="hero-label">{theme.desc}</span>
          <h1 className="stock-title">{theme.name}</h1>
          <ThemeHeadline item={themeNews[theme.id]} large />
          <div className="hero-row">
            <RatePill value={theme.avg} />
            <span className="hero-meta">거래대금 {fmtWonShort(theme.value)} · 상승 {theme.up} · 하락 {theme.down}</span>
          </div>
        </div>
        <div className="theme-list-bar">
          <span className="muted">소속 종목 {theme.stocks.length}개</span>
          <div className="theme-sort" role="tablist" aria-label="정렬">
            {SORTS.map(([k, label]) => (
              <button key={k} role="tab" aria-selected={order === k} className={order === k ? 'on' : ''} onClick={() => pickOrder(k)}>{label}</button>
            ))}
          </div>
        </div>
        <div className="card list">
          {sortStocks(theme.stocks, order).map((s, i) => <StockRow key={s.code} stock={s} rank={i + 1} />)}
        </div>
        <ThemeCandidates theme={theme} />
        <Disclaimer />
      </main>
    </>
  )
}

// 테마 상세는 소속 종목을 모두 보여 준다. 정렬만 고름 (기기에 기억)
const ORDER_KEY = 'drm.themeOrder'
const SORTS = [['rate', '등락률순'], ['value', '거래대금순']]
const sortStocks = (stocks, order) =>
  order === 'value' ? [...stocks].sort((a, b) => (b.trading_value || 0) - (a.trading_value || 0)) : stocks   // 기본은 이미 등락률순

// 후보 종목: 테마 평균·거래대금에는 넣지 않고 따로 보여 준다
// 1) themes.json 의 candidates — 이름 등으로 관련이 있어 보이나 사업 근거를 아직 확인하지 못한 종목
// 2) 오늘 특징주 기사 제목에 테마 검색어와 함께 나온, 테마에 없는 종목 (기사 제목이 근거)
function ThemeCandidates({ theme }) {
  const { findStocks, stockMap, prices, watch } = useMarket()
  const [news, setNews] = useState(() => getMarketNews.peek('feature')?.news || [])
  useEffect(() => {
    let alive = true
    getMarketNews('feature').then((d) => alive && setNews(d.news || [])).catch(() => {})
    return () => { alive = false }
  }, [])

  const members = useMemo(() => new Set(theme.stocks.map((s) => s.code)), [theme.stocks])
  const fromNews = useMemo(() => {
    const out = new Map()   // code → 기사 제목
    for (const n of news) {
      const title = n.title || ''
      if (!(theme.kw || []).some((w) => title.includes(w))) continue
      for (const s of findStocks(title)) if (!members.has(s.code) && !out.has(s.code)) out.set(s.code, title)
    }
    return out
  }, [news, theme.kw, members, findStocks])
  const listed = (theme.candidates || []).filter((c) => !members.has(c) && !fromNews.has(c))
  const codes = [...fromNews.keys(), ...listed]
  const key = codes.join(',')
  useEffect(() => {
    const offs = key.split(',').filter(Boolean).map((c) => watch(c))
    return () => offs.forEach((off) => off())
  }, [key, watch])
  if (!codes.length) return null

  const chip = (code, reason) => {
    const p = prices[code]
    return (
      <button key={code} className="chip stock-chip" data-stock={code} title={reason} onClick={() => go(`/stock/${code}`)}>
        {stockMap[code]?.name || p?.name || code}{p && !beforeOpen(p) && <em className={tone(p.change_rate)}>{fmtRate(p.change_rate)}</em>}
      </button>
    )
  }
  return (
    <section className="theme-cands card">
      <h2>후보 종목 <small>테마 평균에는 넣지 않았습니다</small></h2>
      {fromNews.size > 0 && (
        <>
          <p className="muted">오늘 특징주 기사에 테마와 함께 나온 종목</p>
          <div className="related">{[...fromNews].map(([c, t]) => chip(c, t))}</div>
        </>
      )}
      {listed.length > 0 && (
        <>
          <p className="muted">관련 가능성이 있지만 사업 근거를 확인 중인 종목</p>
          <div className="related">{listed.map((c) => chip(c, '근거 확인 중'))}</div>
        </>
      )}
    </section>
  )
}

// 오늘 상한가(+29.5% 이상)인데 어느 테마에도 없는 종목 → 테마 보강 후보
// 특징주 기사 제목에 이름이 나오면 그 제목과, 제목의 단어로 짐작되는 테마를 함께 보여 준다 (편입은 사람이 근거를 확인한 뒤)
const THEMED = new Set(THEMES.flatMap((t) => t.stocks))
function Unthemed() {
  const { rows } = useRanking('up')
  const [news, setNews] = useState(() => getMarketNews.peek('feature')?.news || [])
  useEffect(() => {
    let alive = true
    getMarketNews('feature').then((d) => alive && setNews(d.news || [])).catch(() => {})
    return () => { alive = false }
  }, [])
  const list = rows.filter((r) => r.change_rate >= 29.5 && !THEMED.has(r.code)).map((r) => {
    const title = news.find((n) => (n.title || '').includes(r.name))?.title
    const guess = title ? THEMES.filter((t) => (t.kw || []).some((w) => title.includes(w))).map((t) => t.name) : []
    return { ...r, title, guess }
  })
  if (!list.length) return null
  return (
    <section className="theme-cands card unthemed">
      <h2>테마에 없는 오늘 상한가 <small>근거를 확인한 뒤 테마에 넣습니다</small></h2>
      {list.map((s) => (
        <button key={s.code} className="unthemed-row" onClick={() => go(`/stock/${s.code}`)}>
          <b>{s.name}</b><em className={tone(s.change_rate)}>{fmtRate(s.change_rate)}</em>
          {s.title && <small className="muted">{s.guess.length ? `${s.guess.join('·')}? · ` : ''}{s.title}</small>}
        </button>
      ))}
    </section>
  )
}
