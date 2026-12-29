# sync-third-party-skills.ps1 — initialize/update third-party skill packs, then refresh shared skills links.
param(
    [switch]$Remote,
    [switch]$InstallTools
)

$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path $PSScriptRoot -Parent
$gitmodules = Join-Path $repoRoot '.gitmodules'
$config = Join-Path $repoRoot 'third-party-skills.json'
# Scan new packs and pending gitlink changes, including retries without a pin.
$addedPacks = New-Object System.Collections.Generic.List[string]
$repoName = Split-Path $repoRoot -Leaf
$toolVenvRoot = if ($env:AI_SDLC_KIT_TOOL_VENV_ROOT) {
    $env:AI_SDLC_KIT_TOOL_VENV_ROOT
} else {
    Join-Path (Join-Path ([Environment]::GetFolderPath('UserProfile')) '.venv') $repoName
}

function Get-ToolPath {
    param(
        [string]$Name,
        [string]$Requires
    )
    $cmd = Get-Command $Requires -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }

    $localUnix = Join-Path $toolVenvRoot "$Name/bin/$Requires"
    if (Test-Path -LiteralPath $localUnix) { return $localUnix }

    $localWin = Join-Path $toolVenvRoot "$Name/Scripts/$Requires.exe"
    if (Test-Path -LiteralPath $localWin) { return $localWin }

    return $null
}

function Install-PythonTool {
    param(
        [string]$Name,
        [string]$PythonPackage
    )
    $venv = Join-Path $toolVenvRoot $Name
    $pythonUnix = Join-Path $venv 'bin/python'
    $pythonWin = Join-Path $venv 'Scripts/python.exe'

    if (-not (Test-Path -LiteralPath $pythonUnix) -and -not (Test-Path -LiteralPath $pythonWin)) {
        python -m venv $venv
    }

    $pythonExe = if (Test-Path -LiteralPath $pythonUnix) { $pythonUnix } else { $pythonWin }
    & $pythonExe -m pip install --upgrade pip
    & $pythonExe -m pip install $PythonPackage
}

$pyCmd = $null
foreach ($candidate in @('python3', 'python')) {
    $found = Get-Command $candidate -ErrorAction SilentlyContinue
    if ($found -and $found.Source -notlike '*\WindowsApps\*') { $pyCmd = $candidate; break }
}
$skillScan = Join-Path $PSScriptRoot 'skill-scan.py'

# -Remote pulls unreviewed upstream HEAD, so the scanner must be there before
# anything moves.
if ($Remote) {
    if (-not $pyCmd) { throw '-Remote scans every pack with SkillSpector and needs Python 3; nothing was updated.' }
    & $pyCmd $skillScan --check
    if ($LASTEXITCODE -ne 0) { throw '-Remote scans every pack with SkillSpector before linking; nothing was updated.' }
}

