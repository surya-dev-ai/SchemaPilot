[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$expectedOwnerName = 'LAPTOP-HO02CJ3C\suryabhansingh'
$expectedOwnerSid = 'S-1-5-21-3075835803-2868085356-949822017-1001'
$expectedAccounts = @(
    [pscustomobject]@{ Name = $expectedOwnerName; Sid = $expectedOwnerSid; Rights = [System.Security.AccessControl.FileSystemRights]::FullControl }
    [pscustomobject]@{ Name = 'LAPTOP-HO02CJ3C\CodexSandboxOffline'; Sid = 'S-1-5-21-3075835803-2868085356-949822017-1003'; Rights = [System.Security.AccessControl.FileSystemRights]::Modify }
    [pscustomobject]@{ Name = 'NT AUTHORITY\SYSTEM'; Sid = 'S-1-5-18'; Rights = [System.Security.AccessControl.FileSystemRights]::FullControl }
    [pscustomobject]@{ Name = 'BUILTIN\Administrators'; Sid = 'S-1-5-32-544'; Rights = [System.Security.AccessControl.FileSystemRights]::FullControl }
)
$codexSandboxUsersSid = 'S-1-5-21-3075835803-2868085356-949822017-1002'
$previouslyUnresolvedSid = 'S-1-5-21-1784466046-925956574-2738855399-3027629323'
$createdPath = $null
$testFile = $null
$renamedTestFile = $null
$testSubdirectory = $null

function Get-NormalizedFullPath([string] $Path) {
    $full = [System.IO.Path]::GetFullPath($Path)
    return $full.TrimEnd([System.IO.Path]::DirectorySeparatorChar, [System.IO.Path]::AltDirectorySeparatorChar)
}

function Get-DirectoryDescriptorText([string] $Path) {
    $acl = Get-Acl -LiteralPath $Path
    return $acl.GetSecurityDescriptorSddlForm(
        [System.Security.AccessControl.AccessControlSections]::Owner -bor
        [System.Security.AccessControl.AccessControlSections]::Group -bor
        [System.Security.AccessControl.AccessControlSections]::Access
    )
}

function Convert-AccountNameToSid([string] $AccountName) {
    $accountObject = [System.Security.Principal.NTAccount]::new($AccountName)
    return $accountObject.Translate([System.Security.Principal.SecurityIdentifier]).Value
}

function Convert-SidToAccountName([string] $Sid) {
    $sidObject = [System.Security.Principal.SecurityIdentifier]::new($Sid)
    return $sidObject.Translate([System.Security.Principal.NTAccount]).Value
}

function Get-SidText($IdentityReference) {
    if ($IdentityReference -is [System.Security.Principal.SecurityIdentifier]) {
        return $IdentityReference.Value
    }
    if ($IdentityReference -is [string]) {
        return Convert-AccountNameToSid $IdentityReference
    }
    if ($IdentityReference -is [System.Security.Principal.NTAccount]) {
        return $IdentityReference.Translate([System.Security.Principal.SecurityIdentifier]).Value
    }
    throw "Unsupported identity-reference type: $($IdentityReference.GetType().FullName)"
}

try {
    $processIdentity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    $processSid = $processIdentity.User.Value
    if ($processIdentity.Name -ine $expectedOwnerName -or $processSid -ne $expectedOwnerSid) {
        throw "Wrong process identity. Run this script as $expectedOwnerName (SID $expectedOwnerSid); current identity is $($processIdentity.Name) (SID $processSid). No directory was created."
    }

    foreach ($account in $expectedAccounts) {
        $translatedAccount = Convert-SidToAccountName $account.Sid
        $translatedSid = Convert-AccountNameToSid $account.Name
        if ($translatedAccount -ine $account.Name -or $translatedSid -ne $account.Sid) {
            throw "Principal translation mismatch for $($account.Name): SID resolved as $translatedAccount; account resolved to SID $translatedSid. No directory was created."
        }
    }

    $localAppData = [Environment]::GetFolderPath([Environment+SpecialFolder]::LocalApplicationData)
    if ([string]::IsNullOrWhiteSpace($localAppData) -or -not (Test-Path -LiteralPath $localAppData -PathType Container)) {
        throw 'The current user LocalAppData directory could not be resolved. No directory was created.'
    }
    $parentPath = Join-Path $localAppData 'SchemaPilot'
    if (-not (Test-Path -LiteralPath $parentPath -PathType Container)) {
        throw "Required parent directory does not exist: $parentPath. No directory was created."
    }
    $parentPath = (Resolve-Path -LiteralPath $parentPath).Path

    $scriptDirectory = Split-Path -Parent $MyInvocation.MyCommand.Path
    $gitRootOutput = & git -C $scriptDirectory rev-parse --show-toplevel 2>$null
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace(($gitRootOutput -join '').Trim())) {
        throw 'Could not resolve the repository root with Git. No directory was created.'
    }
    $repositoryRoot = Get-NormalizedFullPath (($gitRootOutput -join '').Trim())
    $resolvedParent = Get-NormalizedFullPath $parentPath
    if ($resolvedParent.Equals($repositoryRoot, [StringComparison]::OrdinalIgnoreCase) -or
        $resolvedParent.StartsWith($repositoryRoot + [System.IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'The backup parent resolves inside the Git repository. No directory was created.'
    }

    $destination = Join-Path $parentPath 'backups'
    if (Test-Path -LiteralPath $destination) {
        throw "Destination already exists; it was not modified: $destination"
    }

    $parentDescriptorBefore = Get-DirectoryDescriptorText $parentPath
    [void][System.IO.Directory]::CreateDirectory($destination)
    $createdPath = (Resolve-Path -LiteralPath $destination).Path

    # Build a fresh descriptor for this new directory so no inherited parent ACE is copied.
    $secureAcl = [System.Security.AccessControl.DirectorySecurity]::new()
    $secureAcl.SetAccessRuleProtection($true, $false)
    $secureAcl.SetOwner([System.Security.Principal.SecurityIdentifier]::new($expectedOwnerSid))
    foreach ($account in $expectedAccounts) {
        $sidObject = [System.Security.Principal.SecurityIdentifier]::new($account.Sid)
        $rule = [System.Security.AccessControl.FileSystemAccessRule]::new(
            $sidObject,
            $account.Rights,
            [System.Security.AccessControl.InheritanceFlags]::ContainerInherit -bor [System.Security.AccessControl.InheritanceFlags]::ObjectInherit,
            [System.Security.AccessControl.PropagationFlags]::None,
            [System.Security.AccessControl.AccessControlType]::Allow
        )
        [void]$secureAcl.AddAccessRule($rule)
    }
    Set-Acl -LiteralPath $createdPath -AclObject $secureAcl

    $actualAcl = Get-Acl -LiteralPath $createdPath
    if (-not $actualAcl.AreAccessRulesProtected) {
        throw "DACL protection verification failed. The new directory may not be secure; inspect it before use: $createdPath"
    }
    $actualOwnerSid = Get-SidText $actualAcl.Owner
    if ($actualOwnerSid -ne $expectedOwnerSid) {
        throw "Owner verification failed for the new directory. Expected $expectedOwnerName; actual SID is $actualOwnerSid. Inspect before use: $createdPath"
    }

    $actualRules = @($actualAcl.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier]))
    if ($actualRules.Count -ne $expectedAccounts.Count) {
        throw "ACL verification failed: expected exactly four access rules, found $($actualRules.Count). Inspect before use: $createdPath"
    }
    $actualBySid = @{}
    foreach ($rule in $actualRules) {
        if ($rule.IsInherited -or $rule.AccessControlType -ne [System.Security.AccessControl.AccessControlType]::Allow) {
            throw "ACL verification failed: an inherited or non-allow entry exists. Inspect before use: $createdPath"
        }
        $sid = $rule.IdentityReference.Value
        if ($actualBySid.ContainsKey($sid)) {
            throw "ACL verification failed: duplicate entries exist for SID $sid. Inspect before use: $createdPath"
        }
        $actualBySid[$sid] = $rule
    }
    foreach ($account in $expectedAccounts) {
        if (-not $actualBySid.ContainsKey($account.Sid)) {
            throw "ACL verification failed: expected principal $($account.Name) is absent. Inspect before use: $createdPath"
        }
        $rule = $actualBySid[$account.Sid]
        # Windows directory Modify ACEs include the Synchronize bit on read-back.
        $expectedRightsValue = [int]$account.Rights
        if ($account.Sid -eq 'S-1-5-21-3075835803-2868085356-949822017-1003') {
            $expectedRightsValue = $expectedRightsValue -bor [int][System.Security.AccessControl.FileSystemRights]::Synchronize
        }
        $expectedRights = $expectedRightsValue
        $actualRights = [int]$rule.FileSystemRights
        if ($actualRights -ne $expectedRights) {
            throw "ACL verification failed for $($account.Name): expected $($account.Rights), read back $($rule.FileSystemRights). Inspect before use: $createdPath"
        }
        $expectedInheritance = [System.Security.AccessControl.InheritanceFlags]::ContainerInherit -bor [System.Security.AccessControl.InheritanceFlags]::ObjectInherit
        if ($rule.InheritanceFlags -ne $expectedInheritance -or $rule.PropagationFlags -ne [System.Security.AccessControl.PropagationFlags]::None) {
            throw "ACL inheritance verification failed for $($account.Name). Inspect before use: $createdPath"
        }
    }
    if ($actualBySid.ContainsKey($codexSandboxUsersSid) -or $actualBySid.ContainsKey($previouslyUnresolvedSid)) {
        throw "ACL verification failed: a prohibited SID is present. Inspect before use: $createdPath"
    }

    $testFile = Join-Path $createdPath '.phase9b_acl_probe.txt'
    $renamedTestFile = Join-Path $createdPath '.phase9b_acl_probe_renamed.txt'
    $testSubdirectory = Join-Path $createdPath '.phase9b_acl_probe_dir'
    [System.IO.File]::WriteAllText($testFile, 'SchemaPilot ACL permission test')
    if ([System.IO.File]::ReadAllText($testFile) -cne 'SchemaPilot ACL permission test') {
        throw 'Temporary file read-back did not match.'
    }
    [System.IO.File]::Move($testFile, $renamedTestFile)
    [System.IO.File]::Delete($renamedTestFile)
    [void][System.IO.Directory]::CreateDirectory($testSubdirectory)
    [System.IO.Directory]::Delete($testSubdirectory)

    $parentDescriptorAfter = Get-DirectoryDescriptorText $parentPath
    if ($parentDescriptorBefore -cne $parentDescriptorAfter) {
        throw "Parent security descriptor changed unexpectedly. Stop and inspect: $parentPath"
    }

    Write-Host 'Backup directory created and verified.'
    Write-Host "Path: $createdPath"
    Write-Host 'DACL is protected; exactly the four approved allow entries were verified.'
    foreach ($account in $expectedAccounts) {
        Write-Host ("  {0}: {1}" -f $account.Name, $account.Rights)
    }
    Write-Host 'Functional checks passed: create, read, rename, delete, create/remove subdirectory.'
    Write-Host 'The parent security descriptor is unchanged.'
    Write-Host 'CodexSandboxOffline was verified as an ACL entry only; no impersonation test was performed.'
}
catch {
    Write-Error ("Setup stopped: {0}" -f $_.Exception.Message)
    if ($createdPath) {
        Write-Error ("The script created this directory before failure; inspect it manually and do not use it for backups until secured: {0}" -f $createdPath)
    }
    exit 1
}
finally {
    foreach ($path in @($testFile, $renamedTestFile)) {
        if ($path -and (Test-Path -LiteralPath $path -PathType Leaf)) {
            try { Remove-Item -LiteralPath $path -Force -ErrorAction Stop } catch { Write-Warning "Could not remove script-created test file: $path" }
        }
    }
    if ($testSubdirectory -and (Test-Path -LiteralPath $testSubdirectory -PathType Container)) {
        try { Remove-Item -LiteralPath $testSubdirectory -Force -ErrorAction Stop } catch { Write-Warning "Could not remove script-created test directory: $testSubdirectory" }
    }
}
