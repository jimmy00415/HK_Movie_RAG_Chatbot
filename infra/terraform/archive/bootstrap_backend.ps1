[CmdletBinding()]
param(
    [ValidateSet('Check', 'Ensure')]
    [string]$Mode = 'Check',

    [ValidateNotNullOrEmpty()]
    [string]$PreflightPath = (Join-Path $PSScriptRoot '..\..\..\artifacts\gcp\preflight.json'),

    [ValidateNotNullOrEmpty()]
    [string]$GcloudExecutable = 'gcloud',

    [ValidateNotNullOrEmpty()]
    [uri]$StorageApiBaseUri = 'https://storage.googleapis.com/storage/v1'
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

function Invoke-GcloudText {
    param(
        [Parameter(Mandatory)]
        [string[]]$Arguments
    )

    $outputLines = @(& $GcloudExecutable @Arguments 2>&1)
    $exitCode = $LASTEXITCODE
    $outputText = ($outputLines -join [Environment]::NewLine).Trim()
    if ($exitCode -ne 0) {
        throw "gcloud failed with exit code $exitCode for argv [$($Arguments -join ', ')]: $outputText"
    }
    if ([string]::IsNullOrWhiteSpace($outputText)) {
        throw "gcloud returned empty output for argv [$($Arguments -join ', ')]"
    }
    return $outputText
}

function Assert-BucketBasePolicy {
    param(
        [Parameter(Mandatory)]
        [object]$Bucket,

        [Parameter(Mandatory)]
        [object]$IamPolicy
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

    $bindingsProperty = $IamPolicy.PSObject.Properties['bindings']
    if ($null -eq $bindingsProperty) {
        return
    }
    foreach ($binding in @($bindingsProperty.Value)) {
        $membersProperty = $binding.PSObject.Properties['members']
        if ($null -eq $membersProperty) {
            continue
        }
        foreach ($member in @($membersProperty.Value)) {
            if ([string]$member -in @('allUsers', 'allAuthenticatedUsers')) {
                throw "bucket IAM contains prohibited public member '$member'"
            }
        }
    }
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
$storageApiIsOfficial = $StorageApiBaseUri.Scheme -eq 'https' -and `
    $StorageApiBaseUri.Host -ceq 'storage.googleapis.com'
if (-not $storageApiIsOfficial -and -not [System.Net.IPAddress]::IsLoopback($StorageApiBaseUri.Host)) {
    throw 'StorageApiBaseUri must use the official HTTPS endpoint or a loopback test endpoint'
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
    Assert-BucketBasePolicy -Bucket $bucket -IamPolicy $iamPolicy
    if ($bucket.versioning.enabled -eq $true) {
        Write-Report -Status 'ready_existing' -Mutated $false
        exit 0
    }

    if ($Mode -eq 'Check') {
        Write-Report -Status 'would_recover_versioning' -Mutated $false
        exit 0
    }

    $null = Invoke-GcloudJson -Arguments @(
        'storage', 'buckets', 'update', $ExpectedBucketUri,
        "--project=$ExpectedProjectId", '--versioning', '--quiet', '--format=json'
    )
    $recoveredBucket = Get-Bucket
    if ($null -eq $recoveredBucket) {
        throw 'backend bucket was not visible after versioning recovery'
    }
    Assert-BucketBasePolicy -Bucket $recoveredBucket -IamPolicy (Get-BucketIamPolicy)
    if ($recoveredBucket.versioning.enabled -ne $true) {
        throw 'backend bucket versioning recovery did not take effect'
    }
    Write-Report -Status 'recovered_versioning' -Mutated $true
    exit 0
}

if ($Mode -eq 'Check') {
    Write-Report -Status 'would_create' -Mutated $false
    exit 0
}

$accessToken = Invoke-GcloudText -Arguments @(
    'auth', 'print-access-token', "--account=$ExpectedAccount"
)
$createBody = [ordered]@{
    name = $ExpectedBucket
    location = $ExpectedLocation
    iamConfiguration = [ordered]@{
        uniformBucketLevelAccess = @{ enabled = $true }
        publicAccessPrevention = 'enforced'
    }
    versioning = @{ enabled = $true }
    softDeletePolicy = @{ retentionDurationSeconds = [string]$ExpectedSoftDeleteSeconds }
    labels = $ExpectedLabels
} | ConvertTo-Json -Depth 10 -Compress
$createUri = '{0}/b?project={1}&projection=full' -f `
    $StorageApiBaseUri.AbsoluteUri.TrimEnd('/'), `
    [uri]::EscapeDataString($ExpectedProjectId)
try {
    $null = Invoke-RestMethod `
        -Method Post `
        -Uri $createUri `
        -Headers @{ Authorization = "Bearer $accessToken" } `
        -ContentType 'application/json' `
        -Body $createBody
}
finally {
    $accessToken = $null
}

$createdBucket = Get-Bucket
if ($null -eq $createdBucket) {
    throw 'backend bucket was not visible after creation'
}
Assert-BucketBasePolicy -Bucket $createdBucket -IamPolicy (Get-BucketIamPolicy)
if ($createdBucket.versioning.enabled -ne $true) {
    throw 'backend bucket versioning is not enabled after creation'
}
Write-Report -Status 'created' -Mutated $true
