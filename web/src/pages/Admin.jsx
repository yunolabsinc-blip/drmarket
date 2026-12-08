import { useEffect, useState } from 'react'
import { API_BASE } from '../lib/api'
import { SubBar } from '../components/ui'

const PAGE_NAMES = {
  home: '홈', themes: '전체 테마', theme: '테마 상세', rank: '순위', market: '시장종합',
  'market/news': '뉴스', 'market/calendar': '일정', watch: '관심종목', stock: '종목 화면', index: '지수 화면',
}
const EVENT_NAMES = {
  search: '검색 열기', orderbook: '호가 보기', news_open: '뉴스 요약 펼침', news_link: '기사 원문 이동',
  stock_chip: '뉴스→종목 버튼', ticker_open: '뉴스 띠 누름', chart_period: '차트 기간 변경', theme_open: '테마 열기',
  fav_add: '관심종목 추가', memo_save: '메모 저장', calendar_month: '달력 보기', install: '홈 화면 추가', feedback: '의견 보내기',
}
const KEY = 'drm.adminKey'
const ZONES = [[25, '극도의 공포'], [45, '공포'], [55, '중립'], [75, '탐욕'], [100, '극도의 탐욕']]
const tone = (s) => (s == null ? '' : s < 45 ? 'down' : s > 55 ? 'up' : '')

// 시장 심리 지수 시험판: 0(극도의 공포) ~ 100(극도의 탐욕). 공개 전 관리자만 봄
function Sentiment({ adminKey }) {
  const [d, setD] = useState(null)
  const [err, setErr] = useState('')
  useEffect(() => {
    fetch(`${API_BASE}/api/admin/sentiment`, { headers: { 'X-Admin-Key': adminKey } })
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error('불러오지 못했습니다'))))
      .then(setD).catch((e) => setErr(e.message))
  }, [adminKey])
  return (
    <>
      <h2 className="admin-h">시장 심리 지수 (시험판 · 비공개)</h2>
      {!d ? <p className="muted">{err || '계산하는 중…'}</p> : (
        <div className="card senti">
          <div className="senti-total">
            <span>종합</span>
            <b className={tone(d.score)}>{d.score ?? '-'}</b>
            <em>{d.label}</em>
          </div>
          <div className="senti-bar">
            {ZONES.map(([to, name], i) => <i key={name} style={{ flex: to - (ZONES[i - 1]?.[0] ?? 0) }} title={name} />)}
            {d.score != null && <s style={{ left: `${d.score}%` }} />}
          </div>
          <div className="senti-scale"><span>극도의 공포</span><span>중립</span><span>극도의 탐욕</span></div>
          {Object.entries(d.markets).map(([k, m]) => m && (
            <div key={k} className="senti-mkt">
              <div className="senti-mkt-head"><b>{m.name}</b><span className={tone(m.score)}>{m.score ?? '-'} · {m.label}</span><small>{m.date} 종가 기준</small></div>
              <table className="admin-table">
                <tbody>{m.parts.map((p) => (
                  <tr key={p.key}><td>{p.name}</td><td>{p.value ?? '-'}</td><td className={tone(p.score)}>{p.score ?? (p.pending || '-')}</td></tr>
                ))}</tbody>
              </table>
              <Spark rows={m.history} />
            </div>
          ))}
          <p className="senti-note muted">추세·변동성은 지난 1년 동안의 자기 값과 비교한 백분위(0~100)입니다. 변동성은 클수록 낮은 점수입니다. ADR은 20거래일이 모이면 자동으로 들어가며, 70 이하 0점·130 이상 100점입니다. 아래 선은 최근 60거래일 추이(추세·변동성만)입니다.</p>
        </div>
      )}
    </>
  )
}

function Spark({ rows }) {
  const pts = rows.map((r, i) => r.score == null ? null : `${(i / Math.max(1, rows.length - 1)) * 100},${100 - r.score}`).filter(Boolean)
  if (pts.length < 2) return null
  return (
    <svg className="senti-spark" viewBox="0 0 100 100" preserveAspectRatio="none">
      <line x1="0" x2="100" y1="50" y2="50" />
      <polyline points={pts.join(' ')} />
    </svg>
  )
}

