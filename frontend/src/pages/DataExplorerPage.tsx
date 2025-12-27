import { useEffect, useMemo, useState } from 'react'

type Market = { market: string }

type Board = { board: string; count: number }

type DataExplorerBootstrap = { markets: Market[]; boards: Board[] }

type Stock = {
    instrument_id: number
    market: string
    exchange: string
    symbol: string
    ts_code?: string | null
    name?: string | null
}

type DailyBarRaw = {
    trade_date: string
    open: number
    high: number
    low: number
    close: number
    volume?: number | null
    turnover?: number | null
}

type StockHistory = {
    instrument_id: number
    rows: DailyBarRaw[]
}

async function fetchJson<T>(url: string): Promise<T> {
    const res = await fetch(url)
    if (!res.ok) {
        const text = await res.text()
        throw new Error(text || `HTTP ${res.status}`)
    }
    return (await res.json()) as T
}

export function DataExplorerPage() {
    const [markets, setMarkets] = useState<string[]>([])
    const [market, setMarket] = useState<string>('')

    const [boards, setBoards] = useState<Board[]>([])
    const [board, setBoard] = useState<string>('')

    const [stocks, setStocks] = useState<Stock[]>([])
    const [stock, setStock] = useState<Stock | null>(null)

    const [history, setHistory] = useState<StockHistory | null>(null)

    const [loading, setLoading] = useState(false)
    const [error, setError] = useState<string | null>(null)

    const stockLabel = useMemo(() => {
        if (!stock) return ''
        const code = stock.ts_code || `${stock.market}:${stock.exchange}:${stock.symbol}`
        const nm = stock.name ? ` ${stock.name}` : ''
        return `${code}${nm}`
    }, [stock])

    useEffect(() => {
        ; (async () => {
            setLoading(true)
            setError(null)
            try {
                const boot = await fetchJson<DataExplorerBootstrap>(
                    `/api/data/bootstrap?market=${encodeURIComponent('CN')}`,
                )
                const list = (boot.markets || []).map((x) => x.market).filter(Boolean)
                setMarkets(list)

                const picked = list.length > 0 ? (list.includes('CN') ? 'CN' : list[0]) : ''
                setMarket(picked)
                setBoards(boot.boards || [])
            } catch (e) {
                setError(e instanceof Error ? e.message : String(e))
            } finally {
                setLoading(false)
            }
        })()
    }, [])

    useEffect(() => {
        if (!market) return
            ; (async () => {
                setLoading(true)
                setError(null)
                setBoards([])
                setBoard('')
                setStocks([])
                setStock(null)
                setHistory(null)
                try {
                    const boot = await fetchJson<DataExplorerBootstrap>(
                        `/api/data/bootstrap?market=${encodeURIComponent(market)}`,
                    )
                    setBoards(boot.boards || [])
                } catch (e) {
                    setError(e instanceof Error ? e.message : String(e))
                } finally {
                    setLoading(false)
                }
            })()
    }, [market])

    async function onPickBoard(b: string) {
        setBoard(b)
        setStocks([])
        setStock(null)
        setHistory(null)
        setLoading(true)
        setError(null)
        try {
            const ss = await fetchJson<Stock[]>(
                `/api/data/stocks?market=${encodeURIComponent(market)}&board=${encodeURIComponent(b)}`,
            )
            setStocks(ss)
        } catch (e) {
            setError(e instanceof Error ? e.message : String(e))
        } finally {
            setLoading(false)
        }
    }

    async function onPickStock(s: Stock) {
        setStock(s)
        setHistory(null)
        setLoading(true)
        setError(null)
        try {
            const h = await fetchJson<StockHistory>(`/api/data/history?instrument_id=${s.instrument_id}&limit=800`)
            setHistory(h)
        } catch (e) {
            setError(e instanceof Error ? e.message : String(e))
        } finally {
            setLoading(false)
        }
    }

    return (
        <div>
            <h1>Data</h1>
            <p>Browse instruments by market and board, then view historical daily bars.</p>

            <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap', alignItems: 'end' }}>
                <label style={{ display: 'grid', gap: 6 }}>
                    <span>Market</span>
                    <select value={market} onChange={(e) => setMarket(e.target.value)} disabled={loading}>
                        <option value="" disabled>
                            Select...
                        </option>
                        {markets.map((m) => (
                            <option key={m} value={m}>
                                {m}
                            </option>
                        ))}
                    </select>
                </label>

                <div style={{ opacity: 0.8 }}>{loading ? 'Loading...' : null}</div>
            </div>

            {error ? <pre style={{ marginTop: 12, color: 'crimson', whiteSpace: 'pre-wrap' }}>{error}</pre> : null}

            <div style={{ display: 'grid', gridTemplateColumns: '220px 1fr', gap: 12, marginTop: 12 }}>
                <div>
                    <h2>Boards</h2>
                    <div style={{ display: 'grid', gap: 6 }}>
                        {boards.map((b) => (
                            <button
                                key={b.board}
                                onClick={() => onPickBoard(b.board)}
                                disabled={loading}
                                style={{
                                    textAlign: 'left',
                                    padding: 8,
                                    border: '1px solid #ddd',
                                    background: b.board === board ? '#eef' : 'white',
                                    cursor: 'pointer',
                                }}
                            >
                                {b.board} ({b.count})
                            </button>
                        ))}
                        {boards.length === 0 && !loading ? <div style={{ opacity: 0.7 }}>No boards</div> : null}
                    </div>
                </div>

                <div>
                    <h2>Stocks</h2>
                    {!board ? (
                        <div style={{ opacity: 0.7 }}>Pick a board</div>
                    ) : stocks.length === 0 && !loading ? (
                        <div style={{ opacity: 0.7 }}>No stocks</div>
                    ) : (
                        <div style={{ maxHeight: 360, overflow: 'auto', border: '1px solid #eee' }}>
                            <table style={{ width: '100%', borderCollapse: 'collapse' }}>
                                <thead>
                                    <tr>
                                        <th style={{ textAlign: 'left', borderBottom: '1px solid #ddd', padding: 8 }}>Code</th>
                                        <th style={{ textAlign: 'left', borderBottom: '1px solid #ddd', padding: 8 }}>Name</th>
                                    </tr>
                                </thead>
                                <tbody>
                                    {stocks.map((s) => {
                                        const code = s.ts_code || `${s.exchange}:${s.symbol}`
                                        const active = stock?.instrument_id === s.instrument_id
                                        return (
                                            <tr
                                                key={s.instrument_id}
                                                onClick={() => onPickStock(s)}
                                                style={{ cursor: 'pointer', background: active ? '#eef' : 'transparent' }}
                                            >
                                                <td style={{ borderBottom: '1px solid #eee', padding: 8 }}>{code}</td>
                                                <td style={{ borderBottom: '1px solid #eee', padding: 8 }}>{s.name || ''}</td>
                                            </tr>
                                        )
                                    })}
                                </tbody>
                            </table>
                        </div>
                    )}

                    <h2 style={{ marginTop: 16 }}>History</h2>
                    {!stock ? (
                        <div style={{ opacity: 0.7 }}>Pick a stock</div>
                    ) : !history ? (
                        <div style={{ opacity: 0.7 }}>Loading history for {stockLabel}...</div>
                    ) : history.rows.length === 0 ? (
                        <div style={{ opacity: 0.7 }}>No daily bars for this instrument</div>
                    ) : (
                        <div style={{ overflowX: 'auto', border: '1px solid #eee' }}>
                            <table style={{ width: '100%', borderCollapse: 'collapse' }}>
                                <thead>
                                    <tr>
                                        <th style={{ textAlign: 'left', borderBottom: '1px solid #ddd', padding: 8 }}>Date</th>
                                        <th style={{ textAlign: 'right', borderBottom: '1px solid #ddd', padding: 8 }}>Open</th>
                                        <th style={{ textAlign: 'right', borderBottom: '1px solid #ddd', padding: 8 }}>High</th>
                                        <th style={{ textAlign: 'right', borderBottom: '1px solid #ddd', padding: 8 }}>Low</th>
                                        <th style={{ textAlign: 'right', borderBottom: '1px solid #ddd', padding: 8 }}>Close</th>
                                        <th style={{ textAlign: 'right', borderBottom: '1px solid #ddd', padding: 8 }}>Volume</th>
                                        <th style={{ textAlign: 'right', borderBottom: '1px solid #ddd', padding: 8 }}>Turnover</th>
                                    </tr>
                                </thead>
                                <tbody>
                                    {history.rows.map((r) => (
                                        <tr key={r.trade_date}>
                                            <td style={{ borderBottom: '1px solid #eee', padding: 8 }}>{r.trade_date}</td>
                                            <td style={{ borderBottom: '1px solid #eee', padding: 8, textAlign: 'right' }}>{r.open}</td>
                                            <td style={{ borderBottom: '1px solid #eee', padding: 8, textAlign: 'right' }}>{r.high}</td>
                                            <td style={{ borderBottom: '1px solid #eee', padding: 8, textAlign: 'right' }}>{r.low}</td>
                                            <td style={{ borderBottom: '1px solid #eee', padding: 8, textAlign: 'right' }}>{r.close}</td>
                                            <td style={{ borderBottom: '1px solid #eee', padding: 8, textAlign: 'right' }}>{
                                                r.volume ?? ''
                                            }</td>
                                            <td style={{ borderBottom: '1px solid #eee', padding: 8, textAlign: 'right' }}>{
                                                r.turnover ?? ''
                                            }</td>
                                        </tr>
                                    ))}
                                </tbody>
                            </table>
                        </div>
                    )}
                </div>
            </div>
        </div>
    )
}
