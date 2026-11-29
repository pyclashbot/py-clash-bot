<#
.SYNOPSIS
    Verify the py-clash-bot MSI installer contract (metadata, per-user install
    target, stable Desktop + Start Menu shortcuts, py-clash-bot.exe payload).

.DESCRIPTION
    Runs in CI on windows-latest after the MSI build and dumps the relevant MSI
    tables on failure. The Windows Installer COM object is used instead of
    Python's msilib because uv's Windows Python marks _msi as ignore_missing.
    Using native COM member access (not reflection) and explicit column counts
    is deliberate -- both regressed on the Windows runner otherwise.

.PARAMETER DistDir
    Directory to search for exactly one pyclashbot*.msi (default ./dist).

.PARAMETER Version
    Expected release version; a leading "v" and an rc/beta suffix are ignored
    (v3.3.2rc6 -> 3.3.2).

.PARAMETER Msi
    Verify this MSI directly instead of searching DistDir.
#>
[CmdletBinding()]
param(
    [string]$DistDir = './dist',
    [string]$Version = '0.0.0',
    [string]$Msi = ''
)

$ErrorActionPreference = 'Stop'

$ProductName = 'py-clash-bot'
$ExeName = 'py-clash-bot.exe'
$StableShortcutName = 'py-clash-bot'
$ExpectedTargetDir = '[LocalAppDataFolder]\Programs\py-clash-bot'

$script:Failures = New-Object System.Collections.Generic.List[string]
$script:Installer = $null

function Normalize-Version {
    param([string]$Raw)
    $value = $Raw.Trim()
    if ($value.StartsWith('v') -or $value.StartsWith('V')) {
        $value = $value.Substring(1)
    }
    # ProductVersion is strictly numeric; cx_Freeze strips pre-release suffixes.
    $match = [regex]::Match($value, '^\d+(\.\d+)*')
    if ($match.Success) {
        return $match.Value
    }
    return $value
}

function Open-MsiDatabase {
    param([string]$Path)

    # Keep the installer object alive in script scope; the database COM object
    # borrows its session.
    $script:Installer = New-Object -ComObject WindowsInstaller.Installer
    return $script:Installer.OpenDatabase($Path, 0)
}

# Query an MSI table into $Rows (see Add-MsiRows below). Missing/unreadable
# tables produce a warning and no rows so the individual checks fail with a
# useful message instead of crashing.
#
# Use PowerShell's native late-bound COM member access rather than
# .GetType().InvokeMember(...): the Installer object is an IDispatch COM
# object, and reflection over its System.__ComObject wrapper does not reliably
# dispatch parameterised properties such as Record.StringData(index) or
# Record.FieldCount.  Native binding is also what the Windows Installer
# automation samples use.
# Fill $Rows with one string array per MSI row (index 0 is the first selected
# column). Missing/unreadable tables produce a warning and no rows so the
# individual checks fail with a useful message instead of crashing.
#
# Two deliberate choices, both learned from failures on the Windows runner:
#
#  * Native late-bound COM member access instead of .GetType().InvokeMember().
#    The Installer is an IDispatch COM object and reflection over its
#    System.__ComObject wrapper does not reliably dispatch parameterised
#    properties such as Record.StringData(index).
#  * Rows are written into a caller-owned list and are plain arrays, not
#    objects with a .Values property. Returning them through the function
#    pipeline (and re-wrapping them) produced rows whose columns could not be
#    read back, so indexing $row[0] is the only access path used.
function Add-MsiRows {
    param(
        $Database,
        [string]$Sql,
        [int]$ColumnCount,
        $Rows
    )

    try {
        $view = $Database.OpenView($Sql)
    } catch {
        Write-Host "WARN  could not open MSI table for query [$Sql]: $($_.Exception.Message)" -ForegroundColor Yellow
        return
    }

    try {
        $view.Execute()
        while ($null -ne ($record = $view.Fetch())) {
            # Do not ask the record for FieldCount: through PowerShell's COM
            # adapter it reports 0 for a perfectly good record. Every query in
            # this script names its columns explicitly, so the caller passes
            # the count and we read the fields by position.
            $values = [object[]]::new($ColumnCount)
            for ($index = 1; $index -le $ColumnCount; $index++) {
                $values[$index - 1] = [string]$record.StringData($index)
            }
            $Rows.Add($values)
        }
    } finally {
        $view.Close()
    }
}

