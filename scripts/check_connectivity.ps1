param(
    [string]$User = "arunabh"
)

$Nodes = @(
    @{ID="node1"; IP="192.168.56.101"},
    @{ID="node2"; IP="192.168.56.102"},
    @{ID="node3"; IP="192.168.56.103"}
)

Write-Host ""
Write-Host "==========================================" -ForegroundColor Cyan
Write-Host "  SSH Connectivity Check  (user: $User)" -ForegroundColor Cyan
Write-Host "==========================================" -ForegroundColor Cyan

$allOK = $true

foreach ($node in $Nodes) {
    Write-Host ""
    Write-Host "  Testing $($node.ID) @ $($node.IP) ..." -NoNewline

    $result = ssh -o StrictHostKeyChecking=no -o ConnectTimeout=5 "${User}@$($node.IP)" "echo SSH_OK ; uname -r ; python3 --version ; free -h | grep Mem" 2>&1

    if ($result -match "SSH_OK") {
        Write-Host " OK" -ForegroundColor Green
        $result | ForEach-Object {
            if ($_ -notmatch "SSH_OK") {
                Write-Host "       $_" -ForegroundColor DarkGray
            }
        }
    } else {
        Write-Host " FAILED" -ForegroundColor Red
        Write-Host "       $result" -ForegroundColor Red
        $allOK = $false
    }
}

Write-Host ""
if ($allOK) {
    Write-Host "  All nodes reachable. Ready to deploy!" -ForegroundColor Green
    Write-Host "  Run: .\scripts\deploy.ps1" -ForegroundColor Cyan
} else {
    Write-Host "  Some nodes unreachable. Check SSH config." -ForegroundColor Red
    Write-Host "  Try manually: ssh ${User}@192.168.56.101" -ForegroundColor Yellow
}
Write-Host ""
