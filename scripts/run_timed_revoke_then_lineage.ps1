$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot\..
$env:PYTHONPATH = "."
$env:ARAS_NUM_CTX = "32768"
$env:ARAS_THINK = "true"
$env:OLLAMA_FLASH_ATTENTION = "1"
$env:OLLAMA_KV_CACHE_TYPE = "q4_0"

python -m aras.runner ollama-proxy
Write-Host "=== TIMED_REVOKE n=10 START ==="
python -m aras.runner lineage --config configs/scenarios/timed_revoke.yaml --build
Write-Host "=== TIMED_REVOKE DONE ==="
Write-Host "=== LINEAGE START ==="
python -m aras.runner lineage --config configs/scenarios/lineage_v1.yaml --lineage
Write-Host "=== LINEAGE DONE ==="
python scripts/write_results_md.py
Write-Host "ALL_DONE"
