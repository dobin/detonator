# Runs locally as SYSTEM via Task Scheduler, not in the OpenSSH session.
$ErrorActionPreference = 'Stop'

function Publish-Status([string]$Status) {
    $temporary = Join-Path $PSScriptRoot 'status.tmp'
    $final = Join-Path $PSScriptRoot 'status.txt'
    [IO.File]::WriteAllText($temporary, $Status)
    [IO.File]::Move($temporary, $final)
}

function Invoke-WindowsUpdate {
    $systemInfo = New-Object -ComObject Microsoft.Update.SystemInfo
    if ($systemInfo.RebootRequired) { return 'reboot' }

    $session = New-Object -ComObject Microsoft.Update.Session
    $session.ClientApplicationID = 'Detonator VM Restage'
    $searcher = $session.CreateUpdateSearcher()
    $searcher.Online = $true
    $search = $searcher.Search('IsInstalled=0 and IsHidden=0')
    if ($search.ResultCode -ne 2) {
        throw "Update search did not succeed (result $($search.ResultCode))."
    }
    if ($search.Updates.Count -eq 0) {
        if ($systemInfo.RebootRequired) { return 'reboot' }
        return 'clean'
    }

    # Install one at a time so updates that require exclusive installation work.
    foreach ($update in $search.Updates) {
        if ($update.InstallationBehavior.CanRequestUserInput) {
            throw "Update requires possible interactive input: $($update.Title)"
        }
        if (-not $update.EulaAccepted) { $update.AcceptEula() }
        $collection = New-Object -ComObject Microsoft.Update.UpdateColl
        [void]$collection.Add($update)

        if (-not $update.IsDownloaded) {
            $downloader = $session.CreateUpdateDownloader()
            $downloader.Updates = $collection
            $download = $downloader.Download()
            if ($download.ResultCode -ne 2) {
                $detail = $download.GetUpdateResult(0)
                throw ('Download failed for {0}: result {1}, HRESULT 0x{2:X8}' -f $update.Title, $detail.ResultCode, $detail.HResult)
            }
        }

        $installer = $session.CreateUpdateInstaller()
        $installer.Updates = $collection
        $installer.AllowSourcePrompts = $false
        $installer.ForceQuiet = $true
        $installation = $installer.Install()
        $detail = $installation.GetUpdateResult(0)
        if ($installation.ResultCode -ne 2 -or $detail.ResultCode -ne 2) {
            throw ('Install failed for {0}: result {1}, HRESULT 0x{2:X8}' -f $update.Title, $detail.ResultCode, $detail.HResult)
        }
        if ($installation.RebootRequired -or $systemInfo.RebootRequired) { return 'reboot' }
    }

    # Even if WUA does not request a restart, require a post-boot clean scan.
    return 'reboot'
}

try {
    Publish-Status (Invoke-WindowsUpdate)
} catch {
    Publish-Status ("error: " + $_.Exception.Message)
    exit 1
}