function Get-LongName {
    # MSI formatted name columns may be "short~1|long name".
    param([string]$Name)
    $parts = $Name.Split('|')
    return $parts[-1].Trim()
}

function Get-ShortcutScope {
    param(
        [string]$DirectoryId,
        [hashtable]$DirectoryParents
    )

    $current = $DirectoryId
    $seen = @{}
    $chain = New-Object System.Collections.Generic.List[string]
    while ($current -and -not $seen.ContainsKey($current) -and $chain.Count -lt 64) {
        $chain.Add($current)
        $seen[$current] = $true
        if ($DirectoryParents.ContainsKey($current)) {
            $current = [string]($DirectoryParents[$current])
        } else {
            break
        }
    }

    if ($chain -contains 'DesktopFolder' -or $chain -contains 'CommonDesktopFolder') {
        return 'desktop'
    }
    if ($chain -contains 'ProgramMenuFolder') {
        return 'start-menu'
    }
    # Fallback for installs that only expose the logical directory name.
    if ($DirectoryId -match '(?i)desktop') {
        return 'desktop'
    }
    if ($DirectoryId -match '(?i)programmenu') {
        return 'start-menu'
    }
    return 'other'
}

function Test-Check {
    param(
        [string]$Name,
        [bool]$Ok,
        [string]$Actual,
        [string]$Expected
    )

    if ($Ok) {
        Write-Host ("  PASS  {0} = {1}" -f $Name, $Actual) -ForegroundColor Green
    } else {
        Write-Host ("  FAIL  {0} = {1} (expected {2})" -f $Name, $Actual, $Expected) -ForegroundColor Red
        $script:Failures.Add(('{0}: got {1}, expected {2}' -f $Name, $Actual, $Expected))
    }
}

function Show-TableDump {
    param(
        $PropertyRows,
        $CustomActionRows,
        $InstallExecuteRows,
        $ShortcutRows,
        $DirectoryRows,
        $FileRows
    )

    Write-Host ''
    Write-Host '--- Property table ---'
    foreach ($row in $PropertyRows) {
        Write-Host ('  {0} = {1}' -f $row[0], $row[1])
    }

    Write-Host '--- CustomAction table (Action / Type / Source / Target) ---'
    foreach ($row in $CustomActionRows) {
        Write-Host ('  {0} | {1} | {2} | {3}' -f $row[0], $row[1], $row[2], $row[3])
    }

    Write-Host '--- InstallExecuteSequence (Action / Condition / Sequence) ---'
    foreach ($row in $InstallExecuteRows) {
        Write-Host ('  {0} | {1} | {2}' -f $row[0], $row[1], $row[2])
    }

    Write-Host '--- Shortcut table (Shortcut / Directory_ / Name / Target) ---'
    foreach ($row in $ShortcutRows) {
        Write-Host ('  {0} | {1} | {2} | {3}' -f $row[0], $row[1], $row[2], $row[3])
    }

    Write-Host '--- Directory table (Directory / Parent / DefaultDir) ---'
    foreach ($row in $DirectoryRows) {
        Write-Host ('  {0} | {1} | {2}' -f $row[0], $row[1], $row[2])
    }

    Write-Host '--- File table (exe rows) ---'
    $seenExe = $false
    foreach ($row in $FileRows) {
        $fileName = Get-LongName ([string]($row[1]))
        if ($fileName -match '(?i)py-clash-bot') {
            Write-Host ('  {0} | {1}' -f $row[0], $row[1])
            $seenExe = $true
        }
    }
    if (-not $seenExe) {
        Write-Host '  (no py-clash-bot file rows)'
    }
}

