[CmdletBinding()]
param(
    [ValidateSet('Check', 'Ensure')]
    [string]$Mode = 'Check',

    [ValidateNotNullOrEmpty()]
    [string]$PreflightPath = (Join-Path $PSScriptRoot '..\..\..\artifacts\gcp\preflight.json'),

    [ValidateNotNullOrEmpty()]
    [string]$GcloudExecutable = 'gcloud'
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$ExpectedAccount = 'admin@motionexp.com'
$ExpectedProjectId = 'motionexpaiweb'
$ExpectedProjectNumber = '880586285913'
$ExpectedBucket = 'motionexpaiweb-880586285913-hk-movie-rag-tfstate'
$ExpectedBucketUri = "gs://$ExpectedBucket"
$ExpectedLocation = 'US-CENTRAL1'
$ExpectedSoftDeleteSeconds = 604800
$ExpectedLabels = [ordered]@{
    'managed-by' = 'hk-rag-backend-bootstrap'
    'purpose' = 'terraform-state'
}
$ExpectedTargetIamBindings = [ordered]@{
    'roles/storage.objectAdmin' = @("user:$ExpectedAccount")
}
$ExpectedDefaultIamBindings = [ordered]@{
    'roles/storage.legacyBucketOwner' = @(
        "projectEditor:$ExpectedProjectNumber",
        "projectOwner:$ExpectedProjectNumber"
    )
    'roles/storage.legacyBucketReader' = @("projectViewer:$ExpectedProjectNumber")
    'roles/storage.legacyObjectOwner' = @(
        "projectEditor:$ExpectedProjectNumber",
        "projectOwner:$ExpectedProjectNumber"
    )
    'roles/storage.legacyObjectReader' = @("projectViewer:$ExpectedProjectNumber")
}

function Assert-ExactValue {
    param(
        [Parameter(Mandatory)]
        [string]$Name,

        [AllowNull()]
        [object]$Actual,

        [Parameter(Mandatory)]
        [object]$Expected
    )

    if ([string]$Actual -cne [string]$Expected) {
        throw "$Name mismatch: expected '$Expected', received '$Actual'"
    }
}

function Invoke-GcloudJson {
    param(
        [Parameter(Mandatory)]
        [string[]]$Arguments,

        [switch]$AllowNotFound
    )

    $outputLines = @(& $GcloudExecutable @Arguments 2>&1)
    $exitCode = $LASTEXITCODE
    $outputText = $outputLines -join [Environment]::NewLine

    if ($exitCode -ne 0) {
        $notFoundPattern = '(?i)(HTTPError\s+404|status(?:\s+code)?[=: ]+404|NotFoundException)'
        if ($AllowNotFound -and $outputText -match $notFoundPattern) {
            return $null
        }
        throw "gcloud failed with exit code $exitCode for argv [$($Arguments -join ', ')]: $outputText"
    }

    if ([string]::IsNullOrWhiteSpace($outputText)) {
        throw "gcloud returned empty JSON for argv [$($Arguments -join ', ')]"
    }

    try {
        return $outputText | ConvertFrom-Json -Depth 100
    }
    catch {
        throw "gcloud returned invalid JSON for argv [$($Arguments -join ', ')]"
    }
}

function New-TemporaryJsonFile {
    param(
        [Parameter(Mandatory)]
        [object]$Value
    )

    $path = Join-Path `
        ([System.IO.Path]::GetTempPath()) `
        ("hk-rag-backend-{0}.json" -f [guid]::NewGuid().ToString('N'))
    $stream = [System.IO.FileStream]::new(
        $path,
        [System.IO.FileMode]::CreateNew,
        [System.IO.FileAccess]::Write,
        [System.IO.FileShare]::Read
    )
    try {
        $writer = [System.IO.StreamWriter]::new(
            $stream,
            [System.Text.UTF8Encoding]::new($false),
            1024,
            $true
        )
        try {
            $writer.Write(($Value | ConvertTo-Json -Depth 10 -Compress))
            $writer.Flush()
        }
        finally {
            $writer.Dispose()
        }
    }
    catch {
        $stream.Dispose()
        Remove-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
        throw
    }
    return [pscustomobject]@{
        Path = $path
        Stream = $stream
    }
}

function Assert-BucketMetadata {
    param(
        [Parameter(Mandatory)]
        [object]$Bucket
    )

    Assert-ExactValue -Name 'bucket.name' -Actual $Bucket.name -Expected $ExpectedBucket
    Assert-ExactValue -Name 'bucket.projectNumber' -Actual $Bucket.projectNumber -Expected $ExpectedProjectNumber
    Assert-ExactValue -Name 'bucket.location' -Actual $Bucket.location -Expected $ExpectedLocation

    if ($Bucket.iamConfiguration.uniformBucketLevelAccess.enabled -ne $true) {
        throw 'bucket uniform bucket-level access is not enabled'
    }
    Assert-ExactValue `
        -Name 'bucket public access prevention' `
        -Actual $Bucket.iamConfiguration.publicAccessPrevention `
        -Expected 'enforced'
    Assert-ExactValue `
        -Name 'bucket soft delete seconds' `
        -Actual $Bucket.softDeletePolicy.retentionDurationSeconds `
        -Expected $ExpectedSoftDeleteSeconds

    $labelsProperty = $Bucket.PSObject.Properties['labels']
    if ($null -eq $labelsProperty -or $null -eq $labelsProperty.Value) {
        throw 'bucket does not contain the bootstrap provenance labels'
    }
    $actualLabelNames = @($labelsProperty.Value.PSObject.Properties.Name | Sort-Object)
    $expectedLabelNames = @($ExpectedLabels.Keys | Sort-Object)
    if (@(Compare-Object $expectedLabelNames $actualLabelNames).Count -ne 0) {
        throw 'bucket bootstrap provenance label set does not match'
    }
    foreach ($labelName in $ExpectedLabels.Keys) {
        Assert-ExactValue `
            -Name "bucket label $labelName" `
            -Actual $labelsProperty.Value.$labelName `
            -Expected $ExpectedLabels[$labelName]
    }

    $retentionPolicy = $Bucket.PSObject.Properties['retentionPolicy']
    if ($null -ne $retentionPolicy -and $null -ne $retentionPolicy.Value) {
        throw 'bucket has a retention policy; the backend must not use retention lock'
    }

}

function Test-IamBindingsExact {
    param(
        [Parameter(Mandatory)]
        [object[]]$Bindings,

        [Parameter(Mandatory)]
        [System.Collections.IDictionary]$Expected
    )

    if ($Bindings.Count -ne $Expected.Count) {
        return $false
    }

    $actualByRole = @{}
    foreach ($binding in $Bindings) {
        $propertyNames = @($binding.PSObject.Properties.Name | Sort-Object)
        if (@(Compare-Object @('members', 'role') $propertyNames).Count -ne 0) {
            return $false
        }
        $role = [string]$binding.role
        if ([string]::IsNullOrWhiteSpace($role) -or $actualByRole.ContainsKey($role)) {
            return $false
        }
        $actualByRole[$role] = @($binding.members | ForEach-Object { [string]$_ } | Sort-Object)
    }

    foreach ($role in $Expected.Keys) {
        if (-not $actualByRole.ContainsKey($role)) {
            return $false
        }
        $expectedMembers = @($Expected[$role] | Sort-Object)
        $actualMembers = @($actualByRole[$role])
        if ($actualMembers.Count -ne $expectedMembers.Count -or `
                @(Compare-Object $expectedMembers $actualMembers).Count -ne 0) {
            return $false
        }
    }
    return $true
}

