<#
  serve.ps1 — start the local search server: serves the generated report AND a
  full-text search API over the claude-indexing FTS5 index. Open the URL it
  prints, then use the "Search" tab. (The "Drive Map" tab works offline too.)

  Examples:
    .\serve.ps1                       # index from $CDM_INDEX_DIR or %SystemDrive%\index_out
    .\serve.ps1 -Index D:\idx         # index elsewhere
    .\serve.ps1 -Port 8800

  Path-independent: resolves the script + report relative to this file.
#>
param(
  [string]$Index,
  [string]$Report = (Join-Path $PSScriptRoot 'report'),
  [int]$Port = 8787,
  [string]$Python = 'python'
)
if (-not $Index) {
  $Index = if ($env:CDM_INDEX_DIR) { $env:CDM_INDEX_DIR } else { Join-Path $env:SystemDrive 'index_out' }
}
& $Python (Join-Path $PSScriptRoot 'src\search_server.py') --index $Index --report $Report --port $Port
