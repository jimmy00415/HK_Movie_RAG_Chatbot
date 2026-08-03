#Requires -Version 7.0
[CmdletBinding(DefaultParameterSetName = 'Plan')]
param(
    [Parameter()]
    [ValidateSet('motionexpaiweb')]
    [string]$ProjectId = 'motionexpaiweb',

    [Parameter()]
    [ValidateSet('us-central1')]
    [string]$Region = 'us-central1',

    [Parameter()]
    [string]$SourceRoot = 'D:\VS_PROJECT\HK_Movie_KnowledgeGraph\RAG',

    [Parameter()]
    [string]$BundleDirectory = '',

    [Parameter(DontShow = $true)]
    [ValidateRange(0, 60000)]
    [int]$TestJobPollMilliseconds = 0,

    [Parameter(DontShow = $true)]
    [ValidateRange(0, 86400)]
    [int]$TestJobDeadlineSeconds = 0,

    [Parameter(Mandatory = $true, ParameterSetName = 'Plan')]
    [switch]$PlanOnly,

    [Parameter(Mandatory = $true, ParameterSetName = 'Apply')]
    [switch]$Apply
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$projectNumber = '880586285913'
$releaseId = 'v1.2-demo'
$instance = 'hk-movie-rag-pg'
$database = 'hk_movie_rag'
$databaseUser = 'hk_rag_app'
$bucket = "$ProjectId-$projectNumber-hk-movie-rag-release"
$repository = 'hk-movie-rag'
$serviceAccount = "hk-rag-runtime@$ProjectId.iam.gserviceaccount.com"
$dbSecret = 'hk-rag-db-password'
$demoSecret = 'hk-rag-demo-key'
$job = 'hk-movie-rag-ingest'
$posterVerifyJob = 'hk-movie-rag-poster-verify'
$service = 'hk-movie-rag-demo'
$bundlePrefix = 'rag/v1.2-demo-mvp1/'
$manifestObject = "${bundlePrefix}rag_release_manifest.json"
$bundleObject = "${bundlePrefix}rag_bundle.jsonl"
$posterPrefix = 'assets/posters/derived/'

function New-DeployPlan {
    param([string]$Mode)
    [ordered]@{
        schema_version = 'rag-demo-deploy/v1'
        mode = $Mode
        project_id = $ProjectId
        region = $Region
        release_id = $releaseId
        release_bucket = $bucket
        bundle_counts = [ordered]@{
            movies = 4658
            poster_rows = 4658
            primary_poster_rows = 4658
            approved_poster_objects = 4545
            unavailable_poster_rows = 113
            documents = 2
            pdf_passages = 6
            embedding_dimension = 768
        }
        poster_upload = [ordered]@{
            count = 4545
            content_type = 'image/webp'
            destination_prefix = $posterPrefix
            public = $false
        }
        bundle_upload = [ordered]@{
            destination_prefix = $bundlePrefix
            immutable_create_only = $true
        }
        image_template = "$Region-docker.pkg.dev/$ProjectId/$repository/demo:<git-sha-12>"
        cloud_run_job = $job
        poster_verify_job = $posterVerifyJob
        cloud_run_service = $service
        service_iam = 'invoker_iam_check_disabled_with_app_access_gate'
        gcs_publication = $false
        steps = @(
            'verify_source_release',
            'build_and_verify_bundle',
            'validate_exact_poster_allowlist',
            'upload_private_release',
            'build_image',
            'deploy_ingest_job',
            'execute_and_wait_ingest_job',
            'require_zero_embedded_and_4664_skipped',
            'deploy_poster_verify_job',
            'execute_and_wait_poster_verify_job',
            'deploy_access_gated_service',
            'emit_redacted_result'
        )
    }
}

if ($PlanOnly) {
    New-DeployPlan -Mode 'plan' | ConvertTo-Json -Depth 8 -Compress
    exit 0
}

$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
$resolvedSourceRoot = (Resolve-Path -LiteralPath $SourceRoot).Path
if ([string]::IsNullOrWhiteSpace($BundleDirectory)) {
    $BundleDirectory = Join-Path $resolvedSourceRoot 'artifacts/rag-demo/v1.2-demo-deploy'
}
$bundlePathCandidate = [System.IO.Path]::GetFullPath($BundleDirectory)
$allowedBundleRoot = [System.IO.Path]::GetFullPath(
    (Join-Path $resolvedSourceRoot 'artifacts/rag-demo')
).TrimEnd([System.IO.Path]::DirectorySeparatorChar) + [System.IO.Path]::DirectorySeparatorChar
if (-not ($bundlePathCandidate + [System.IO.Path]::DirectorySeparatorChar).StartsWith(
    $allowedBundleRoot,
    [System.StringComparison]::OrdinalIgnoreCase
)) {
    throw 'bundle directory must remain below the source workspace artifacts/rag-demo directory'
}
$BundleDirectory = $bundlePathCandidate

$gcloudCommand = Get-Command gcloud -ErrorAction Stop
$script:Gcloud = $gcloudCommand.Source
$jobPollMilliseconds = 15000
$jobDeadlineSeconds = 86400
if ($TestJobPollMilliseconds -ne 0 -or $TestJobDeadlineSeconds -ne 0) {
    if (
        $TestJobPollMilliseconds -eq 0 -or
        $TestJobDeadlineSeconds -eq 0 -or
        $env:RAG_DEMO_TEST_MODE -ne 'offline-fake-gcloud' -or
        [string]::IsNullOrWhiteSpace($env:PYTEST_CURRENT_TEST) -or
        [System.IO.Path]::GetExtension($script:Gcloud) -ne '.ps1'
    ) {
        throw 'Job polling overrides are restricted to the offline pytest fake-gcloud gate'
    }
    $jobPollMilliseconds = $TestJobPollMilliseconds
    $jobDeadlineSeconds = $TestJobDeadlineSeconds
}

function New-GcloudStartInfo {
    param([Parameter(Mandatory = $true)][string[]]$Arguments)
    $startInfo = [System.Diagnostics.ProcessStartInfo]::new()
    foreach ($ambientGoogleVariable in @(
        'GOOGLE_API_KEY', 'GOOGLE_CLOUD_LOCATION', 'GOOGLE_CLOUD_PROJECT'
    )) {
        $null = $startInfo.Environment.Remove($ambientGoogleVariable)
    }
    if ([System.IO.Path]::GetExtension($script:Gcloud) -eq '.ps1') {
        $startInfo.FileName = (Get-Process -Id $PID).Path
        foreach ($hostArgument in @(
            '-NoLogo', '-NoProfile', '-NonInteractive', '-File', $script:Gcloud
        )) {
            $startInfo.ArgumentList.Add($hostArgument)
        }
    }
    else {
        $startInfo.FileName = $script:Gcloud
    }
    foreach ($gcloudArgument in $Arguments) {
        $startInfo.ArgumentList.Add($gcloudArgument)
    }
    $startInfo.UseShellExecute = $false
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    $startInfo.CreateNoWindow = $true
    return $startInfo
}

function Invoke-GcloudResult {
    param(
        [Parameter(Mandatory = $true)][string[]]$Arguments,
        [switch]$AllowFailure,
        [ValidateRange(1, 86400)][int]$TimeoutSeconds = 3600
    )
    $process = [System.Diagnostics.Process]::new()
    $process.StartInfo = New-GcloudStartInfo -Arguments $Arguments
    try {
        if (-not $process.Start()) {
            throw 'gcloud process did not start'
        }
        $standardOutput = $process.StandardOutput.ReadToEndAsync()
        $standardError = $process.StandardError.ReadToEndAsync()
        if (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
            $process.Kill($true)
            throw "gcloud command exceeded its redacted $TimeoutSeconds-second deadline"
        }
        $output = $standardOutput.GetAwaiter().GetResult()
        $errorOutput = $standardError.GetAwaiter().GetResult()
        $exitCode = $process.ExitCode
    }
    finally {
        $standardOutput = $null
        $standardError = $null
        $process.Dispose()
    }
    if ($exitCode -ne 0 -and -not $AllowFailure) {
        throw "gcloud command failed without exposing command output (exit $exitCode)"
    }
    return [pscustomobject]@{
        ExitCode = $exitCode
        Output = $output
        ErrorOutput = $errorOutput
    }
}

function Invoke-Gcloud {
    param(
        [Parameter(Mandatory = $true)][string[]]$Arguments,
        [ValidateRange(1, 86400)][int]$TimeoutSeconds = 3600
    )
    $result = Invoke-GcloudResult -Arguments $Arguments -TimeoutSeconds $TimeoutSeconds
    return $result.Output
}

function Invoke-GcloudJson {
    param(
        [Parameter(Mandatory = $true)][string[]]$Arguments,
        [ValidateRange(1, 86400)][int]$TimeoutSeconds = 3600
    )
    $text = Invoke-Gcloud -Arguments ($Arguments + '--format=json') -TimeoutSeconds $TimeoutSeconds
    if ([string]::IsNullOrWhiteSpace($text)) {
        throw 'gcloud returned no JSON result'
    }
    return ($text | ConvertFrom-Json)
}

function Get-GcsObjectDescription {
    param([Parameter(Mandatory = $true)][string]$Uri)
    $result = Invoke-GcloudResult -Arguments @(
        'storage', 'objects', 'describe', $Uri,
        "--project=$ProjectId",
        '--format=json'
    ) -AllowFailure -TimeoutSeconds 300
    if ($result.ExitCode -eq 0) {
        if ([string]::IsNullOrWhiteSpace($result.Output)) {
            throw 'gcloud returned no object description JSON'
        }
        $description = ConvertFrom-Json -InputObject $result.Output -NoEnumerate
        if ($description -is [System.Array]) {
            throw 'gcloud object description must be one JSON object'
        }
        return $description
    }
    if ($result.ErrorOutput -match '(?i)(\b404\b|not[ -]?found)') {
        return $null
    }
    throw "gcloud object lookup failed without exposing command output (exit $($result.ExitCode))"
}

function Get-ImmutableReleaseObjectSha256 {
    param([Parameter(Mandatory = $true)][object]$Description)

    if ($null -eq $Description -or $Description -isnot [pscustomobject]) {
        throw 'immutable release object description is not a JSON object'
    }
    $customFieldsProperty = $Description.PSObject.Properties['custom_fields']
    $legacyMetadataProperty = $Description.PSObject.Properties['metadata']
    if ($null -ne $customFieldsProperty -and $null -ne $legacyMetadataProperty) {
        throw 'immutable release object metadata shape is ambiguous'
    }
    if ($null -eq $customFieldsProperty -and $null -eq $legacyMetadataProperty) {
        throw 'immutable release object metadata is missing'
    }

    # gcloud 553 emits custom_fields; retain the previous metadata shape for SDK compatibility.
    if ($null -ne $customFieldsProperty) {
        $fields = $customFieldsProperty.Value
    }
    else {
        $fields = $legacyMetadataProperty.Value
    }
    if ($null -eq $fields -or $fields -isnot [pscustomobject]) {
        throw 'immutable release object metadata is not a JSON object'
    }
    $fieldProperties = @($fields.PSObject.Properties)
    if (
        $fieldProperties.Count -ne 1 -or
        $fieldProperties[0].Name -cne 'sha256' -or
        $fieldProperties[0].Value -isnot [string] -or
        [string]::IsNullOrWhiteSpace([string]$fieldProperties[0].Value)
    ) {
        throw 'immutable release object metadata is not the exact sha256 contract'
    }
    return [string]$fieldProperties[0].Value
}

function Assert-ImmutableReleaseObject {
    param(
        [Parameter(Mandatory = $true)][string]$LocalPath,
        [Parameter(Mandatory = $true)][string]$Uri,
        [Parameter(Mandatory = $true)][string]$ContentType,
        [Parameter(Mandatory = $true)][string]$Sha256
    )
    $description = Get-GcsObjectDescription -Uri $Uri
    if ($null -eq $description) {
        $createResult = Invoke-GcloudResult -Arguments @(
            'storage', 'cp', $LocalPath, $Uri,
            "--content-type=$ContentType",
            '--cache-control=no-store',
            "--custom-metadata=sha256=$Sha256",
            '--if-generation-match=0',
            "--project=$ProjectId",
            '--quiet'
        ) -AllowFailure
        if ($createResult.ExitCode -ne 0) {
            # A concurrent identical deployment may have won the generation-zero race.
            $description = Get-GcsObjectDescription -Uri $Uri
            if ($null -eq $description) {
                throw 'immutable release object creation failed without a verifiable winner'
            }
        }
        else {
            $description = Get-GcsObjectDescription -Uri $Uri
        }
    }
    $actualSha256 = Get-ImmutableReleaseObjectSha256 -Description $description
    if (
        $actualSha256 -cne $Sha256 -or
        [int64]$description.size -ne (Get-Item -LiteralPath $LocalPath).Length -or
        $description.content_type -ne $ContentType -or
        $description.cache_control -ne 'no-store'
    ) {
        throw 'immutable release object exists with different bytes or metadata'
    }
}

function New-LocalStartInfo {
    param(
        [Parameter(Mandatory = $true)][string]$Executable,
        [Parameter(Mandatory = $true)][string[]]$Arguments,
        [Parameter(Mandatory = $true)][string]$WorkingDirectory
    )
    $command = Get-Command $Executable -ErrorAction Stop
    $startInfo = [System.Diagnostics.ProcessStartInfo]::new()
    if ([System.IO.Path]::GetExtension($command.Source) -eq '.ps1') {
        $startInfo.FileName = (Get-Process -Id $PID).Path
        foreach ($hostArgument in @(
            '-NoLogo', '-NoProfile', '-NonInteractive', '-File', $command.Source
        )) {
            $startInfo.ArgumentList.Add($hostArgument)
        }
    }
    else {
        $startInfo.FileName = $command.Source
    }
    foreach ($argument in $Arguments) {
        $startInfo.ArgumentList.Add($argument)
    }
    $startInfo.WorkingDirectory = $WorkingDirectory
    $startInfo.UseShellExecute = $false
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    $startInfo.CreateNoWindow = $true
    return $startInfo
}

function Invoke-Local {
    param(
        [Parameter(Mandatory = $true)][string]$Executable,
        [Parameter(Mandatory = $true)][string[]]$Arguments,
        [Parameter(Mandatory = $true)][string]$WorkingDirectory,
        [ValidateRange(1, 86400)][int]$TimeoutSeconds = 1800
    )
    $process = [System.Diagnostics.Process]::new()
    $process.StartInfo = New-LocalStartInfo `
        -Executable $Executable `
        -Arguments $Arguments `
        -WorkingDirectory $WorkingDirectory
    try {
        if (-not $process.Start()) {
            throw "$Executable process did not start"
        }
        $standardOutput = $process.StandardOutput.ReadToEndAsync()
        $standardError = $process.StandardError.ReadToEndAsync()
        if (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
            $process.Kill($true)
            throw "$Executable exceeded its redacted $TimeoutSeconds-second deadline"
        }
        $output = $standardOutput.GetAwaiter().GetResult()
        $null = $standardError.GetAwaiter().GetResult()
        $exitCode = $process.ExitCode
    }
    finally {
        $standardOutput = $null
        $standardError = $null
        $process.Dispose()
    }
    if ($exitCode -ne 0) {
        throw "$Executable failed without exposing command output (exit $exitCode)"
    }
    return $output
}

function Get-ExactGitCommit {
    $commit = (Invoke-Local -Executable 'git' -Arguments @(
        'rev-parse', '--verify', 'HEAD^{commit}'
    ) -WorkingDirectory $repoRoot).Trim()
    if ($commit -cnotmatch '^(?:[0-9a-f]{40}|[0-9a-f]{64})$') {
        throw 'git did not return one full immutable commit identity'
    }
    return $commit
}

function Assert-GitSourcePinned {
    param([Parameter(Mandatory = $true)][string]$ExpectedCommit)
    $status = Invoke-Local -Executable 'git' -Arguments @(
        'status', '--porcelain', '--untracked-files=all'
    ) -WorkingDirectory $repoRoot
    if (-not [string]::IsNullOrWhiteSpace($status)) {
        throw 'deployment source changed after its immutable commit was captured'
    }
    if ((Get-ExactGitCommit) -cne $ExpectedCommit) {
        throw 'deployment source commit changed after its immutable commit was captured'
    }
}

function Assert-TemporaryBuildRoot {
    param([Parameter(Mandatory = $true)][string]$Path)
    $temporaryBase = [System.IO.Path]::GetFullPath(
        [System.IO.Path]::GetTempPath()
    ).TrimEnd([System.IO.Path]::DirectorySeparatorChar)
    $resolved = (Resolve-Path -LiteralPath $Path).Path
    $item = Get-Item -LiteralPath $resolved -Force
    if (
        -not $item.PSIsContainer -or
        ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0 -or
        [System.IO.Path]::GetDirectoryName($resolved) -ne $temporaryBase -or
        [System.IO.Path]::GetFileName($resolved) -notmatch '^hk-rag-build-[0-9a-f]{32}$'
    ) {
        throw 'temporary Cloud Build root failed its exact safety boundary'
    }
    return $resolved
}

function New-TemporaryBuildRoot {
    $temporaryBase = [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath())
    $candidate = Join-Path $temporaryBase "hk-rag-build-$([Guid]::NewGuid().ToString('N'))"
    if (Test-Path -LiteralPath $candidate) {
        throw 'temporary Cloud Build root unexpectedly already exists'
    }
    $null = New-Item -ItemType Directory -Path $candidate
    return Assert-TemporaryBuildRoot -Path $candidate
}

function Assert-CommittedBuildContext {
    param([Parameter(Mandatory = $true)][string]$ContextPath)
    $resolvedContext = (Resolve-Path -LiteralPath $ContextPath).Path
    if (Test-Path -LiteralPath (Join-Path $resolvedContext '.git')) {
        throw 'committed Cloud Build context contains Git control data'
    }
    foreach ($entry in Get-ChildItem -LiteralPath $resolvedContext -Recurse -Force) {
        if (($entry.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw 'committed Cloud Build context contains a reparse entry'
        }
        $relative = [System.IO.Path]::GetRelativePath(
            $resolvedContext, $entry.FullName
        ).Replace([System.IO.Path]::DirectorySeparatorChar, '/')
        $segments = @($relative -split '/')
        if (
            -not $entry.PSIsContainer -and
            (
                $entry.Name -eq '.env' -or
                $entry.Extension -eq '.pem' -or
                $entry.Name -match '^(?:key|.*_key)\.json$' -or
                $segments -contains 'credentials'
            )
        ) {
            throw 'committed Cloud Build context contains a forbidden credential path'
        }
    }
    foreach ($requiredPath in @('Dockerfile', 'pyproject.toml', 'uv.lock', 'src')) {
        if (-not (Test-Path -LiteralPath (Join-Path $resolvedContext $requiredPath))) {
            throw 'committed Cloud Build context is missing an image input'
        }
    }
}

function Remove-TemporaryBuildRoot {
    param([Parameter(Mandatory = $true)][string]$Path)
    $validated = Assert-TemporaryBuildRoot -Path $Path
    Remove-Item -LiteralPath $validated -Recurse -Force
}

function Get-ObjectProperty {
    param(
        [AllowNull()][object]$Object,
        [Parameter(Mandatory = $true)][string]$Name
    )
    if ($null -eq $Object) {
        return $null
    }
    $property = $Object.PSObject.Properties[$Name]
    if ($null -eq $property) {
        return $null
    }
    return $property.Value
}

function Get-EnabledSecretVersion {
    param([Parameter(Mandatory = $true)][string]$Name)
    $versions = @(Invoke-GcloudJson -Arguments @(
        'secrets', 'versions', 'list', $Name,
        '--filter=state=ENABLED',
        '--limit=2',
        "--project=$ProjectId"
    ))
    if ($versions.Count -ne 1) {
        throw 'demo access secret must have exactly one enabled numeric version'
    }
    $state = Get-ObjectProperty -Object $versions[0] -Name 'state'
    $versionName = Get-ObjectProperty -Object $versions[0] -Name 'name'
    $prefix = "projects/$projectNumber/secrets/$Name/versions/"
    if (
        $state -cne 'ENABLED' -or
        $versionName -isnot [string] -or
        -not $versionName.StartsWith($prefix, [System.StringComparison]::Ordinal)
    ) {
        throw 'demo access secret enabled version metadata is invalid'
    }
    $version = $versionName.Substring($prefix.Length)
    if ($version -cnotmatch '^[1-9][0-9]*$') {
        throw 'demo access secret enabled version is not numeric'
    }
    return $version
}

function ConvertTo-ControlledExecutionId {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string]$JobName
    )
    $shortPattern = '^' + [regex]::Escape($JobName) + '-[a-z0-9]{5}$'
    if ($Name -cmatch $shortPattern) {
        return $Name
    }

    $fullPrefix = "projects/$ProjectId/locations/$Region/jobs/$JobName/executions/"
    if (-not $Name.StartsWith($fullPrefix, [System.StringComparison]::Ordinal)) {
        throw 'Cloud Run Job returned an execution identity outside the exact job scope'
    }
    $shortName = $Name.Substring($fullPrefix.Length)
    if ($shortName -cnotmatch $shortPattern) {
        throw 'Cloud Run Job returned an invalid execution identity'
    }
    return $shortName
}

function Get-ControlledExecutionId {
    param(
        [Parameter(Mandatory = $true)][object]$Execution,
        [Parameter(Mandatory = $true)][string]$JobName
    )
    $topLevelName = [string](Get-ObjectProperty -Object $Execution -Name 'name')
    $metadata = Get-ObjectProperty -Object $Execution -Name 'metadata'
    $metadataName = [string](Get-ObjectProperty -Object $metadata -Name 'name')
    $names = @(@($topLevelName, $metadataName) | Where-Object {
        -not [string]::IsNullOrWhiteSpace($_)
    })
    if ($names.Count -eq 0) {
        throw 'Cloud Run Job returned an invalid execution identity'
    }

    $executionIds = @($names | ForEach-Object {
        ConvertTo-ControlledExecutionId -Name $_ -JobName $JobName
    } | Select-Object -Unique)
    if ($executionIds.Count -ne 1) {
        throw 'Cloud Run Job returned ambiguous execution identities'
    }
    return [string]$executionIds[0]
}

function Get-ExecutionCompletedStatus {
    param([Parameter(Mandatory = $true)][object]$Execution)
    $completionStatus = [string](Get-ObjectProperty -Object $Execution -Name 'completionStatus')
    if ($completionStatus -eq 'EXECUTION_SUCCEEDED') {
        return 'True'
    }
    if ($completionStatus -in @('EXECUTION_FAILED', 'EXECUTION_CANCELLED')) {
        return 'False'
    }
    if ($completionStatus -in @(
        'COMPLETION_STATUS_UNSPECIFIED', 'EXECUTION_RUNNING', 'EXECUTION_PENDING'
    )) {
        return 'Unknown'
    }
    if (-not [string]::IsNullOrWhiteSpace($completionStatus)) {
        throw 'Cloud Run Job execution returned an invalid completionStatus'
    }
    $statusObject = Get-ObjectProperty -Object $Execution -Name 'status'
    $conditionsValue = Get-ObjectProperty -Object $statusObject -Name 'conditions'
    if ($null -eq $conditionsValue) {
        $conditionsValue = Get-ObjectProperty -Object $Execution -Name 'conditions'
    }
    $conditions = @($conditionsValue)
    $completed = @($conditions | Where-Object {
        (Get-ObjectProperty -Object $_ -Name 'type') -eq 'Completed'
    })
    if ($completed.Count -gt 1) {
        throw 'Cloud Run Job execution returned duplicate Completed conditions'
    }
    if ($completed.Count -eq 0) {
        return 'Unknown'
    }
    $status = [string](Get-ObjectProperty -Object $completed[0] -Name 'status')
    if ([string]::IsNullOrWhiteSpace($status)) {
        $state = [string](Get-ObjectProperty -Object $completed[0] -Name 'state')
        $status = switch ($state) {
            'CONDITION_SUCCEEDED' { 'True' }
            'CONDITION_FAILED' { 'False' }
            'CONDITION_PENDING' { 'Unknown' }
            'CONDITION_RECONCILING' { 'Unknown' }
            'STATE_UNSPECIFIED' { 'Unknown' }
            default { throw 'Cloud Run Job execution returned an invalid Completed state' }
        }
    }
    if ($status -notin @('True', 'False', 'Unknown')) {
        throw 'Cloud Run Job execution returned an invalid Completed status'
    }
    return $status
}

function Assert-NoActiveJobExecution {
    param([Parameter(Mandatory = $true)][string]$JobName)
    $executions = @(Invoke-GcloudJson -Arguments @(
        'run', 'jobs', 'executions', 'list',
        "--job=$JobName",
        "--region=$Region",
        "--project=$ProjectId"
    ) -TimeoutSeconds 300)
    foreach ($candidate in $executions) {
        $candidateId = Get-ControlledExecutionId -Execution $candidate -JobName $JobName
        if ((Get-ExecutionCompletedStatus -Execution $candidate) -eq 'Unknown') {
            throw "Cloud Run Job already has active execution $candidateId"
        }
    }
}

function Wait-JobExecution {
    param(
        [Parameter(Mandatory = $true)][string]$ExecutionId,
        [Parameter(Mandatory = $true)][string]$JobName
    )
    $stopwatch = [System.Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        $execution = Invoke-GcloudJson -Arguments @(
            'run', 'jobs', 'executions', 'describe', $ExecutionId,
            "--region=$Region",
            "--project=$ProjectId"
        ) -TimeoutSeconds 300
        $observedId = Get-ControlledExecutionId -Execution $execution -JobName $JobName
        if ($observedId -cne $ExecutionId) {
            throw "Cloud Run Job execution identity drifted from $ExecutionId"
        }
        $completedStatus = Get-ExecutionCompletedStatus -Execution $execution
        if ($completedStatus -eq 'True') {
            return $ExecutionId
        }
        if ($completedStatus -eq 'False') {
            throw "Cloud Run Job execution $ExecutionId completed unsuccessfully"
        }
        if ($stopwatch.Elapsed.TotalSeconds -ge $jobDeadlineSeconds) {
            throw "Cloud Run Job execution $ExecutionId exceeded the controlled polling deadline"
        }
        Start-Sleep -Milliseconds $jobPollMilliseconds
    }
}

function Assert-ExactBundleContract {
    param([object]$Verification)
    if (
        $Verification.valid -ne $true -or
        [int]$Verification.movie_count -ne 4658 -or
        [int]$Verification.poster_row_count -ne 4658 -or
        [int]$Verification.primary_poster_row_count -ne 4658 -or
        [int]$Verification.approved_poster_object_count -ne 4545 -or
        [int]$Verification.unavailable_poster_row_count -ne 113 -or
        [int]$Verification.document_count -ne 2 -or
        [int]$Verification.pdf_passage_count -ne 6 -or
        [int]$Verification.embedding_dimension -ne 768 -or
        $Verification.embedding_model -ne 'gemini-embedding-2'
    ) {
        throw 'verified RAG bundle does not match the literal deployment contract'
    }
}

function Assert-ExactPosterAllowlist {
    param([string]$RagBundlePath)
    $approved = [System.Collections.Generic.Dictionary[string, object]]::new(
        [System.StringComparer]::Ordinal
    )
    $primaryCount = 0
    $posterCount = 0
    Get-Content -LiteralPath $RagBundlePath -Encoding utf8 | ForEach-Object {
        $record = $_ | ConvertFrom-Json
        if ($record.record_kind -ne 'poster') {
            return
        }
        $posterCount += 1
        if ($record.is_primary -ne $true) {
            throw 'RAG bundle contains a non-primary poster-state row'
        }
        $primaryCount += 1
        if ($record.quality_status -in @('machine_passed', 'manual_approved')) {
            $expectedKey = "$posterPrefix$($record.movie_id).webp"
            if (
                $record.derived_object_uri -ne $expectedKey -or
                $record.derived_mime_type -ne 'image/webp' -or
                -not ($record.derived_content_sha256 -match '^[0-9a-f]{64}$') -or
                [int64]$record.derived_byte_length -lt 1
            ) {
                throw 'approved poster identity is outside the canonical allowlist'
            }
            $approved.Add([string]$record.movie_id, $record)
        }
    }
    if ($posterCount -ne 4658 -or $primaryCount -ne 4658 -or $approved.Count -ne 4545) {
        throw 'poster allowlist counts do not match the release contract'
    }

    $derivedRoot = Join-Path $resolvedSourceRoot 'assets/posters/derived'
    $resolvedDerivedRoot = (Resolve-Path -LiteralPath $derivedRoot).Path
    $files = @(Get-ChildItem -LiteralPath $resolvedDerivedRoot -Force)
    if ($files.Count -ne 4545 -or $files.Where({ -not $_.PSIsContainer }).Count -ne 4545) {
        throw 'derived poster directory is not the exact 4,545-file allowlist'
    }
    foreach ($file in $files) {
        if (
            $file.PSIsContainer -or
            $file.LinkType -or
            $file.Extension -cne '.webp' -or
            -not $approved.ContainsKey($file.BaseName)
        ) {
            throw 'derived poster directory contains a non-allowlisted entry'
        }
        $record = $approved[$file.BaseName]
        if (
            [int64]$record.derived_byte_length -ne $file.Length -or
            (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash.ToLowerInvariant() -ne
                $record.derived_content_sha256
        ) {
            throw 'derived poster bytes changed after bundle construction'
        }
    }
    return $resolvedDerivedRoot
}

$trackedStatus = Invoke-Local -Executable 'git' -Arguments @(
    'status', '--porcelain', '--untracked-files=all'
) -WorkingDirectory $repoRoot
if (-not [string]::IsNullOrWhiteSpace($trackedStatus)) {
    throw 'deployment requires a clean worktree so the image tag identifies its source'
}
$gitCommit = Get-ExactGitCommit
$gitSha = $gitCommit.Substring(0, 12)

$null = Invoke-Local -Executable 'uv' -Arguments @(
    'run', 'hk-movie-rag', 'verify-release',
    (Join-Path $resolvedSourceRoot 'data/release/v1.2/release_manifest.json')
) -WorkingDirectory $repoRoot

$null = Invoke-Local -Executable 'uv' -Arguments @(
    'run', 'hk-movie-rag', 'build-rag-bundle',
    '--source-root', $resolvedSourceRoot,
    '--config', (Join-Path $repoRoot 'config/rag_demo.yaml'),
    '--output', $BundleDirectory
) -WorkingDirectory $repoRoot

$manifestPath = Join-Path $BundleDirectory 'rag_release_manifest.json'
$ragBundlePath = Join-Path $BundleDirectory 'rag_bundle.jsonl'
$verificationText = Invoke-Local -Executable 'uv' -Arguments @(
    'run', 'hk-movie-rag', 'verify-rag-bundle', $manifestPath
) -WorkingDirectory $repoRoot
$verification = $verificationText | ConvertFrom-Json
Assert-ExactBundleContract -Verification $verification
$derivedRoot = Assert-ExactPosterAllowlist -RagBundlePath $ragBundlePath
Assert-GitSourcePinned -ExpectedCommit $gitCommit

# Fail closed if provisioning drifted before any release upload.
$bucketDescription = Invoke-GcloudJson -Arguments @(
    'storage', 'buckets', 'describe', "gs://$bucket", "--project=$ProjectId"
)
if (
    $bucketDescription.location -ne 'US-CENTRAL1' -or
    $bucketDescription.uniform_bucket_level_access -ne $true -or
    $bucketDescription.public_access_prevention -ne 'enforced'
) {
    throw 'release bucket is not the expected private, uniform-access bucket'
}

$manifestSha = (Get-FileHash -LiteralPath $manifestPath -Algorithm SHA256).Hash.ToLowerInvariant()
$bundleSha = (Get-FileHash -LiteralPath $ragBundlePath -Algorithm SHA256).Hash.ToLowerInvariant()
Assert-ImmutableReleaseObject `
    -LocalPath $manifestPath `
    -Uri "gs://$bucket/$manifestObject" `
    -ContentType 'application/json' `
    -Sha256 $manifestSha
Assert-ImmutableReleaseObject `
    -LocalPath $ragBundlePath `
    -Uri "gs://$bucket/$bundleObject" `
    -ContentType 'application/x-ndjson' `
    -Sha256 $bundleSha
$null = Invoke-Gcloud -Arguments @(
    'storage', 'rsync', $derivedRoot, "gs://$bucket/$posterPrefix",
    '--recursive',
    '--checksums-only',
    '--if-generation-match=0',
    '--content-type=image/webp',
    '--cache-control=private,no-store',
    "--project=$ProjectId",
    '--quiet'
)

$remotePosterText = Invoke-Gcloud -Arguments @(
    'storage', 'ls', "gs://$bucket/$posterPrefix**",
    "--project=$ProjectId"
)
$remotePosterObjects = @(
    $remotePosterText -split "`r?`n" |
        Where-Object { -not [string]::IsNullOrWhiteSpace($_) } |
        ForEach-Object { $_.Trim() }
)
if ($remotePosterObjects.Count -ne 4545) {
    throw 'remote poster prefix does not contain exactly 4,545 total objects'
}
$expectedPosterObjects = @(
    Get-ChildItem -LiteralPath $derivedRoot -File |
        ForEach-Object { "gs://$bucket/$posterPrefix$($_.Name)" } |
        Sort-Object
)
if (Compare-Object -ReferenceObject $expectedPosterObjects -DifferenceObject @(
    $remotePosterObjects | Sort-Object
)) {
    throw 'remote poster object identities differ from the canonical local allowlist'
}

$imageRepository = "$Region-docker.pkg.dev/$ProjectId/$repository/demo"
$image = "$imageRepository`:$gitSha"
$temporaryBuildRoot = New-TemporaryBuildRoot
try {
    $archivePath = Join-Path $temporaryBuildRoot 'committed-source.zip'
    $buildContext = Join-Path $temporaryBuildRoot 'context'
    $null = Invoke-Local -Executable 'git' -Arguments @(
        'archive', '--format=zip', "--output=$archivePath", $gitCommit
    ) -WorkingDirectory $repoRoot -TimeoutSeconds 300
    $null = New-Item -ItemType Directory -Path $buildContext
    [System.IO.Compression.ZipFile]::ExtractToDirectory($archivePath, $buildContext)
    Assert-CommittedBuildContext -ContextPath $buildContext
    $null = Invoke-Gcloud -Arguments @(
        'builds', 'submit', $buildContext,
        '--tag', $image,
        "--project=$ProjectId",
        '--quiet'
    )
}
finally {
    Remove-TemporaryBuildRoot -Path $temporaryBuildRoot
}
$imageDescription = Invoke-GcloudJson -Arguments @(
    'artifacts', 'docker', 'images', 'describe', $image,
    "--project=$ProjectId"
)
$imageDigest = $imageDescription.image_summary.digest
if ([string]::IsNullOrWhiteSpace($imageDigest)) {
    $imageDigest = $imageDescription.imageSummary.digest
}
if ($imageDigest -notmatch '^sha256:[0-9a-f]{64}$') {
    throw 'Artifact Registry did not return an immutable image digest'
}
$immutableImage = "$imageRepository@$imageDigest"

$instanceDescription = Invoke-GcloudJson -Arguments @(
    'sql', 'instances', 'describe', $instance, "--project=$ProjectId"
)
$instanceConnection = $instanceDescription.connectionName
if ($instanceConnection -ne "$ProjectId`:$Region`:$instance") {
    throw 'Cloud SQL connection identity does not match the exact deployment contract'
}

$jobEnvironment = @(
    "DB_NAME=$database",
    "DB_USER=$databaseUser",
    "INSTANCE_CONNECTION_NAME=$instanceConnection",
    "RAG_GCP_PROJECT_ID=$ProjectId",
    'RAG_VERTEX_LOCATION=global'
) -join ','
$manifestUri = "gs://$bucket/$manifestObject"
$null = Invoke-Gcloud -Arguments @(
    'run', 'jobs', 'deploy', $job,
    '--image', $immutableImage,
    "--region=$Region",
    "--service-account=$serviceAccount",
    '--set-cloudsql-instances', $instanceConnection,
    '--set-env-vars', $jobEnvironment,
    '--set-secrets', "DB_PASSWORD=$dbSecret`:latest",
    '--command=hk-movie-rag',
    '--args', "ingest-rag-bundle,$manifestUri,--require-existing-active,--require-embedded,0,--require-skipped,4664",
    '--tasks=1',
    '--max-retries=0',
    '--task-timeout=86400s',
    '--cpu=2',
    '--memory=2Gi',
    "--project=$ProjectId",
    '--quiet'
)
Assert-NoActiveJobExecution -JobName $job
$execution = Invoke-GcloudJson -Arguments @(
    'run', 'jobs', 'execute', $job,
    "--region=$Region",
    "--project=$ProjectId",
    '--quiet'
)
$executionId = Get-ControlledExecutionId -Execution $execution -JobName $job
$null = Wait-JobExecution -ExecutionId $executionId -JobName $job

$posterVerifyEnvironment = @(
    "DB_NAME=$database",
    "DB_USER=$databaseUser",
    "INSTANCE_CONNECTION_NAME=$instanceConnection",
    "GOOGLE_CLOUD_PROJECT=$ProjectId"
) -join ','
$null = Invoke-Gcloud -Arguments @(
    'run', 'jobs', 'deploy', $posterVerifyJob,
    '--image', $immutableImage,
    "--region=$Region",
    "--service-account=$serviceAccount",
    '--set-cloudsql-instances', $instanceConnection,
    '--set-env-vars', $posterVerifyEnvironment,
    '--set-secrets', "DB_PASSWORD=$dbSecret`:latest",
    '--command=hk-movie-rag',
    '--args', "verify-poster-fleet,--release-id,$releaseId,--bucket,$bucket,--workers,16",
    '--tasks=1',
    '--max-retries=0',
    '--task-timeout=86400s',
    '--cpu=2',
    '--memory=2Gi',
    "--project=$ProjectId",
    '--quiet'
)
Assert-NoActiveJobExecution -JobName $posterVerifyJob
$posterVerifyExecution = Invoke-GcloudJson -Arguments @(
    'run', 'jobs', 'execute', $posterVerifyJob,
    "--region=$Region",
    "--project=$ProjectId",
    '--quiet'
)
$posterVerifyExecutionId = Get-ControlledExecutionId `
    -Execution $posterVerifyExecution `
    -JobName $posterVerifyJob
$null = Wait-JobExecution `
    -ExecutionId $posterVerifyExecutionId `
    -JobName $posterVerifyJob

$serviceEnvironment = @(
    "GOOGLE_CLOUD_PROJECT=$ProjectId",
    'VERTEX_LOCATION=global',
    "RAG_RELEASE_ID=$releaseId",
    'RAG_EMBEDDING_MODEL=gemini-embedding-2',
    'RAG_EMBEDDING_DIMENSION=768',
    'RAG_GENERATION_MODEL=gemini-3.5-flash-lite',
    "RAG_RELEASE_BUCKET=$bucket",
    "DB_NAME=$database",
    "DB_USER=$databaseUser",
    "INSTANCE_CONNECTION_NAME=$instanceConnection"
) -join ','
$demoSecretVersion = Get-EnabledSecretVersion -Name $demoSecret
$null = Invoke-Gcloud -Arguments @(
    'run', 'deploy', $service,
    '--image', $immutableImage,
    "--region=$Region",
    "--service-account=$serviceAccount",
    '--set-cloudsql-instances', $instanceConnection,
    '--set-env-vars', $serviceEnvironment,
    '--set-secrets', "DB_PASSWORD=$dbSecret`:latest,RAG_DEMO_ACCESS_KEY=$demoSecret`:$demoSecretVersion",
    '--no-invoker-iam-check',
    '--port=8080',
    '--cpu=1',
    '--memory=1Gi',
    '--concurrency=20',
    '--min-instances=0',
    '--max-instances=3',
    '--timeout=300s',
    "--project=$ProjectId",
    '--quiet'
)
$null = Invoke-Gcloud -Arguments @(
    'run', 'services', 'update-traffic', $service,
    '--to-latest',
    "--region=$Region",
    "--project=$ProjectId",
    '--quiet'
)
$serviceDescription = Invoke-GcloudJson -Arguments @(
    'run', 'services', 'describe', $service,
    "--region=$Region",
    "--project=$ProjectId"
)
$serviceStatus = Get-ObjectProperty -Object $serviceDescription -Name 'status'
$serviceUrl = Get-ObjectProperty -Object $serviceStatus -Name 'url'
$latestCreatedRevision = Get-ObjectProperty `
    -Object $serviceStatus `
    -Name 'latestCreatedRevisionName'
$latestReadyRevision = Get-ObjectProperty `
    -Object $serviceStatus `
    -Name 'latestReadyRevisionName'
if (
    $latestCreatedRevision -isnot [string] -or
    [string]::IsNullOrWhiteSpace($latestCreatedRevision) -or
    $latestReadyRevision -isnot [string] -or
    $latestCreatedRevision -cne $latestReadyRevision
) {
    throw 'Cloud Run latest created revision is not the exact latest ready revision'
}
$revision = $latestCreatedRevision
$traffic = @(Get-ObjectProperty -Object $serviceStatus -Name 'traffic')
if ($traffic.Count -ne 1) {
    throw 'Cloud Run service traffic is not one exact 100-percent revision'
}
$trafficRevision = Get-ObjectProperty -Object $traffic[0] -Name 'revisionName'
$trafficPercent = Get-ObjectProperty -Object $traffic[0] -Name 'percent'
$trafficTag = Get-ObjectProperty -Object $traffic[0] -Name 'tag'
if (
    $trafficRevision -isnot [string] -or
    $trafficRevision -cne $revision -or
    $trafficPercent -isnot [long] -or
    $trafficPercent -ne 100 -or
    -not [string]::IsNullOrWhiteSpace([string]$trafficTag)
) {
    throw 'Cloud Run service traffic is not one exact untagged 100-percent latest revision'
}
$serviceMetadata = Get-ObjectProperty -Object $serviceDescription -Name 'metadata'
$serviceAnnotations = Get-ObjectProperty -Object $serviceMetadata -Name 'annotations'
$invokerIamDisabled = Get-ObjectProperty `
    -Object $serviceAnnotations `
    -Name 'run.googleapis.com/invoker-iam-disabled'
if ($invokerIamDisabled -cne 'true') {
    throw 'Cloud Run service invoker IAM check is not disabled after deployment'
}
if ($serviceUrl -notmatch '^https://.+\.run\.app$' -or [string]::IsNullOrWhiteSpace($revision)) {
    throw 'Cloud Run service did not become ready with a usable HTTPS URL'
}
$revisionDescription = Invoke-GcloudJson -Arguments @(
    'run', 'revisions', 'describe', $revision,
    "--region=$Region",
    "--project=$ProjectId"
)
$revisionMetadata = Get-ObjectProperty -Object $revisionDescription -Name 'metadata'
$describedRevision = Get-ObjectProperty -Object $revisionMetadata -Name 'name'
if ($describedRevision -isnot [string] -or $describedRevision -cne $revision) {
    throw 'Cloud Run served revision identity does not match the exact latest revision'
}
$revisionStatus = Get-ObjectProperty -Object $revisionDescription -Name 'status'
$readyConditions = @(
    @(Get-ObjectProperty -Object $revisionStatus -Name 'conditions') |
        Where-Object { (Get-ObjectProperty -Object $_ -Name 'type') -ceq 'Ready' }
)
if (
    $readyConditions.Count -ne 1 -or
    (Get-ObjectProperty -Object $readyConditions[0] -Name 'status') -cne 'True'
) {
    throw 'Cloud Run served revision is not Ready'
}
$revisionSpec = Get-ObjectProperty -Object $revisionDescription -Name 'spec'
$revisionContainers = @(Get-ObjectProperty -Object $revisionSpec -Name 'containers')
if (
    $revisionContainers.Count -ne 1 -or
    (Get-ObjectProperty -Object $revisionContainers[0] -Name 'image') -cne $immutableImage
) {
    throw 'Cloud Run served revision does not use the exact immutable image'
}

[ordered]@{
    schema_version = 'rag-demo-deployment-result/v1'
    project_id = $ProjectId
    region = $Region
    release_id = $releaseId
    service_url = $serviceUrl
    revision = $revision
    image = $immutableImage
    image_digest = $imageDigest
    job_execution = $executionId
    poster_verify_execution = $posterVerifyExecutionId
    bundle_sha256 = $bundleSha
    manifest_sha256 = $manifestSha
    poster_object_count = 4545
    access_code = '[SECRET_MANAGER:hk-rag-demo-key]'
} | ConvertTo-Json -Depth 5 -Compress
