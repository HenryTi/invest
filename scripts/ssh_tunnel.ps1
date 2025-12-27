param(
  [string]$HostName = "xq.jjol.cn",
  [string]$User = "root",
  [int]$LocalPort = 5433,
  [int]$RemotePort = 5432
)

# Creates a local tunnel:
# localhost:$LocalPort  ->  $HostName:127.0.0.1:$RemotePort
# Keep this window open while you run the backend.
# Tip: each developer can use their own LocalPort (5433, 5434, ...).
# Stop the tunnel by closing this window or pressing Ctrl+C.

$ssh = (Get-Command ssh.exe -ErrorAction SilentlyContinue)?.Source
if (-not $ssh) {
  $candidate = Join-Path $env:WINDIR "System32\OpenSSH\ssh.exe"
  if (Test-Path $candidate) { $ssh = $candidate }
}
if (-not $ssh) {
  throw "ssh.exe not found. Install Windows OpenSSH client or run the tunnel from Git Bash using: ssh -N -L $LocalPort`:127.0.0.1`:$RemotePort $User@$HostName"
}

$args = @(
  "-N",
  "-L",
  "$LocalPort`:127.0.0.1`:$RemotePort",
  "$User@$HostName"
)

Write-Host "Starting SSH tunnel: 127.0.0.1:$LocalPort -> $HostName:127.0.0.1:$RemotePort"
Write-Host "Command: $ssh $($args -join ' ')"
& $ssh @args
