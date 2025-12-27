import { Link } from 'react-router-dom'

export function Home() {
    return (
        <div>
            <h1>China Stock Analysis MVP</h1>
            <p>
                Use the SMA page to fetch A-share daily bars (via backend) and compute a simple moving average.
            </p>
            <p>
                Go to <Link to="/data">Data Management</Link> to configure scheduled imports and view coverage.
            </p>
        </div>
    )
}
