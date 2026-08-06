param(
    [string]$User           = "arunabh",
    [string[]]$NodeIPs      = @("192.168.56.101", "192.168.56.102", "192.168.56.103"),
    [string[]]$NodeIDs      = @("node1", "node2", "node3"),
    [int[]]$NodePorts       = @(8000, 8000, 8000),
    [string]$AggregatorIP   = "192.168.56.101",
    [switch]$SkipCopy,
    [switch]$DryRun
)

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$RemoteDir   = "/home/$User/causal-selfheal"

function Write-Step { Write-Host "`n>> $args" -ForegroundColor Cyan }
function Write-OK   { Write-Host "   [OK] $args" -ForegroundColor Green }
function Write-Warn { Write-Host "   [WARN] $args" -ForegroundColor Yellow }
function Write-Fail { Write-Host "   [FAIL] $args" -ForegroundColor Red }

function Run-SSH {
    param([string]$IP, [string]$Cmd)
    ssh -o StrictHostKeyChecking=no "${User}@${IP}" $Cmd
    return $LASTEXITCODE
}

function Run-SCP {
    param([string]$Src, [string]$Dst)
    scp -r -o StrictHostKeyChecking=no $Src $Dst
}

Write-Host ""
Write-Host "=====================================================" -ForegroundColor Magenta
Write-Host "  Causal Self-Healing OS -- Deployment" -ForegroundColor Magenta
Write-Host "  Nodes : $($NodeIPs -join ', ')" -ForegroundColor Magenta
Write-Host "  User  : $User" -ForegroundColor Magenta
Write-Host "=====================================================" -ForegroundColor Magenta

# Step 1: connectivity test
Write-Step "Step 1: Testing SSH connectivity..."
$unreachable = @()
foreach ($ip in $NodeIPs) {
    $result = ssh -o StrictHostKeyChecking=no -o ConnectTimeout=5 "${User}@${ip}" "echo ok" 2>&1
    if ($result -match "ok") {
        Write-OK "$ip is reachable"
    } else {
        Write-Fail "$ip UNREACHABLE"
        $unreachable += $ip
    }
}
if ($unreachable.Count -gt 0 -and -not $DryRun) {
    Write-Fail "Cannot reach: $($unreachable -join ', '). Fix SSH and retry."
    exit 1
}

# Step 2: copy files
if (-not $SkipCopy) {
    Write-Step "Step 2: Copying project files to all nodes..."
    for ($i = 0; $i -lt $NodeIPs.Count; $i++) {
        $ip = $NodeIPs[$i]
        Write-Host "  Copying to $ip ..." -ForegroundColor DarkGray
        Run-SSH $ip "mkdir -p $RemoteDir" | Out-Null
        Run-SCP "$ProjectRoot\node_agent"    "${User}@${ip}:${RemoteDir}/"
        Run-SCP "$ProjectRoot\fault_injector" "${User}@${ip}:${RemoteDir}/"
        Run-SCP "$ProjectRoot\scripts"        "${User}@${ip}:${RemoteDir}/"
        Write-OK "Copied to $ip"
    }
    Write-Host "  Copying aggregator to $AggregatorIP ..." -ForegroundColor DarkGray
    Run-SCP "$ProjectRoot\aggregator" "${User}@${AggregatorIP}:${RemoteDir}/"
    Write-OK "Aggregator copied to $AggregatorIP"
} else {
    Write-Warn "Skipping file copy (-SkipCopy flag set)"
}

# Step 3: setup node agents
Write-Step "Step 3: Setting up node agents..."
for ($i = 0; $i -lt $NodeIPs.Count; $i++) {
    $ip     = $NodeIPs[$i]
    $nodeId = $NodeIDs[$i]
    $port   = $NodePorts[$i]
    Write-Host "  Setting up $nodeId on $ip (port $port)..." -ForegroundColor DarkGray
    Run-SSH $ip "chmod +x $RemoteDir/scripts/setup_node.sh ; bash $RemoteDir/scripts/setup_node.sh $nodeId $port"
    if ($LASTEXITCODE -eq 0) { Write-OK "$nodeId setup complete" }
    else { Write-Fail "$nodeId setup had errors" }
}

# Step 4: setup aggregator
Write-Step "Step 4: Setting up aggregator on $AggregatorIP..."
Run-SSH $AggregatorIP "chmod +x $RemoteDir/scripts/setup_aggregator.sh ; bash $RemoteDir/scripts/setup_aggregator.sh 9000"
if ($LASTEXITCODE -eq 0) { Write-OK "Aggregator setup complete" }
else { Write-Fail "Aggregator setup had errors" }

# Step 5: health checks
Write-Step "Step 5: Running health checks (waiting 5s for services to start)..."
Start-Sleep -Seconds 5
foreach ($ip in $NodeIPs) {
    try {
        $resp = Invoke-RestMethod "http://${ip}:8000/health" -TimeoutSec 5 -ErrorAction Stop
        Write-OK "Node $($resp.node_id) @ $ip  collector=$($resp.collector_type)  scorer_ready=$($resp.scorer_ready)"
    } catch {
        Write-Warn "Node $ip /health not responding yet (may still be starting)"
    }
}
try {
    $aggResp = Invoke-RestMethod "http://${AggregatorIP}:9000/health" -TimeoutSec 5 -ErrorAction Stop
    Write-OK "Aggregator @ $AggregatorIP  graph_nodes=$($aggResp.graph_nodes)"
} catch {
    Write-Warn "Aggregator /health not responding yet"
}

# Summary
Write-Host ""
Write-Host "=====================================================" -ForegroundColor Green
Write-Host "  DEPLOYMENT COMPLETE" -ForegroundColor Green
Write-Host "=====================================================" -ForegroundColor Green
Write-Host ""
Write-Host "  Node Agents:" -ForegroundColor Cyan
for ($i = 0; $i -lt $NodeIPs.Count; $i++) {
    Write-Host "    $($NodeIDs[$i])  http://$($NodeIPs[$i]):8000/health"
}
Write-Host ""
Write-Host "  Aggregator API:" -ForegroundColor Cyan
Write-Host "    http://${AggregatorIP}:9000/health"
Write-Host "    http://${AggregatorIP}:9000/graph"
Write-Host "    http://${AggregatorIP}:9000/incidents"
Write-Host ""
Write-Host "  Start Dashboard (run this on Windows):" -ForegroundColor Cyan
Write-Host "    cd dashboard"
Write-Host "    python -m venv .venv ; .venv\Scripts\activate"
Write-Host "    pip install -r requirements.txt"
Write-Host "    python app.py --aggregator http://${AggregatorIP}:9000"
Write-Host "    Open http://localhost:5000"
Write-Host ""
Write-Host "  Inject a fault from node1:" -ForegroundColor Cyan
Write-Host "    ssh ${User}@192.168.56.101"
Write-Host "    cd ~/causal-selfheal/fault_injector"
Write-Host "    python inject.py --archetype memory_leak --duration-sec 120"
Write-Host ""
Write-Host "  Watch aggregator logs:" -ForegroundColor Cyan
Write-Host "    ssh ${User}@192.168.56.101 sudo journalctl -u causal-aggregator -f"
Write-Host "=====================================================" -ForegroundColor Green
Write-Host ""
