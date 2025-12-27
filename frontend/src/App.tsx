import { Link, Route, Routes } from 'react-router-dom'
import './App.css'
import { Home } from './pages/Home'
import { SmaPage } from './pages/SmaPage'
import { DataManagementPage } from './pages/DataManagementPage'

function App() {
  return (
    <div style={{ maxWidth: 960, margin: '0 auto', padding: 16 }}>
      <header style={{ display: 'flex', gap: 12, alignItems: 'center', marginBottom: 16 }}>
        <strong>Invest MVP</strong>
        <nav style={{ display: 'flex', gap: 12 }}>
          <Link to="/">Home</Link>
          <Link to="/sma">SMA</Link>
          <Link to="/data">Data</Link>
        </nav>
      </header>

      <Routes>
        <Route path="/" element={<Home />} />
        <Route path="/sma" element={<SmaPage />} />
        <Route path="/data" element={<DataManagementPage />} />
      </Routes>
    </div>
  )
}

export default App