function Get-IamPolicyState {
    param(
        [Parameter(Mandatory)]
        [object]$IamPolicy
    )

    $propertyNames = @($IamPolicy.PSObject.Properties.Name | Sort-Object)
    foreach ($propertyName in $propertyNames) {
        if ($propertyName -notin @('bindings', 'etag', 'version')) {
            throw "bucket IAM contains unexpected top-level field '$propertyName'"
        }
    }
    foreach ($requiredProperty in @('bindings', 'etag')) {
        if ($requiredProperty -notin $propertyNames) {
            throw "bucket IAM is missing required field '$requiredProperty'"
        }
    }
    if ([string]::IsNullOrWhiteSpace([string]$IamPolicy.etag)) {
        throw 'bucket IAM etag is empty'
    }
    if ('version' -in $propertyNames -and [int]$IamPolicy.version -ne 1) {
        throw 'bucket IAM version must be 1 when present'
    }

    $bindings = @($IamPolicy.bindings)
    if (Test-IamBindingsExact -Bindings $bindings -Expected $ExpectedTargetIamBindings) {
        return 'target'
    }
    if (Test-IamBindingsExact -Bindings $bindings -Expected $ExpectedDefaultIamBindings) {
        return 'default'
    }
    throw 'bucket direct IAM policy is neither the exact target nor the exact new-bucket default'
}

