# =============================================================
# manual_deploy.ps1 — Step-by-step manual deployment guide
# Run this from PowerShell when you can't use SCP directly.
#
# This script PRINTS the exact commands to run — it doesn't
# execute them automatically. Copy-paste each section.
# =============================================================

$User = "arunabh"   # ← CHANGE THIS to your SSH username (ubuntu / vagrant / root)
$Nodes = @(
    @{ID="node1"; IP="192.168.56.101"; Port=8000},
    @{ID="node2"; IP="192.168.56.102"; Port=8000},
    @{ID="node3"; IP="192.168.56.103"; Port=8000}
)
$AggregatorIP = "192.168.56.101"   # node1 also runs aggregator
$ProjectRoot  = Split-Path -Parent $PSScriptRoot

Write-Host ""
Write-Host "══════════════════════════════════════════════════════════" -ForegroundColor Magenta
Write-Host "   MANUAL DEPLOYMENT GUIDE" -ForegroundColor Magenta
Write-Host "   Edit `$User at top of this script if needed (currently: $User)" -ForegroundColor Yellow
Write-Host "══════════════════════════════════════════════════════════" -ForegroundColor Magenta

# ─────────────────────────────────────────────────────────────
Write-Host "`n┌─ STEP 1: Copy files to each node (run in PowerShell) ───" -ForegroundColor Cyan
foreach ($node in $Nodes) {
    Write-Host "`n  # Copy to $($node.ID) ($($node.IP))" -ForegroundColor DarkGray
    Write-Host "  scp -r `"$ProjectRoot\node_agent`" ${User}@$($node.IP):~/causal-selfheal/" -ForegroundColor White
    Write-Host "  scp -r `"$ProjectRoot\fault_injector`" ${User}@$($node.IP):~/causal-selfheal/" -ForegroundColor White
    Write-Host "  scp -r `"$ProjectRoot\scripts`" ${User}@$($node.IP):~/causal-selfheal/" -ForegroundColor White
}
Write-Host "`n  # Copy aggregator to node1 only" -ForegroundColor DarkGray
Write-Host "  scp -r `"$ProjectRoot\aggregator`" ${User}@${AggregatorIP}:~/causal-selfheal/" -ForegroundColor White

# ─────────────────────────────────────────────────────────────
Write-Host "`n┌─ STEP 2: SSH into each node and run setup ─────────────" -ForegroundColor Cyan
foreach ($node in $Nodes) {
    Write-Host "`n  # ── $($node.ID) ($($node.IP)) ──" -ForegroundColor Yellow
    Write-Host "  ssh ${User}@$($node.IP)" -ForegroundColor White
    Write-Host "  # Then inside the VM:" -ForegroundColor DarkGray
    Write-Host "  cd ~/causal-selfheal && bash scripts/setup_node.sh $($node.ID) $($node.Port)" -ForegroundColor Green
}

# ─────────────────────────────────────────────────────────────
Write-Host "`n┌─ STEP 3: Setup aggregator on node1 ────────────────────" -ForegroundColor Cyan
Write-Host "  ssh ${User}@${AggregatorIP}" -ForegroundColor White
Write-Host "  # Then inside the VM:" -ForegroundColor DarkGray
Write-Host "  cd ~/causal-selfheal && bash scripts/setup_aggregator.sh 9000" -ForegroundColor Green

# ─────────────────────────────────────────────────────────────
Write-Host "`n┌─ STEP 4: Start dashboard on THIS machine ───────────────" -ForegroundColor Cyan
Write-Host "  cd `"$ProjectRoot\dashboard`"" -ForegroundColor White
Write-Host "  python -m venv .venv" -ForegroundColor White
Write-Host "  .venv\Scripts\activate" -ForegroundColor White
Write-Host "  pip install -r requirements.txt" -ForegroundColor White
Write-Host "  python app.py --aggregator http://${AggregatorIP}:9000" -ForegroundColor Green
Write-Host "  # Open: http://localhost:5000" -ForegroundColor DarkGray

# ─────────────────────────────────────────────────────────────
Write-Host "`n┌─ STEP 5: Verify everything is running ─────────────────" -ForegroundColor Cyan
foreach ($node in $Nodes) {
    Write-Host "  curl http://$($node.IP):$($node.Port)/health" -ForegroundColor White
}
Write-Host "  curl http://${AggregatorIP}:9000/health" -ForegroundColor White

# ─────────────────────────────────────────────────────────────
Write-Host "`n┌─ STEP 6: Inject a fault (from node1) ──────────────────" -ForegroundColor Cyan
Write-Host "  ssh ${User}@192.168.56.101" -ForegroundColor White
Write-Host "  cd ~/causal-selfheal/fault_injector" -ForegroundColor White
Write-Host "  python inject.py --archetype memory_leak --duration-sec 120" -ForegroundColor Green
Write-Host "  # OR" -ForegroundColor DarkGray
Write-Host "  python inject.py --archetype futex_storm --duration-sec 60 --workers 6" -ForegroundColor Green

# ─────────────────────────────────────────────────────────────
Write-Host "`n┌─ STEP 7: Watch logs in real time ──────────────────────" -ForegroundColor Cyan
Write-Host "  # Node agent logs:" -ForegroundColor DarkGray
Write-Host "  ssh ${User}@192.168.56.101 'sudo journalctl -u causal-node-agent -f'" -ForegroundColor White
Write-Host "  # Aggregator logs:" -ForegroundColor DarkGray
Write-Host "  ssh ${User}@192.168.56.101 'sudo journalctl -u causal-aggregator -f'" -ForegroundColor White

# ─────────────────────────────────────────────────────────────
Write-Host "`n┌─ STEP 8: Score the diagnosis ──────────────────────────" -ForegroundColor Cyan
Write-Host "  cd `"$ProjectRoot\fault_injector`"" -ForegroundColor White
Write-Host "  python score_diagnosis.py --archetype memory_leak --aggregator-url http://${AggregatorIP}:9000" -ForegroundColor Green

Write-Host "`n══════════════════════════════════════════════════════════`n" -ForegroundColor Magenta
