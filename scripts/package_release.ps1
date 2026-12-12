param(
    [string]$Tag = 'v1.0.0',
    [string]$Commit = '',
    [string]$OutDir = 'dist',
    [switch]$SkipImages
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

function Get-Sha256([string]$Path) {
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $stream = [System.IO.File]::OpenRead($Path)
    try {
        $bytes = $sha.ComputeHash($stream)
        return (($bytes | ForEach-Object { $_.ToString('x2') }) -join '')
    }
    finally {
        $stream.Dispose()
        $sha.Dispose()
    }
}

$dirty = git status --porcelain
if ($dirty) {
    throw "Working tree is not clean. Commit or stash changes before packaging:`n$dirty"
}

if (-not $Commit) {
    $Commit = (git rev-list -n1 $Tag 2>$null)
}
if (-not $Commit) {
    throw "Cannot resolve tag/commit '$Tag'. Create the tag first."
}

$subject = (git log -1 --format='%s' $Commit)
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

$srcZip = Join-Path $OutDir "$Tag-src.zip"
if (Test-Path $srcZip) { Remove-Item $srcZip -Force }
git archive --format=zip --prefix="$Tag/" -o $srcZip $Commit
if ($LASTEXITCODE -ne 0) { throw "git archive failed" }

$images = @(
    'cs-agent-api',
    'cs-agent-user-ui',
    'cs-agent-service-ui',
    'cs-agent-backstage-ui'
)

$imageInfo = @()
$bundle = Join-Path $OutDir "$Tag-images.tar"
if (-not $SkipImages) {
    foreach ($name in $images) {
        $ref = "${name}:$Tag"
        $id = docker image inspect --format '{{.Id}}' $ref 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $id) {
            throw "Missing image $ref. Build/tag it first or pass -SkipImages."
        }
        $inspect = (docker image inspect $ref | Out-String | ConvertFrom-Json)
        $labels = $inspect[0].Config.Labels
        $revision = $labels.'org.opencontainers.image.revision'
        $version = $labels.'org.opencontainers.image.version'
        $created = $labels.'org.opencontainers.image.created'
        $imageInfo += [ordered]@{ name = $name; reference = $ref; id = $id; version = $version; revision = $revision; created = $created }
    }
    if (Test-Path $bundle) { Remove-Item $bundle -Force }
    $refs = $images | ForEach-Object { "${_}:$Tag" }
    & docker save -o $bundle @refs
    if ($LASTEXITCODE -ne 0) { throw "docker save failed" }
}

$artifacts = @()
$artifacts += [ordered]@{ file = (Split-Path -Leaf $srcZip); bytes = (Get-Item $srcZip).Length; sha256 = (Get-Sha256 $srcZip) }
if (-not $SkipImages) {
    $artifacts += [ordered]@{ file = (Split-Path -Leaf $bundle); bytes = (Get-Item $bundle).Length; sha256 = (Get-Sha256 $bundle) }
}

$manifest = [ordered]@{
    tag = $Tag
    commit = $Commit
    commit_subject = $subject
    created_at = (Get-Date -Format o)
    source_archive = (Split-Path -Leaf $srcZip)
    images = $imageInfo
    artifacts = $artifacts
}
$manifestPath = Join-Path $OutDir "$Tag-manifest.json"
$manifest | ConvertTo-Json -Depth 6 | Set-Content -Path $manifestPath -Encoding UTF8

$sumsPath = Join-Path $OutDir 'SHA256SUMS.txt'
$lines = $artifacts | ForEach-Object { "$($_.sha256)  $($_.file)" }
$lines | Set-Content -Path $sumsPath -Encoding ASCII

Write-Output "Tag:      $Tag"
Write-Output "Commit:   $Commit ($subject)"
Write-Output "OutDir:   $OutDir"
foreach ($a in $artifacts) {
    Write-Output ("Artifact: {0}  {1:N0} bytes  {2}" -f $a.file, $a.bytes, $a.sha256)
}
Write-Output "Manifest: $manifestPath"
Write-Output "Sums:     $sumsPath"
