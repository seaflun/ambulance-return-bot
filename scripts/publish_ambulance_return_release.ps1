param(
    [string]$Repository = "seaflun/ambulance-return-bot",
    [string]$Version,
    [string]$TargetCommitish
)

$ErrorActionPreference = "Stop"

$project = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
$resolvedTarget = $TargetCommitish
if ([string]::IsNullOrWhiteSpace($resolvedTarget)) {
    $resolvedTarget = (& git -C $project rev-parse HEAD 2>$null).Trim()
    if ($LASTEXITCODE -ne 0 -or $resolvedTarget -notmatch "^[0-9a-fA-F]{40}$") {
        throw "Could not resolve the current Git commit for the release tag."
    }
}
$TargetCommitish = (& git -C $project rev-parse --verify --end-of-options "$resolvedTarget^{commit}")
if ($LASTEXITCODE -ne 0 -or $TargetCommitish -notmatch "^[0-9a-fA-F]{40}$") {
    throw "Cannot pin the release to a Git commit."
}
$updateDir = Join-Path $project "UPDATE"
$versionPath = Join-Path $updateDir "ambulance-return-version.txt"
$zipPath = Join-Path $updateDir "ambulance-return-public-package.zip"
$shaPath = Join-Path $updateDir "ambulance-return-public-package.zip.sha256.txt"
$updaterPath = Join-Path $updateDir "update_package.ps1"

if ([string]::IsNullOrWhiteSpace($Version)) {
    $Version = (Get-Content -LiteralPath $versionPath -Raw -Encoding UTF8).Trim().TrimStart([char]0xFEFF)
}
if ($Version -notmatch "^\d{4}\.\d{2}\.\d{2}\.\d{4}$") {
    throw "Version must use yyyy.MM.dd.HHmm format. Got: $Version"
}
foreach ($path in @($versionPath, $zipPath, $shaPath, $updaterPath)) {
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
        throw "Missing release asset: $path"
    }
}

& python -X utf8 (Join-Path $PSScriptRoot "verify_system_updates.py") --version $Version --package $zipPath --assets-dir $updateDir --git-ref $TargetCommitish
if ($LASTEXITCODE -ne 0) { throw "System update notes verification failed; release stopped." }

$stageDir = Join-Path ([System.IO.Path]::GetTempPath()) ("ambulance-return-release-" + $Version)
New-Item -ItemType Directory -Force -Path $stageDir | Out-Null
$stagedVersionPath = Join-Path $stageDir "ambulance-return-version.txt"
$stagedZipPath = Join-Path $stageDir "ambulance-return-public-package.zip"
$stagedShaPath = Join-Path $stageDir "ambulance-return-public-package.zip.sha256.txt"
$stagedUpdaterPath = Join-Path $stageDir "update_package.ps1"
Copy-Item -LiteralPath $versionPath -Destination $stagedVersionPath -Force
Copy-Item -LiteralPath $zipPath -Destination $stagedZipPath -Force
Copy-Item -LiteralPath $shaPath -Destination $stagedShaPath -Force
Copy-Item -LiteralPath $updaterPath -Destination $stagedUpdaterPath -Force

& python -X utf8 (Join-Path $PSScriptRoot "verify_system_updates.py") --version $Version --assets-dir $stageDir --git-ref $TargetCommitish
if ($LASTEXITCODE -ne 0) { throw "Staged files changed; release stopped." }

$gh = Get-Command gh -ErrorAction SilentlyContinue
if (-not $gh) {
    throw "GitHub CLI gh is not installed. Install gh and run 'gh auth login' first."
}

$tag = "ambulance-return-$Version"
gh release create $tag $stagedVersionPath $stagedZipPath $stagedShaPath $stagedUpdaterPath --repo $Repository --target $TargetCommitish --title $tag --notes "SinpoSmart - 救災救護Worker 公務電腦使用包 $Version"
if ($LASTEXITCODE -ne 0) { throw "Release creation failed; existing assets were not replaced." }
