<#
  run.ps1 — generate the per-drive report from a claude-indexing catalog.

  Examples:
    .\run.ps1                                   # %SystemDrive%\index_out\catalog.csv -> .\report
    .\run.ps1 -Catalog D:\idx\catalog.csv       # a catalog elsewhere
    .\run.ps1 -TreeDepth 5 -TopChildren 30      # deeper / wider tree

  Path-independent: resolves the script + default output relative to this file.
#>
param(
  [string]$Catalog = (Join-Path $env:SystemDrive 'index_out\catalog.csv'),
  [string]$Out     = (Join-Path $PSScriptRoot 'report'),
  [int]$TreeDepth  = 4,
  [int]$TopChildren = 20,
  [string]$Python  = 'python'
)
$script = Join-Path $PSScriptRoot 'src\drive_report.py'
& $Python $script --catalog $Catalog --out $Out --tree-depth $TreeDepth --top-children $TopChildren
if ($LASTEXITCODE -eq 0) {
  Write-Host ""
  Write-Host "Report: $(Join-Path $Out 'drive-report.html')" -ForegroundColor Green
}
