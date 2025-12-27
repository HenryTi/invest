import { useMemo, useState } from 'react'

type DailyBar = {
    ts_code: string
    trade_date: string
    open: number
    high: number
    low: number
    close: number
    volume?: number | null
    amount?: number | null
}

type SMAResponse = {
    ts_code: string
    window: number
    rows: DailyBar[]
    sma: Array<number | null>
}

type ValuationSnapshot = {
    ts_code: string
    instrument_id: number
    trade_date: string
    close: number | null
    ttm_net_income: number | null
    market_cap: number | null
    pe_ttm: number | null
    dividend_ttm_per_share: number | null
    dividend_yield_ttm: number | null
}

export function SmaPage() {
    const [tsCode, setTsCode] = useState('600519.SH')
    const [window, setWindow] = useState(20)
    const [refresh, setRefresh] = useState(true)
    const [loading, setLoading] = useState(false)
    const [error, setError] = useState<string | null>(null)
    const [data, setData] = useState<SMAResponse | null>(null)

    const [valTradeDate, setValTradeDate] = useState('')
    const [valLoading, setValLoading] = useState(false)
    const [valError, setValError] = useState<string | null>(null)
    const [valData, setValData] = useState<ValuationSnapshot | null>(null)

    const lastRow = useMemo(() => {
        if (!data || data.rows.length === 0) return null
        const i = data.rows.length - 1
        return {
            bar: data.rows[i],
            sma: data.sma[i],
        }
    }, [data])

    async function run() {
        setLoading(true)
        setError(null)
        setData(null)

        try {
            const params = new URLSearchParams({
                ts_code: tsCode,
                window: String(window),
                refresh: String(refresh),
            })

            const resp = await fetch(`/api/sma?${params.toString()}`)
            if (!resp.ok) {
                const text = await resp.text()
                throw new Error(text || `HTTP ${resp.status}`)
            }

            const json = (await resp.json()) as SMAResponse
            setData(json)
        } catch (e) {
            setError(e instanceof Error ? e.message : String(e))
        } finally {
            setLoading(false)
        }
    }

    async function runValuation() {
        setValLoading(true)
        setValError(null)
        setValData(null)

        try {
            const params = new URLSearchParams({ ts_code: tsCode })
            if (valTradeDate.trim()) {
                params.set('trade_date', valTradeDate.trim())
            }

            const resp = await fetch(`/api/valuation/snapshot?${params.toString()}`)
            if (!resp.ok) {
                const text = await resp.text()
                throw new Error(text || `HTTP ${resp.status}`)
            }

            const json = (await resp.json()) as ValuationSnapshot
            setValData(json)
        } catch (e) {
            setValError(e instanceof Error ? e.message : String(e))
        } finally {
            setValLoading(false)
        }
    }

    return (
        <div>
            <h1>SMA</h1>

            <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap', alignItems: 'end' }}>
                <label style={{ display: 'grid', gap: 6 }}>
                    <span>ts_code</span>
                    <input value={tsCode} onChange={(e) => setTsCode(e.target.value)} placeholder="600519.SH" />
                </label>

                <label style={{ display: 'grid', gap: 6 }}>
                    <span>window</span>
                    <input
                        type="number"
                        min={1}
                        max={500}
                        value={window}
                        onChange={(e) => setWindow(Number(e.target.value))}
                    />
                </label>

                <label style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                    <input type="checkbox" checked={refresh} onChange={(e) => setRefresh(e.target.checked)} />
                    refresh (re-fetch & upsert)
                </label>

                <button onClick={run} disabled={loading}>
                    {loading ? 'Loading...' : 'Run'}
                </button>
            </div>

            {error ? (
                <pre style={{ marginTop: 12, color: 'crimson', whiteSpace: 'pre-wrap' }}>{error}</pre>
            ) : null}

            {lastRow ? (
                <div style={{ marginTop: 12 }}>
                    <div>
                        <strong>Latest:</strong> {lastRow.bar.trade_date} close={lastRow.bar.close} sma={lastRow.sma ?? 'n/a'}
                    </div>
                </div>
            ) : null}

            {data ? (
                <div style={{ marginTop: 12 }}>
                    <h2>Rows (latest 200)</h2>
                    <div style={{ overflowX: 'auto' }}>
                        <table>
                            <thead>
                                <tr>
                                    <th>Date</th>
                                    <th>Open</th>
                                    <th>High</th>
                                    <th>Low</th>
                                    <th>Close</th>
                                    <th>SMA</th>
                                </tr>
                            </thead>
                            <tbody>
                                {data.rows.map((r, idx) => (
                                    <tr key={r.trade_date}>
                                        <td>{r.trade_date}</td>
                                        <td>{r.open}</td>
                                        <td>{r.high}</td>
                                        <td>{r.low}</td>
                                        <td>{r.close}</td>
                                        <td>{data.sma[idx] ?? ''}</td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    </div>
                </div>
            ) : null}

            <div style={{ marginTop: 24 }}>
                <h1>Valuation Snapshot</h1>

                <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap', alignItems: 'end' }}>
                    <label style={{ display: 'grid', gap: 6 }}>
                        <span>trade_date (optional, YYYY-MM-DD)</span>
                        <input
                            value={valTradeDate}
                            onChange={(e) => setValTradeDate(e.target.value)}
                            placeholder="2024-12-31"
                        />
                    </label>

                    <button onClick={runValuation} disabled={valLoading}>
                        {valLoading ? 'Loading...' : 'Get valuation'}
                    </button>
                </div>

                {valError ? (
                    <pre style={{ marginTop: 12, color: 'crimson', whiteSpace: 'pre-wrap' }}>{valError}</pre>
                ) : null}

                {valData ? (
                    <div style={{ marginTop: 12 }}>
                        <div style={{ overflowX: 'auto' }}>
                            <table>
                                <tbody>
                                    <tr>
                                        <th style={{ textAlign: 'left' }}>ts_code</th>
                                        <td style={{ textAlign: 'left' }}>{valData.ts_code}</td>
                                    </tr>
                                    <tr>
                                        <th style={{ textAlign: 'left' }}>instrument_id</th>
                                        <td style={{ textAlign: 'left' }}>{valData.instrument_id}</td>
                                    </tr>
                                    <tr>
                                        <th style={{ textAlign: 'left' }}>trade_date</th>
                                        <td style={{ textAlign: 'left' }}>{valData.trade_date}</td>
                                    </tr>
                                    <tr>
                                        <th style={{ textAlign: 'left' }}>close</th>
                                        <td style={{ textAlign: 'left' }}>{valData.close ?? 'n/a'}</td>
                                    </tr>
                                    <tr>
                                        <th style={{ textAlign: 'left' }}>TTM net income</th>
                                        <td style={{ textAlign: 'left' }}>{valData.ttm_net_income ?? 'n/a'}</td>
                                    </tr>
                                    <tr>
                                        <th style={{ textAlign: 'left' }}>market cap</th>
                                        <td style={{ textAlign: 'left' }}>{valData.market_cap ?? 'n/a'}</td>
                                    </tr>
                                    <tr>
                                        <th style={{ textAlign: 'left' }}>PE (TTM)</th>
                                        <td style={{ textAlign: 'left' }}>{valData.pe_ttm ?? 'n/a'}</td>
                                    </tr>
                                    <tr>
                                        <th style={{ textAlign: 'left' }}>dividend TTM per share</th>
                                        <td style={{ textAlign: 'left' }}>{valData.dividend_ttm_per_share ?? 'n/a'}</td>
                                    </tr>
                                    <tr>
                                        <th style={{ textAlign: 'left' }}>dividend yield (TTM)</th>
                                        <td style={{ textAlign: 'left' }}>{valData.dividend_yield_ttm ?? 'n/a'}</td>
                                    </tr>
                                </tbody>
                            </table>
                        </div>

                        <p style={{ marginTop: 8, opacity: 0.8 }}>
                            Note: this reads your ingested tables only. Run the ingestion script first if you see 404.
                        </p>
                    </div>
                ) : null}
            </div>
        </div>
    )
}