function Get-Bucket {
    return Invoke-GcloudJson -AllowNotFound -Arguments @(
        'storage', 'buckets', 'describe', $ExpectedBucketUri,
        "--project=$ExpectedProjectId", '--format=json'
    )
}

function Get-BucketIamPolicy {
    return Invoke-GcloudJson -Arguments @(
        'storage', 'buckets', 'get-iam-policy', $ExpectedBucketUri,
        "--project=$ExpectedProjectId", '--format=json'
    )
}

function Set-TargetBucketIamPolicy {
    param(
        [Parameter(Mandatory)]
        [object]$CurrentPolicy
    )

    $policyFile = New-TemporaryJsonFile -Value ([ordered]@{
            bindings = @(
                [ordered]@{
                    role = 'roles/storage.objectAdmin'
                    members = @("user:$ExpectedAccount")
                }
            )
            version = 1
        })
    try {
        $null = Invoke-GcloudJson -Arguments @(
            'storage', 'buckets', 'set-iam-policy', $ExpectedBucketUri, $policyFile.Path,
            "--project=$ExpectedProjectId", "--account=$ExpectedAccount",
            "--etag=$($CurrentPolicy.etag)", '--quiet', '--format=json'
        )
    }
    finally {
        $policyFile.Stream.Dispose()
        Remove-Item -LiteralPath $policyFile.Path -Force -ErrorAction SilentlyContinue
    }

    $postPolicy = Get-BucketIamPolicy
    if ((Get-IamPolicyState -IamPolicy $postPolicy) -cne 'target') {
        throw 'bucket IAM hardening did not produce the exact target policy'
    }
}

function Write-Report {
    param(
        [Parameter(Mandatory)]
        [string]$Status,

        [Parameter(Mandatory)]
        [bool]$Mutated
    )

    [pscustomobject]@{
        bucket = $ExpectedBucket
        mode = $Mode
        mutated = $Mutated
        status = $Status
    } | ConvertTo-Json -Compress
}

if ($null -eq (Get-Command -Name $GcloudExecutable -ErrorAction SilentlyContinue)) {
    throw "gcloud executable not found: $GcloudExecutable"
}

$resolvedPreflight = (Resolve-Path -LiteralPath $PreflightPath -ErrorAction Stop).Path
$preflight = Get-Content -Raw -LiteralPath $resolvedPreflight | ConvertFrom-Json -Depth 100
Assert-ExactValue -Name 'preflight.active_account' -Actual $preflight.active_account -Expected $ExpectedAccount
Assert-ExactValue -Name 'preflight.active_project' -Actual $preflight.active_project -Expected $ExpectedProjectId
Assert-ExactValue -Name 'preflight.project_number' -Actual $preflight.project_number -Expected $ExpectedProjectNumber
Assert-ExactValue -Name 'preflight.project_lifecycle' -Actual $preflight.project_lifecycle -Expected 'ACTIVE'
if ($preflight.billing_enabled -ne $true) {
    throw 'preflight billing is not enabled'
}
if ($preflight.ready_for_archive -ne $true) {
    throw 'preflight is not ready for archive infrastructure'
}
if (@($preflight.blockers).Count -ne 0) {
    throw 'preflight contains blockers'
}

$activeAccounts = @(Invoke-GcloudJson -Arguments @(
        'auth', 'list', '--filter=status:ACTIVE', '--format=json'
    ))
if ($activeAccounts.Count -ne 1) {
    throw "expected exactly one active gcloud account, received $($activeAccounts.Count)"
}
Assert-ExactValue -Name 'active gcloud account' -Actual $activeAccounts[0].account -Expected $ExpectedAccount

$configuration = Invoke-GcloudJson -Arguments @('config', 'list', '--format=json')
Assert-ExactValue -Name 'configured gcloud account' -Actual $configuration.core.account -Expected $ExpectedAccount
Assert-ExactValue -Name 'configured gcloud project' -Actual $configuration.core.project -Expected $ExpectedProjectId

$project = Invoke-GcloudJson -Arguments @(
    'projects', 'describe', $ExpectedProjectId, '--format=json'
)
Assert-ExactValue -Name 'live project ID' -Actual $project.projectId -Expected $ExpectedProjectId
Assert-ExactValue -Name 'live project number' -Actual $project.projectNumber -Expected $ExpectedProjectNumber
Assert-ExactValue -Name 'live project lifecycle' -Actual $project.lifecycleState -Expected 'ACTIVE'

