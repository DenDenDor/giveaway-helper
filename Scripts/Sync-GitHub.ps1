[CmdletBinding()]
param([switch]$PushPending)

$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$expectedOwner = 'DenDenDor'
$expectedHttps = "https://github.com/$expectedOwner/giveaway-helper"
$expectedSsh = "git@github.com:$expectedOwner/giveaway-helper"
$expectedSshUri = "ssh://git@github.com/$expectedOwner/giveaway-helper"

function Invoke-GitText([string[]]$GitArgs) {
    $out = & git -C $repoRoot @GitArgs 2>&1
    $code = $LASTEXITCODE
    [pscustomobject]@{ Code = $code; Text = (($out | ForEach-Object { "$_" }) -join [Environment]::NewLine).Trim() }
}

$top = Invoke-GitText @('rev-parse', '--show-toplevel')
if ($top.Code -ne 0 -or [IO.Path]::GetFullPath($top.Text).TrimEnd([char[]]@([char]92,[char]47)) -ne $repoRoot.TrimEnd([char[]]@([char]92,[char]47))) {
    throw 'Not running inside this Giveaway_Helper Git root.'
}
$gitDirResult = Invoke-GitText @('rev-parse', '--absolute-git-dir')
if ($gitDirResult.Code -ne 0) { throw 'Cannot locate this repository .git directory.' }
$gitDir = $gitDirResult.Text
$branchResult = Invoke-GitText @('symbolic-ref', '--quiet', '--short', 'HEAD')
if ($branchResult.Code -ne 0) { throw 'Detached HEAD: refusing to push.' }
$branch = $branchResult.Text
$headResult = Invoke-GitText @('rev-parse', 'HEAD')
if ($headResult.Code -ne 0) { throw 'No local commit exists yet.' }
$localSha = $headResult.Text
$remoteResult = Invoke-GitText @('remote', 'get-url', 'origin')
if ($remoteResult.Code -ne 0) { throw 'Remote origin is missing.' }
$remoteUrl = $remoteResult.Text -replace '\.git$', ''
if ($remoteUrl -notin @($expectedHttps, $expectedSsh, $expectedSshUri)) {
    throw 'Origin does not match the configured private Giveaway_Helper repository.'
}
if (-not (Test-Path -LiteralPath (Join-Path $repoRoot 'Run_Helper.ahk')) -or
    -not (Test-Path -LiteralPath (Join-Path $repoRoot 'Scripts\python\01_link_scanner.py')) -or
    -not (Test-Path -LiteralPath (Join-Path $repoRoot 'PATCH_MANIFEST.md'))) {
    throw 'Giveaway_Helper project identity check failed.'
}

$logPath = Join-Path $gitDir 'push-status.log'
function Write-PushStatus([string]$Status, [string]$Reason) {
    $line = '{0} branch={1} commit={2} status={3} reason={4}' -f (Get-Date -Format o), $branch, $localSha, $Status, $Reason
    Add-Content -LiteralPath $logPath -Value $line -Encoding utf8
}
function Pending([string]$Reason) {
    Write-PushStatus 'PUSH_PENDING' $Reason
    Write-Host "PUSH_PENDING: $Reason. Local commit $localSha is preserved."
    exit 2
}

$ref = "refs/heads/$branch"
$remoteList = Invoke-GitText @('ls-remote', '--heads', 'origin', $ref)
if ($remoteList.Code -ne 0) { Pending 'GitHub unreachable or authentication failed' }
$remoteSha = ''
if ($remoteList.Text) { $remoteSha = ($remoteList.Text -split '\s+')[0] }
if ($remoteSha -eq $localSha) {
    Write-PushStatus 'SYNC_OK' 'remote_sha_confirmed'
    Write-Host "SYNC_OK: $branch $localSha"
    exit 0
}
if (-not $PushPending) {
    Pending 'remote SHA differs or branch is not published; rerun with -PushPending to attempt a safe ordinary push'
}

if ($remoteSha) {
    $fetch = Invoke-GitText @('fetch', 'origin', ($ref + ':refs/remotes/origin/' + $branch))
    if ($fetch.Code -ne 0) { Pending 'fetch failed; no local changes made' }
    $remoteTrack = Invoke-GitText @('rev-parse', "refs/remotes/origin/$branch")
    if ($remoteTrack.Code -ne 0) { Pending 'remote tracking ref unavailable' }
    $ancestor = Invoke-GitText @('merge-base', '--is-ancestor', $remoteTrack.Text, $localSha)
    if ($ancestor.Code -ne 0) { Pending 'remote branch is ahead or divergent; manual review required' }
}
$push = Invoke-GitText @('push', '-u', 'origin', 'HEAD')
if ($push.Code -ne 0) { Pending 'ordinary push failed; no force push attempted' }
$confirm = Invoke-GitText @('ls-remote', '--heads', 'origin', $ref)
if ($confirm.Code -ne 0) { Pending 'push ran but remote SHA could not be verified' }
$confirmedSha = ''
if ($confirm.Text) { $confirmedSha = ($confirm.Text -split '\s+')[0] }
if ($confirmedSha -ne $localSha) { Pending 'remote SHA does not match local HEAD' }
Write-PushStatus 'SYNC_OK' 'remote_sha_confirmed'
Write-Host "SYNC_OK: $branch $localSha"