try {
    if ($Msi) {
        if (-not (Test-Path -LiteralPath $Msi -PathType Leaf)) {
            Write-Host "ERROR: MSI not found: $Msi" -ForegroundColor Red
            exit 1
        }
        $msiPath = (Resolve-Path -LiteralPath $Msi).Path
    } else {
        if (-not (Test-Path -LiteralPath $DistDir -PathType Container)) {
            Write-Host "ERROR: dist directory not found: $DistDir" -ForegroundColor Red
            exit 1
        }
        $candidates = @(Get-ChildItem -LiteralPath $DistDir -Filter 'pyclashbot*.msi' -File)
        if ($candidates.Count -ne 1) {
            Write-Host "ERROR: expected exactly one pyclashbot*.msi in ${DistDir}, found $($candidates.Count):" -ForegroundColor Red
            foreach ($candidate in $candidates) {
                Write-Host "  $($candidate.FullName)"
            }
            exit 1
        }
        $msiPath = $candidates[0].FullName
    }

    $expectedVersion = Normalize-Version $Version

    Write-Host "MSI: $msiPath"
    Write-Host "Expected version: $expectedVersion"
    Write-Host ''

    $database = Open-MsiDatabase -Path $msiPath

    $propertyRows = New-Object System.Collections.Generic.List[object]
    $customActionRows = New-Object System.Collections.Generic.List[object]
    $installExecuteRows = New-Object System.Collections.Generic.List[object]
    $shortcutRows = New-Object System.Collections.Generic.List[object]
    $directoryRows = New-Object System.Collections.Generic.List[object]
    $fileRows = New-Object System.Collections.Generic.List[object]

    Add-MsiRows -Database $database -Sql 'SELECT `Property`, `Value` FROM `Property`' -ColumnCount 2 -Rows $propertyRows
    Add-MsiRows -Database $database -Sql 'SELECT `Action`, `Type`, `Source`, `Target` FROM `CustomAction`' -ColumnCount 4 -Rows $customActionRows
    Add-MsiRows -Database $database -Sql 'SELECT `Action`, `Condition`, `Sequence` FROM `InstallExecuteSequence`' -ColumnCount 3 -Rows $installExecuteRows
    Add-MsiRows -Database $database -Sql 'SELECT `Shortcut`, `Directory_`, `Name`, `Target` FROM `Shortcut`' -ColumnCount 4 -Rows $shortcutRows
    Add-MsiRows -Database $database -Sql 'SELECT `Directory`, `Directory_Parent`, `DefaultDir` FROM `Directory`' -ColumnCount 3 -Rows $directoryRows
    Add-MsiRows -Database $database -Sql 'SELECT `File`, `FileName` FROM `File`' -ColumnCount 2 -Rows $fileRows

    $properties = @{}
    foreach ($row in $propertyRows) {
        $properties[[string]($row[0])] = [string]($row[1])
    }

    $directoryParents = @{}
    foreach ($row in $directoryRows) {
        $directoryParents[[string]($row[0])] = [string]($row[1])
    }

    # --- Metadata ---------------------------------------------------------
    $productName = [string]($properties['ProductName'])
    Test-Check -Name 'ProductName' -Ok ($productName -eq $ProductName) `
        -Actual "'$productName'" -Expected "'$ProductName'"

    $productVersion = [string]($properties['ProductVersion'])
    $productVersionOk = ($productVersion -eq $expectedVersion) -or
        ((Normalize-Version $productVersion) -eq $expectedVersion)
    Test-Check -Name 'ProductVersion' -Ok $productVersionOk `
        -Actual "'$productVersion'" -Expected "'$expectedVersion'"

    $manufacturer = [string]($properties['Manufacturer'])
    $manufacturerOk = (-not [string]::IsNullOrWhiteSpace($manufacturer)) -and
        ($manufacturer.Trim().ToUpperInvariant() -ne 'UNKNOWN')
    Test-Check -Name 'Manufacturer' -Ok $manufacturerOk `
        -Actual "'$manufacturer'" -Expected 'a real manufacturer name'

    # --- Per-user install properties -------------------------------------
    $installPerUser = [string]($properties['MSIINSTALLPERUSER'])
    Test-Check -Name 'MSIINSTALLPERUSER' -Ok ($installPerUser -eq '1') `
        -Actual "'$installPerUser'" -Expected "'1'"

    $allUsers = [string]($properties['ALLUSERS'])
    Test-Check -Name 'ALLUSERS' -Ok ($allUsers -eq '2') `
        -Actual "'$allUsers'" -Expected "'2' (per-user via MSIINSTALLPERUSER)"

    # --- Add/Remove Programs icon ----------------------------------------
    $arpIcon = [string]($properties['ARPPRODUCTICON'])
    Test-Check -Name 'ARPPRODUCTICON' -Ok (-not [string]::IsNullOrWhiteSpace($arpIcon)) `
        -Actual "'$arpIcon'" -Expected 'a non-empty icon id'

    # --- Add/Remove Programs install location -----------------------------
    # A static Property row is copied verbatim ("[TARGETDIR]") into the ARP
    # "Install location" field, so ARPINSTALLLOCATION must be set by a type 51
    # custom action that formats TARGETDIR at install time, and that action has
    # to run before RegisterProduct so the value lands in the registry.
    $arpAction = $customActionRows |
        Where-Object { [string]($_[0]) -eq 'A_SET_ARP_LOCATION' } |
        Select-Object -First 1
    $arpActionActual = if ($null -ne $arpAction) {
        ('Type={0} Source={1} Target={2}' -f $arpAction[1], $arpAction[2], $arpAction[3])
    } else { '<missing A_SET_ARP_LOCATION>' }
    $arpActionOk = ($null -ne $arpAction) -and
        ([string]($arpAction[1]) -eq '51') -and
        ([string]($arpAction[2]) -eq 'ARPINSTALLLOCATION') -and
        ([string]($arpAction[3]) -eq '[TARGETDIR]')
    Test-Check -Name 'ARPINSTALLLOCATION custom action' -Ok $arpActionOk `
        -Actual "'$arpActionActual'" -Expected "'Type=51 Source=ARPINSTALLLOCATION Target=[TARGETDIR]'"

    $propertyArpLocation = [string]($properties['ARPINSTALLLOCATION'])
    Test-Check -Name 'No unformatted ARPINSTALLLOCATION property row' -Ok ([string]::IsNullOrEmpty($propertyArpLocation)) `
        -Actual "'$propertyArpLocation'" -Expected "'<none; set via A_SET_ARP_LOCATION>'"

    # RegisterProduct (6100) is when the ARP values are published; the sequence
    # row must exist and sort before it.
    $arpSequenceRow = $installExecuteRows |
        Where-Object { [string]($_[0]) -eq 'A_SET_ARP_LOCATION' } |
        Select-Object -First 1
    $arpSequence = ''
    $arpSequenceOk = $false
    if ($null -ne $arpSequenceRow) {
        $arpSequence = [string]($arpSequenceRow[2])
        $sequenceValue = 0
        if ([int]::TryParse($arpSequence, [ref]$sequenceValue)) {
            $arpSequenceOk = ($sequenceValue -gt 0) -and ($sequenceValue -lt 6100)
        }
    }
    Test-Check -Name 'A_SET_ARP_LOCATION sequenced before RegisterProduct' -Ok $arpSequenceOk `
        -Actual "'$arpSequence'" -Expected "'a sequence number between 1 and 6099'"

    # --- Install target ---------------------------------------------------
    $targetAction = $customActionRows |
        Where-Object { [string]($_[0]) -eq 'A_SET_TARGET_DIR' } |
        Select-Object -First 1
    $targetDir = ''
    if ($null -ne $targetAction) {
        $targetDir = [string]($targetAction[3])
    } else {
        $targetDir = '<missing A_SET_TARGET_DIR>'
    }
    $targetOk = ($targetDir -match '(?i)localappdatafolder') -and
        ($targetDir -match '(?i)programs') -and
        ($targetDir -match '(?i)py-clash-bot')
    Test-Check -Name 'Install target (A_SET_TARGET_DIR)' -Ok $targetOk `
        -Actual "'$targetDir'" -Expected "'$ExpectedTargetDir'"

    # --- Shortcuts --------------------------------------------------------
    $stableShortcuts = New-Object System.Collections.Generic.List[object]
    $versionedShortcuts = New-Object System.Collections.Generic.List[object]
    foreach ($row in $shortcutRows) {
        $name = Get-LongName ([string]($row[2]))
        $directoryId = [string]($row[1])
        if ($name -eq $StableShortcutName) {
            $stableShortcuts.Add(@{ Name = $name; Directory = $directoryId })
        } elseif ($name -like "$StableShortcutName *") {
            $versionedShortcuts.Add(@{ Name = $name; Directory = $directoryId })
        }
    }

    $desktopShortcuts = @($stableShortcuts | Where-Object {
        (Get-ShortcutScope -DirectoryId $_.Directory -DirectoryParents $directoryParents) -eq 'desktop'
    })
    $startMenuShortcuts = @($stableShortcuts | Where-Object {
        (Get-ShortcutScope -DirectoryId $_.Directory -DirectoryParents $directoryParents) -eq 'start-menu'
    })

    $desktopActual = if ($desktopShortcuts.Count -gt 0) {
        ($desktopShortcuts | ForEach-Object { "$($_.Name) @ $($_.Directory)" }) -join '; '
    } else { '<none>' }
    Test-Check -Name 'Desktop shortcut named py-clash-bot' -Ok ($desktopShortcuts.Count -ge 1) `
        -Actual "'$desktopActual'" -Expected "'py-clash-bot' in DesktopFolder"

    $startMenuActual = if ($startMenuShortcuts.Count -gt 0) {
        ($startMenuShortcuts | ForEach-Object { "$($_.Name) @ $($_.Directory)" }) -join '; '
    } else { '<none>' }
    Test-Check -Name 'Start Menu shortcut named py-clash-bot' -Ok ($startMenuShortcuts.Count -ge 1) `
        -Actual "'$startMenuActual'" -Expected "'py-clash-bot' under ProgramMenuFolder"

    $versionedActual = if ($versionedShortcuts.Count -gt 0) {
        ($versionedShortcuts | ForEach-Object { "$($_.Name) @ $($_.Directory)" }) -join '; '
    } else { '<none>' }
    Test-Check -Name 'No version-suffixed shortcut names' -Ok ($versionedShortcuts.Count -eq 0) `
        -Actual "'$versionedActual'" -Expected "'<none>'"

    $stableTotal = $stableShortcuts.Count
    Test-Check -Name 'Stable py-clash-bot shortcut count' -Ok ($stableTotal -ge 2) `
        -Actual "'$stableTotal'" -Expected "'at least 2 (Desktop + Start Menu)'"

    # --- Payload ----------------------------------------------------------
    $exeFiles = @($fileRows | Where-Object {
        (Get-LongName ([string]($_[1]))) -ieq $ExeName
    })
    $exeActual = if ($exeFiles.Count -gt 0) { $ExeName } else { '<none>' }
    Test-Check -Name "File table contains $ExeName" -Ok ($exeFiles.Count -ge 1) `
        -Actual "'$exeActual'" -Expected "'$ExeName'"

    # --- Result -----------------------------------------------------------
    Write-Host ''
    if ($script:Failures.Count -eq 0) {
        Write-Host "PASS: $msiPath satisfies the py-clash-bot installer contract." -ForegroundColor Green
        exit 0
    }

    Write-Host "FAIL: $($script:Failures.Count) installer check(s) failed:" -ForegroundColor Red
    foreach ($failure in $script:Failures) {
        Write-Host "  - $failure" -ForegroundColor Red
    }
    Show-TableDump `
        -PropertyRows $propertyRows `
        -CustomActionRows $customActionRows `
        -InstallExecuteRows $installExecuteRows `
        -ShortcutRows $shortcutRows `
        -DirectoryRows $directoryRows `
        -FileRows $fileRows
    exit 1
} catch {
    Write-Host "ERROR: MSI verification failed: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host $_.ScriptStackTrace -ForegroundColor Red
    exit 1
}
