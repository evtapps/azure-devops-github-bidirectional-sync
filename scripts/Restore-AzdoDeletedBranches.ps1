<#
.SYNOPSIS
    Restores recently deleted branches in an Azure DevOps Git repository.

.DESCRIPTION
    Scans push history within a lookback window, finds ref updates that
    represent branch deletions (newObjectId is all zeros), and recreates
    each branch from the commit it pointed to before deletion.

.EXAMPLE
    ./Restore-AzdoDeletedBranches.ps1 -Organization contoso -Project MyProj `
        -Repository MyRepo -PAT $env:AZDO_PAT -LookbackHours 24 -DryRun
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)][string]$Organization,
    [Parameter(Mandatory=$true)][string]$Project,
    [Parameter(Mandatory=$true)][string]$Repository,
    [Parameter(Mandatory=$true)][string]$PAT,
    [int]$LookbackHours = 48,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
$ZeroSha    = '0000000000000000000000000000000000000000'
$ApiVersion = '7.1'

# URL-encode the project name (handles spaces, e.g. "Example Project")
Add-Type -AssemblyName System.Web
$ProjectEnc = [System.Web.HttpUtility]::UrlPathEncode($Project)
$BaseUrl    = "https://dev.azure.com/$Organization/$ProjectEnc/_apis/git/repositories/$Repository"

$AuthHeader = @{
    Authorization = 'Basic ' + [Convert]::ToBase64String([Text.Encoding]::ASCII.GetBytes(":$PAT"))
}
$FromDate   = (Get-Date).ToUniversalTime().AddHours(-$LookbackHours).ToString("yyyy-MM-ddTHH:mm:ssZ")

# ------------------------------------------------------------------
# 1. List pushes WITH refUpdates inline (paginated)
#    The key fix: searchCriteria.includeRefUpdates=true
# ------------------------------------------------------------------
Write-Host "Fetching pushes since $FromDate..." -ForegroundColor Cyan
$pushes = @()
$skip   = 0
$top    = 200
do {
    $url = "$BaseUrl/pushes" +
           "?searchCriteria.fromDate=$FromDate" +
           "&searchCriteria.includeRefUpdates=true" +
           "&`$top=$top&`$skip=$skip&api-version=$ApiVersion"
    $page    = (Invoke-RestMethod -Uri $url -Headers $AuthHeader -Method Get).value
    $pushes += $page
    $skip   += $top
} while ($page.Count -eq $top)
Write-Host "  $($pushes.Count) pushes returned" -ForegroundColor DarkGray

# ------------------------------------------------------------------
# 2. Find deletions in refUpdates. Keep latest deletion per ref name.
# ------------------------------------------------------------------
$deletions = @{}
foreach ($push in $pushes) {
    if (-not $push.refUpdates) { continue }
    foreach ($ref in $push.refUpdates) {
        if ($ref.newObjectId -eq $ZeroSha -and $ref.name -like 'refs/heads/*') {
            $existing = $deletions[$ref.name]
            if (-not $existing -or [datetime]$push.date -gt [datetime]$existing.Date) {
                $deletions[$ref.name] = [pscustomobject]@{
                    Name        = $ref.name
                    OldObjectId = $ref.oldObjectId
                    Date        = $push.date
                    PushedBy    = $push.pushedBy.displayName
                }
            }
        }
    }
}
Write-Host "Found $($deletions.Count) deletion event(s)" -ForegroundColor Yellow

# ------------------------------------------------------------------
# 3. Skip branches that currently exist (already restored, etc.)
# ------------------------------------------------------------------
$existing = (Invoke-RestMethod -Uri "$BaseUrl/refs?filter=heads&api-version=$ApiVersion" `
                               -Headers $AuthHeader -Method Get).value | ForEach-Object { $_.name }
$toRestore = $deletions.Values |
    Where-Object { $_.Name -notin $existing -and $_.OldObjectId -ne $ZeroSha }

Write-Host "$($toRestore.Count) branch(es) will be restored" -ForegroundColor Cyan
if ($toRestore.Count -eq 0) { return }

$toRestore | Sort-Object Name |
    Format-Table Name, @{N='Commit';E={$_.OldObjectId.Substring(0,8)}}, Date, PushedBy

if ($DryRun) {
    Write-Host "[DryRun] No changes made." -ForegroundColor Magenta
    return
}

# ------------------------------------------------------------------
# 4. Recreate each branch via POST /refs
# ------------------------------------------------------------------
$success = 0; $failed = 0
foreach ($branch in $toRestore) {
    # Build the JSON manually to avoid PS 5.1 vs 7 array-serialization quirks.
    # The /refs endpoint expects a JSON array of GitRefUpdate objects.
    $inner = ConvertTo-Json -InputObject @{
        name        = $branch.Name
        oldObjectId = $ZeroSha
        newObjectId = $branch.OldObjectId
    } -Depth 5 -Compress
    $body = "[$inner]"

    try {
        $result = Invoke-RestMethod -Uri "$BaseUrl/refs?api-version=$ApiVersion" `
                                    -Headers $AuthHeader -Method Post `
                                    -ContentType 'application/json' -Body $body
        if ($result.value[0].success) {
            Write-Host "  OK   $($branch.Name)" -ForegroundColor Green
            $success++
        } else {
            Write-Host "  FAIL $($branch.Name) -> $($result.value[0].customMessage)" -ForegroundColor Red
            $failed++
        }
    } catch {
        Write-Host "  ERR  $($branch.Name) -> $_" -ForegroundColor Red
        $failed++
    }
}
Write-Host ""
Write-Host "Done. Restored: $success, Failed: $failed" -ForegroundColor Cyan