export default function Admin() {
  const [key, setKey] = useState(() => { try { return localStorage.getItem(KEY) || '' } catch { return '' } })
  const [input, setInput] = useState('')
  const [days, setDays] = useState(14)
  const [data, setData] = useState(null)
  const [error, setError] = useState('')

  useEffect(() => {
    if (!key) return
    setError('')
    fetch(`${API_BASE}/api/admin/stats?days=${days}`, { headers: { 'X-Admin-Key': key } })
      .then(async (r) => {
        if (r.status === 401 || r.status === 429) {
          const d = await r.json().catch(() => ({}))
          try { localStorage.removeItem(KEY) } catch {}
          setKey('')
          throw new Error(d.detail || '비밀번호가 올바르지 않습니다.')
        }
        return r.json()
      })
      .then(setData)
      .catch((e) => setError(e.message))
  }, [key, days])

  const save = () => {
    const k = input.replace(/\D/g, '')
    if (k.length !== 6) { setError('숫자 6자리를 입력해 주세요.'); return }
    setInput('')
    try { localStorage.setItem(KEY, k) } catch {}
    setKey(k)
  }

  return (
    <>
      <SubBar title="관리자 · 사용 통계" />
      <main className="page admin">
        <h1 className="page-title">관리자 · 사용 통계</h1>
        {!key ? (
          <div className="card admin-login">
            <p>관리자 비밀번호(숫자 6자리)를 입력하세요. 이 기기에만 저장됩니다.</p>
            <input type="password" inputMode="numeric" pattern="[0-9]*" maxLength={6} autoComplete="off" className="pin-input"
              value={input} onChange={(e) => { setInput(e.target.value.replace(/\D/g, '').slice(0, 6)); setError('') }}
              placeholder="● ● ● ● ● ●" onKeyDown={(e) => e.key === 'Enter' && save()} />
            <button className="btn" onClick={save}>확인</button>
            {error && <p className="fb-msg">{error}</p>}
          </div>
        ) : !data ? <p className="muted">{error || '불러오는 중…'}</p> : (
          <>
            <div className="segmented">
              {[7, 14, 30].map((d) => <button key={d} className={days === d ? 'on' : ''} onClick={() => setDays(d)}>{d}일</button>)}
            </div>
            <div className="admin-kpis">
              <div className="card"><span>방문자 (중복 제외)</span><b>{data.unique_visitors?.toLocaleString()}</b></div>
              <div className="card"><span>화면 조회</span><b>{data.daily?.reduce((s, d) => s + d.views, 0).toLocaleString()}</b></div>
              <div className="card"><span>총 이용 시간</span><b>{Math.round((data.daily?.reduce((s, d) => s + d.minutes, 0) || 0) / 60 * 10) / 10}시간</b></div>
            </div>

            <Sentiment adminKey={key} />

            <h2 className="admin-h">날짜별</h2>
            <div className="card"><table className="admin-table">
              <thead><tr><th>날짜</th><th>방문자</th><th>조회</th><th>이용(분)</th></tr></thead>
              <tbody>{data.daily.map((d) => <tr key={d.date}><td>{d.date.slice(5)}</td><td>{d.visitors}</td><td>{d.views}</td><td>{d.minutes}</td></tr>)}</tbody>
            </table></div>

            <h2 className="admin-h">화면별</h2>
            <div className="card"><table className="admin-table">
              <thead><tr><th>화면</th><th>조회</th><th>이용(분)</th><th>평균(초)</th></tr></thead>
              <tbody>{data.pages.map((p) => <tr key={p.page}><td>{PAGE_NAMES[p.page] || p.page}</td><td>{p.views}</td><td>{p.minutes}</td><td>{p.avg_sec}</td></tr>)}</tbody>
            </table></div>

            <h2 className="admin-h">기능 사용</h2>
            <div className="card"><table className="admin-table">
              <tbody>{Object.entries(data.events).map(([k, v]) => <tr key={k}><td>{EVENT_NAMES[k] || k}</td><td>{v}회</td></tr>)}</tbody>
            </table>{!Object.keys(data.events).length && <p className="muted-box">아직 기록이 없습니다</p>}</div>

            <h2 className="admin-h">받은 의견 ({data.feedback.length})</h2>
            <div className="card list">
              {data.feedback.length ? data.feedback.map((f, i) => (
                <div key={i} className="admin-fb">
                  <span>{f.t.replace('T', ' ').slice(0, 16)}{f.page ? ` · ${PAGE_NAMES[f.page] || f.page}` : ''}{f.contact ? ` · 연락처: ${f.contact}` : ''}</span>
                  <p>{f.text}</p>
                </div>
              )) : <p className="muted-box">아직 받은 의견이 없습니다</p>}
            </div>
            <button className="btn ghost wide-ghost" onClick={() => { try { localStorage.removeItem(KEY) } catch {} ; setKey(''); setData(null) }}>이 기기에서 로그아웃</button>
          </>
        )}
      </main>
    </>
  )
}
