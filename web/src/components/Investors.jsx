import { useEffect, useState } from 'react'
import { getStockInvestors } from '../lib/api'
import { fmtPrice, fmtRate, tone } from '../lib/format'

// 종목별 투자자 매매동향(일별): [통합][KRX][NXT] 구분, 수량/금액 전환
// 줄을 누르면 기관 세부(연기금·투신·금융투자…)와 기타법인을 펼쳐 보여 준다
const MARKETS = [['UN', '통합'], ['J', 'KRX'], ['NX', 'NXT']]
const MAIN = [['individual', '개인'], ['foreign', '외국인'], ['institution', '기관']]
const DETAIL = [['pension', '연기금'], ['trust', '투신'], ['finance', '금융투자'], ['private_fund', '사모'],
  ['insurance', '보험'], ['bank', '은행'], ['etc_corp', '기타법인']]
const MKT_KEY = 'drm.invMkt'
const UNIT_KEY = 'drm.invUnit'
const load = (k, ok, d) => { try { const v = localStorage.getItem(k); return ok.includes(v) ? v : d } catch { return d } }
const save = (k, v) => { try { localStorage.setItem(k, v) } catch { /* 저장 못 해도 화면은 바뀜 */ } }

const sign = (n) => (n > 0 ? '+' : n < 0 ? '-' : '')
// 수량: 1만 주 미만은 그대로, 그 위는 만·억 주
export function fmtQty(n) {
  if (!n) return '0'
  const a = Math.abs(n)
  if (a < 10000) return sign(n) + a.toLocaleString('ko-KR')
  if (a < 1e5) return sign(n) + (a / 1e4).toFixed(1).replace(/\.0$/, '') + '만'
  if (a < 99995000) return sign(n) + Math.round(a / 1e4).toLocaleString('ko-KR') + '만'   // 9,999만까지 (반올림해 10,000만이 되면 1억으로)
  return sign(n) + (a / 1e8).toFixed(1).replace(/\.0$/, '') + '억'
}
// 금액(원): 억 원 단위 (1억 미만은 백만 원)
export function fmtAmt(n) {
  if (!n) return '0'
  const a = Math.abs(n)
  if (a < 1e8) return sign(n) + Math.round(a / 1e6) + '백만'
  if (a < 1e10) return sign(n) + (a / 1e8).toFixed(1).replace(/\.0$/, '') + '억'
  if (a < 99995e7) return sign(n) + Math.round(a / 1e8).toLocaleString('ko-KR') + '억'
  return sign(n) + (a / 1e12).toFixed(2).replace(/\.?0+$/, '') + '조'
}

const cache = new Map()

export default function Investors({ code }) {
  const [market, setMarket] = useState(() => load(MKT_KEY, ['UN', 'J', 'NX'], 'UN'))
  const [unit, setUnit] = useState(() => load(UNIT_KEY, ['qty', 'amt'], 'qty'))
  const key = `${code}:${market}`
  const [data, setData] = useState(() => cache.get(key) || null)
  const [failed, setFailed] = useState(false)
  const [open, setOpen] = useState(null)
  const [count, setCount] = useState(10)

  useEffect(() => {
    let alive = true
    setData(cache.get(key) || null)
    setFailed(false)
    setOpen(null)
    getStockInvestors(code, market)
      .then((d) => { cache.set(key, d); if (alive) setData(d) })
      .catch(() => alive && setFailed(true))
    return () => { alive = false }
  }, [key])

  const pickMarket = (m) => { setMarket(m); save(MKT_KEY, m) }
  const pickUnit = (u) => { setUnit(u); save(UNIT_KEY, u) }
  const fmt = unit === 'qty' ? fmtQty : fmtAmt
  const val = (day, g) => day[g]?.[unit] ?? 0

  const days = data?.days || []
  const hasDetail = data?.detail !== false
  const sum = (n, g) => days.slice(0, n).reduce((s, d) => s + val(d, g), 0)

  let body
  if (!data && !failed) body = <div className="skeleton chart-skel" />
  else if (failed && !data) body = <p className="muted inv-empty">투자자 동향을 불러오지 못했습니다</p>
  else if (!data.available || !days.length) {
    body = <p className="muted inv-empty">{market !== 'NX' ? '투자자 동향 자료가 없습니다'
      : data?.basis === 'after_close' ? '넥스트레이드 투자자 자료는 매일 15:40 이후에 제공됩니다'
        : '넥스트레이드에서 거래되지 않는 종목입니다'}</p>
  } else {
    body = (
      <>
        <div className="inv-sum">
          {[[5, '5일'], [20, '20일']].map(([n, label]) => (
            <div key={n} className="inv-sum-row">
              <small>최근 {label} 누적</small>
              {MAIN.map(([g, name]) => {
                const v = sum(n, g)
                return <span key={g}><em>{name}</em><b className={tone(v)}>{fmt(v)}</b></span>
              })}
            </div>
          ))}
        </div>
        <div className="inv-row inv-head"><span>일자</span><span>종가</span>{MAIN.map(([g, name]) => <span key={g}>{name}</span>)}</div>
        {days.slice(0, count).map((d) => (
          <div key={d.date} className={`inv-item${open === d.date ? ' open' : ''}`}>
            <button className="inv-row" onClick={() => hasDetail && setOpen(open === d.date ? null : d.date)} aria-expanded={hasDetail ? open === d.date : undefined}>
              <span>{d.date.slice(4, 6)}.{d.date.slice(6)}</span>
              <span className={`inv-close ${tone(d.rate)}`}><b>{fmtPrice(d.close)}</b><small>{fmtRate(d.rate)}</small></span>
              {MAIN.map(([g]) => <b key={g} className={tone(val(d, g))}>{fmt(val(d, g))}</b>)}
            </button>
            {hasDetail && open === d.date && (
              <div className="inv-detail">
                {DETAIL.map(([g, name]) => (
                  <span key={g}><em>{name}</em><b className={tone(val(d, g))}>{fmt(val(d, g))}</b></span>
                ))}
              </div>
            )}
          </div>
        ))}
        {count < days.length && <button className="more daily-more" onClick={() => setCount((n) => n + 10)}>더 보기</button>}
      </>
    )
  }

  return (
    <div className="investors">
      <div className="inv-bar">
        <div className="inv-tabs" role="tablist" aria-label="거래소">
          {MARKETS.map(([m, label]) => (
            <button key={m} role="tab" aria-selected={market === m} className={market === m ? 'on' : ''} onClick={() => pickMarket(m)}>{label}</button>
          ))}
        </div>
        <div className="inv-tabs sm" role="tablist" aria-label="단위">
          <button role="tab" aria-selected={unit === 'qty'} className={unit === 'qty' ? 'on' : ''} onClick={() => pickUnit('qty')}>수량</button>
          <button role="tab" aria-selected={unit === 'amt'} className={unit === 'amt' ? 'on' : ''} onClick={() => pickUnit('amt')}>금액</button>
        </div>
      </div>
      {body}
      <p className="inv-note muted">순매수 기준{unit === 'qty' ? '(주)' : '(원)'} · {hasDetail ? '줄을 누르면 기관 세부(연기금·투신 등)' : `${market === 'UN' ? '지금은 KRX 기준 · ' : ''}오늘 자료·NXT 합산·기관 세부는 15:40 이후`}</p>
    </div>
  )
}