$billing = Invoke-GcloudJson -Arguments @(
    'billing', 'projects', 'describe', $ExpectedProjectId, '--format=json'
)
Assert-ExactValue -Name 'billing project ID' -Actual $billing.projectId -Expected $ExpectedProjectId
if ($billing.billingEnabled -ne $true) {
    throw 'live project billing is not enabled'
}

$bucket = Get-Bucket
if ($null -ne $bucket) {
    $iamPolicy = Get-BucketIamPolicy
    Assert-BucketMetadata -Bucket $bucket
    $iamState = Get-IamPolicyState -IamPolicy $iamPolicy
    $needsVersioning = $bucket.versioning.enabled -ne $true
    $needsIamHardening = $iamState -ceq 'default'

    if (-not $needsVersioning -and -not $needsIamHardening) {
        Write-Report -Status 'ready_existing' -Mutated $false
        exit 0
    }

    if ($Mode -eq 'Check') {
        if ($needsVersioning -and $needsIamHardening) {
            Write-Report -Status 'would_recover_versioning_and_harden_iam' -Mutated $false
        }
        elseif ($needsVersioning) {
            Write-Report -Status 'would_recover_versioning' -Mutated $false
        }
        else {
            Write-Report -Status 'would_harden_iam' -Mutated $false
        }
        exit 0
    }

    if ($needsVersioning) {
        $null = Invoke-GcloudJson -Arguments @(
            'storage', 'buckets', 'update', $ExpectedBucketUri,
            "--project=$ExpectedProjectId", "--account=$ExpectedAccount",
            '--versioning', '--quiet', '--format=json'
        )
        $recoveredBucket = Get-Bucket
        if ($null -eq $recoveredBucket) {
            throw 'backend bucket was not visible after versioning recovery'
        }
        Assert-BucketMetadata -Bucket $recoveredBucket
        if ($recoveredBucket.versioning.enabled -ne $true) {
            throw 'backend bucket versioning recovery did not take effect'
        }
        $iamPolicy = Get-BucketIamPolicy
        $iamState = Get-IamPolicyState -IamPolicy $iamPolicy
        if ($needsIamHardening -and $iamState -cne 'default') {
            throw 'bucket IAM changed before the approved hardening step'
        }
        if (-not $needsIamHardening -and $iamState -cne 'target') {
            throw 'bucket IAM changed during versioning recovery'
        }
    }

    if ($needsIamHardening) {
        Set-TargetBucketIamPolicy -CurrentPolicy $iamPolicy
    }

    if ($needsVersioning -and $needsIamHardening) {
        Write-Report -Status 'recovered_versioning_and_hardened_iam' -Mutated $true
    }
    elseif ($needsVersioning) {
        Write-Report -Status 'recovered_versioning' -Mutated $true
    }
    else {
        Write-Report -Status 'hardened_iam' -Mutated $true
    }
    exit 0
}

if ($Mode -eq 'Check') {
    Write-Report -Status 'would_create' -Mutated $false
    exit 0
}

$null = Invoke-GcloudJson -Arguments @(
    'storage', 'buckets', 'create', $ExpectedBucketUri,
    "--project=$ExpectedProjectId", "--account=$ExpectedAccount",
    "--location=$ExpectedLocation",
    '--uniform-bucket-level-access', '--public-access-prevention',
    '--soft-delete-duration=7d', '--quiet', '--format=json'
)

$labelsFile = New-TemporaryJsonFile -Value $ExpectedLabels
try {
    $null = Invoke-GcloudJson -Arguments @(
        'storage', 'buckets', 'update', $ExpectedBucketUri,
        "--project=$ExpectedProjectId", "--account=$ExpectedAccount",
        '--versioning', "--labels-file=$($labelsFile.Path)", '--quiet', '--format=json'
    )
}
finally {
    $labelsFile.Stream.Dispose()
    Remove-Item -LiteralPath $labelsFile.Path -Force -ErrorAction SilentlyContinue
}

$createdBucket = Get-Bucket
if ($null -eq $createdBucket) {
    throw 'backend bucket was not visible after creation'
}
Assert-BucketMetadata -Bucket $createdBucket
if ($createdBucket.versioning.enabled -ne $true) {
    throw 'backend bucket versioning is not enabled after creation'
}
$createdIamPolicy = Get-BucketIamPolicy
$createdIamState = Get-IamPolicyState -IamPolicy $createdIamPolicy
if ($createdIamState -ceq 'default') {
    Set-TargetBucketIamPolicy -CurrentPolicy $createdIamPolicy
}
Write-Report -Status 'created' -Mutated $true
