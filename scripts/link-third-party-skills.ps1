# link-third-party-skills.ps1 — link third-party skill folders into this repo's skills\.
$ErrorActionPreference = 'Stop'

$repoRoot = Split-Path $PSScriptRoot -Parent
$thirdParty = Join-Path $repoRoot 'third_party'
$destRoot = Join-Path $repoRoot 'skills'

if (-not (Test-Path -LiteralPath $destRoot)) {
    New-Item -ItemType Directory -Force -Path $destRoot | Out-Null
    Write-Host "Created: $destRoot"
}

if (-not (Test-Path -LiteralPath $thirdParty)) {
    Write-Host "No third_party directory found - nothing to link."
    exit 0
}

$thirdPartyFull = (Resolve-Path -LiteralPath $thirdParty).Path.TrimEnd('\')
$seen = @{}
$linked = 0
$skipped = 0

function Get-LinkTargetFull {
    param([string]$Path)
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if (-not $item) { return $null }
    if ($item.LinkType -ne 'Junction' -and $item.LinkType -ne 'SymbolicLink') { return $null }
    $target = if ($item.Target -is [string]) { $item.Target } else { $item.Target[0] }
    try {
        return (Resolve-Path -LiteralPath $target).Path
    } catch {
        return $null
    }
}

function Test-ManagedThirdPartySkillLink {
    param(
        [string]$Path,
        [string]$ThirdPartyFull
    )
    $target = Get-LinkTargetFull -Path $Path
    if (-not $target) { return $false }
    if (-not $target.StartsWith($ThirdPartyFull + '\', [System.StringComparison]::OrdinalIgnoreCase)) {
        return $false
    }
    return (Test-Path -LiteralPath (Join-Path $target 'SKILL.md'))
}

function Remove-LinkDirectory {
    param([string]$Path)
    $item = Get-Item -LiteralPath $Path -Force
    if ($item.PSIsContainer -and $env:OS -eq 'Windows_NT') {
        cmd.exe /c "rmdir `"$Path`"" | Out-Null
    } else {
        Remove-Item -LiteralPath $Path -Force
    }
}

function New-SkillDirectoryLink {
    param(
        [string]$LinkPath,
        [string]$TargetPath
    )
    if ($env:OS -eq 'Windows_NT') {
        try {
            New-Item -ItemType Junction -Path $LinkPath -Target $TargetPath -Force | Out-Null
            return 'junction'
        } catch {
            Write-Verbose "Junction unavailable for $LinkPath. Trying a symbolic link."
        }
    }
    New-Item -ItemType SymbolicLink -Path $LinkPath -Target $TargetPath -Force | Out-Null
    return 'symlink'
}

function Add-ThirdPartySkill {
    param([System.IO.DirectoryInfo]$Skill, [string]$name)

        $skillMd = Join-Path $skill.FullName 'SKILL.md'
        if (-not (Test-Path -LiteralPath $skillMd)) { return }

        $srcFull = (Resolve-Path -LiteralPath $skill.FullName).Path
        $dest = Join-Path $destRoot $name

        if ($seen.ContainsKey($name)) {
            Write-Host "WARN: duplicate third-party skill name '$name'; keeping the first match."
            $script:skipped += 1
            return
        }
        $seen[$name] = $true

        if (Test-Path -LiteralPath $dest) {
            $item = Get-Item -LiteralPath $dest -Force
            if ($item.LinkType -eq 'Junction' -or $item.LinkType -eq 'SymbolicLink') {
                $current = Get-LinkTargetFull -Path $dest
                if ($current -and $current -ieq $srcFull) {
                    Write-Host "OK (unchanged): skills/$name"
                    $script:linked += 1
                    return
                }
                if (Test-ManagedThirdPartySkillLink -Path $dest -ThirdPartyFull $thirdPartyFull) {
                    Remove-LinkDirectory -Path $dest
                    Write-Host "Refreshed managed link: skills/$name"
                } else {
                    Write-Host "WARN: refusing to overwrite non-managed link: skills/$name"
                    $script:skipped += 1
                    return
                }
            } else {
                Write-Host "WARN: refusing to overwrite local skill or file: skills/$name"
                $script:skipped += 1
                return
            }
        }

        $kind = New-SkillDirectoryLink -LinkPath $dest -TargetPath $srcFull
        Write-Host "Linked: skills/$name ($kind)"
        $script:linked += 1
}

$python = Get-Command python3, python -CommandType Application -ErrorAction SilentlyContinue |
    Where-Object { $_.Source -notlike '*\WindowsApps\*' } | Select-Object -First 1
if (-not $python) { throw 'Python 3 is required to select the configured skills.' }
$plan = & $python.Source (Join-Path $PSScriptRoot 'skill-scan.py') --link-plan
if ($LASTEXITCODE -ne 0) { throw 'Cannot select the configured skills.' }
foreach ($row in $plan) {
    $name, $src = $row -split "`t", 2
    $skill = Get-Item -LiteralPath (Join-Path $repoRoot $src) -Force
    Add-ThirdPartySkill -Skill $skill -Name $name
}

if ($linked -eq 0 -and $skipped -eq 0) {
    Write-Host "No third-party skills found under supported third_party layouts."
}