if (Test-Path -LiteralPath $config) {
    $data = Get-Content -LiteralPath $config -Raw | ConvertFrom-Json
    foreach ($pack in $data.packs) {
        $path = [string]$pack.path
        $repo = [string]$pack.repo

        if ($path -notlike 'third_party/*') {
            throw "Invalid third-party path: $path"
        }
        if ($repo -notmatch '^(https?://|git@)') {
            throw "Invalid repo URL for ${path}: $repo"
        }

        $revision = [string]$pack.revision
        if ($revision -and $revision -cnotmatch '^[0-9a-f]{40}$') {
            throw "Expected a full commit ID for $path"
        }
        $target = Join-Path $repoRoot $path
        if (-not (Test-Path -LiteralPath $target)) {
            git -C $repoRoot submodule add $repo $path
            if ($LASTEXITCODE -ne 0) { throw "Cannot add $path" }
            if ($revision) {
                git -C $target checkout --detach $revision
                if ($LASTEXITCODE -ne 0) { throw "Cannot check out $revision" }
                git -C $repoRoot add -- $path
                if ($LASTEXITCODE -ne 0) { throw "Cannot stage $path" }
            }
            $addedPacks.Add($path)
        } else {
            $staged = git -C $repoRoot rev-parse --verify ":$path"
            if ($LASTEXITCODE -ne 0) { throw "Missing staged revision for $path" }
            $committed = git -C $repoRoot rev-parse --verify --quiet "HEAD:$path"
            if ($staged -ne $committed) {
                if ($revision -and $staged -ne $revision) {
                    throw "Staged revision differs from the configured pin for $path"
                }
                $addedPacks.Add($path)
            }
        }
    }

    foreach ($installer in $data.installers) {
        $name = [string]$installer.name
        $requires = [string]$installer.requires
        $pythonPackage = [string]$installer.pythonPackage
        $dest = [string]$installer.dest
        $command = @($installer.command)

        if (-not $name) { throw 'Installer missing name' }
        if (-not $requires) { throw "Installer $name missing requires" }
        if ($dest -notlike 'third_party/*') {
            throw "Invalid installer dest for ${name}: $dest"
        }
        if ($command.Count -eq 0) {
            throw "Installer $name missing command"
        }

        $skillMd = Join-Path (Join-Path (Join-Path $repoRoot $dest) $name) 'SKILL.md'
        if (Test-Path -LiteralPath $skillMd) {
            $linked = Join-Path $repoRoot "skills/$name/SKILL.md"
            if ($InstallTools -or -not (Test-Path -LiteralPath $linked)) {
                $addedPacks.Add('third_party/' + ($dest.Substring('third_party/'.Length) -split '/')[0])
            }
            continue
        }

        $tool = Get-ToolPath -Name $name -Requires $requires
        if (-not $tool) {
            if ($InstallTools -and $pythonPackage) {
                Install-PythonTool -Name $name -PythonPackage $pythonPackage
            }
        }

        $tool = Get-ToolPath -Name $name -Requires $requires
        if (-not $tool) {
            Write-Warning "Skipping installer '$name'; missing command: $requires"
            continue
        }

        Push-Location $repoRoot
        try {
            if ($command[0] -eq $requires) {
                $command[0] = $tool
            } elseif ($command[0] -eq 'python3') {
                if (-not $pyCmd) { throw 'Python 3 is required to fetch the pinned skills' }
                $command[0] = $pyCmd
            }
            & $command[0] $command[1..($command.Count - 1)]
            if ($LASTEXITCODE -ne 0) {
                throw "Installer $name failed with exit code $LASTEXITCODE"
            }
            $addedPacks.Add('third_party/' + ($dest.Substring('third_party/'.Length) -split '/')[0])
        } finally {
            Pop-Location
        }
    }
}

if (Test-Path -LiteralPath $gitmodules) {
    if ($Remote) {
        git -C $repoRoot submodule update --init --remote --recursive
    } else {
        git -C $repoRoot submodule update --init --recursive
    }
    if ($LASTEXITCODE -ne 0) { throw 'Cannot update submodules. Nothing was linked.' }
}

# Remote updates require a scan of every pack before linking.
$scanArgs = @()
if ($Remote) {
    $scanArgs = @('--all')
} elseif ($addedPacks.Count -gt 0) {
    $scanArgs = @($addedPacks)
}
if ($scanArgs.Count -gt 0) {
    if (-not $pyCmd) {
        throw 'The scan of new third-party skills needs Python 3 and SkillSpector. Nothing was linked.'
    }
    Write-Host 'Scanning third-party skills with SkillSpector (static analysis only)...'
    & $pyCmd $skillScan @scanArgs
    $scanRc = $LASTEXITCODE
    if ($scanRc -ne 0) {
        $reason = switch ($scanRc) {
            1 { 'SkillSpector marked a skill DO_NOT_INSTALL (named above with its findings). Nothing was linked.' }
            3 { 'The scan of new third-party skills needs SkillSpector. Nothing was linked; install it and run the sync again.' }
            default { 'The SkillSpector scan failed or stayed incomplete (see above). Nothing was linked.' }
        }
        if ($Remote) {
            # Existing links point into the submodules, so the pulled content must not stay checked out.
            git -C $repoRoot submodule update --init --recursive
            Write-Host '  The packs are back at their pinned commits; the pulled upstream commits stay fetched for review.'
        }
        if ($addedPacks.Count -gt 0) {
            Write-Host '  A new pack that should not land: drop it from third-party-skills.json and run "git rm -f third_party/<pack>".'
        }
        if ($scanRc -ne 3) {
            Write-Host '  A false positive or an accepted gap: record it with a reason, "python scripts\skill-scan.py accept <skill folder> --reason ..." (add "--what incomplete" for a gap), and run the sync again.'
            if ($Remote) {
                Write-Host '  The accept scans the checked-out commit, so first check the pulled one out again: "git submodule update --init --remote third_party/<pack>".'
            }
        }
        throw $reason
    }
}

& (Join-Path $PSScriptRoot 'link-third-party-skills.ps1')

# pack skills this sync just filled get their Codex links in
# ~/.agents/skills too, without a second run of the link script.
if ($pyCmd) {
    & $pyCmd (Join-Path $PSScriptRoot 'link-codex-skills.py')
    if ($LASTEXITCODE -ne 0) {
        Write-Host "WARNING: Codex skills are not linked; run scripts\link-symbolic-folders.ps1"
    }
}
