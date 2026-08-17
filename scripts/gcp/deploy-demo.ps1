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

    [Parameter()]
    [switch]$EnableGraphAtlas,

    [Parameter()]
    [System.IO.DirectoryInfo]$GraphProjectionDirectory,

    [Parameter(DontShow = $true)]
    [ValidateRange(0, 60000)]
    [int]$TestJobPollMilliseconds = 0,

    [Parameter(DontShow = $true)]
    [ValidateRange(0, 86400)]
    [int]$TestJobDeadlineSeconds = 0,

    [Parameter(DontShow = $true)]
    [string]$TestCloudRunV2Origin = '',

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
$graphProjectionId = 'v1.2-kg1'
$graphPrefix = 'graph/v1.2-kg1/'
$graphCandidateTag = 'graph-atlas-candidate'
$packagedGraphProjectionSha256 = '39b14a981d063b85f87154f50d5dc5dba89e9c2d7623c30ca19a8aa91613190b'
$packagedGraphAssetSha256 = '6b366a8557116695ac8cfcccc998f36ffc8cef6135e12100db45fdb26f98f051'
$script:ChildSecretVariables = @(
    'RAG_DEMO_ACCESS_KEY',
    'DB_PASSWORD',
    'DATABASE_URL',
    'DB_URL',
    'RAG_DATABASE_URL',
    'HK_MOVIE_RAG_DATABASE_URL',
    'HK_MOVIE_RAG_TEST_DATABASE_URL',
    'PGPASSWORD',
    'GOOGLE_API_KEY',
    'RAG_EXPECTED_PRIVATE_BUCKET'
)
$script:LocalOnlyCredentialVariables = @('GOOGLE_APPLICATION_CREDENTIALS')

if ($EnableGraphAtlas -and $null -eq $GraphProjectionDirectory) {
    throw 'GraphProjectionDirectory is required when Graph Atlas is enabled'
}
if (-not $EnableGraphAtlas -and $null -ne $GraphProjectionDirectory) {
    throw 'GraphProjectionDirectory is forbidden when Graph Atlas is disabled'
}

function New-DeployPlan {
    param([string]$Mode)
    $steps = if ($EnableGraphAtlas) {
        @(
            'verify_graph_projection',
            'verify_source_release',
            'build_and_verify_bundle',
            'validate_exact_poster_allowlist',
            'smoke_prior_stable_before_mutation',
            'upload_private_release',
            'upload_graph_entities',
            'upload_graph_aliases',
            'upload_graph_edges',
            'upload_graph_manifest_last',
            'build_image',
            'deploy_ingest_job',
            'execute_and_wait_ingest_job',
            'require_zero_embedded_and_4664_skipped',
            'activate_graph_with_existing_ingest_job',
            'require_exact_graph_runtime_summary',
            'deploy_poster_verify_job',
            'execute_and_wait_poster_verify_job',
            'deploy_tagged_no_traffic_candidate',
            'smoke_candidate_before_promotion',
            'promote_with_etag_cas',
            'smoke_stable_service',
            'remove_owned_candidate_tag_with_etag_cas',
            'emit_redacted_result'
        )
    }
    else {
        @(
            'verify_source_release',
            'build_and_verify_bundle',
            'validate_exact_poster_allowlist',
            'smoke_prior_stable_before_mutation',
            'upload_private_release',
            'build_image',
            'deploy_ingest_job',
            'execute_and_wait_ingest_job',
            'require_zero_embedded_and_4664_skipped',
            'deploy_poster_verify_job',
            'execute_and_wait_poster_verify_job',
            'deploy_tagged_no_traffic_candidate',
            'smoke_candidate_before_promotion',
            'promote_with_etag_cas',
            'smoke_stable_service',
            'remove_owned_candidate_tag_with_etag_cas',
            'emit_redacted_result'
        )
    }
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
        source_workspace_mutations = [ordered]@{
            ignored_generated_roots = @('artifacts/', 'assets/posters/')
            default_bundle_directory = 'artifacts/rag-demo/v1.2-demo-deploy/'
            derived_poster_directory = 'assets/posters/derived/'
            governed_source_inputs_mutated = $false
        }
        image_template = "$Region-docker.pkg.dev/$ProjectId/$repository/demo:<git-sha-12>"
        cloud_run_job = $job
        poster_verify_job = $posterVerifyJob
        cloud_run_service = $service
        service_iam = 'invoker_iam_check_disabled_with_app_access_gate'
        gcs_publication = $false
        graph_atlas = [ordered]@{
            enabled = [bool]$EnableGraphAtlas
            projection_id = if ($EnableGraphAtlas) { $graphProjectionId } else { $null }
            destination_prefix = if ($EnableGraphAtlas) { $graphPrefix } else { $null }
            candidate_tag = $graphCandidateTag
            publication = if ($EnableGraphAtlas) {
                [ordered]@{
                    ordered_objects = @(
                        'kg_entities.jsonl',
                        'kg_aliases.jsonl',
                        'kg_edges.jsonl',
                        'kg_projection_manifest.json'
                    )
                    create_only = $true
                    manifest_last = $true
                    remote_byte_proof = 'provider_md5_plus_sha256_metadata'
                    cache_control = 'private,no-store'
                }
            }
            else { $null }
            activation_job = if ($EnableGraphAtlas) {
                [ordered]@{
                    name = $job
                    max_retries = 0
                    args = @(
                        'ingest-kg-projection',
                        "gs://$bucket/${graphPrefix}kg_projection_manifest.json",
                        '--require-projection-id',
                        $graphProjectionId,
                        '--require-projection-sha256',
                        '<packaged-projection-digest>'
                    )
                    runtime_summary_source = 'cloud_logging_exact_execution'
                }
            }
            else { $null }
            service_binding = [ordered]@{
                RAG_GRAPH_ENABLED = if ($EnableGraphAtlas) { 'true' } else { 'false' }
                RAG_GRAPH_PROJECTION_SHA256 = if ($EnableGraphAtlas) {
                    '<packaged-projection-digest>'
                }
                else { $null }
            }
        }
        steps = $steps
    }
}

if ($PlanOnly) {
    if (-not [string]::IsNullOrEmpty($TestCloudRunV2Origin)) {
        throw 'Cloud Run v2 endpoint overrides are unavailable in plan mode'
    }
    New-DeployPlan -Mode 'plan' | ConvertTo-Json -Depth 8 -Compress
    exit 0
}

$script:DeploymentStage = 'apply_initialization'
$script:ReceiptPriorRevision = $null
$script:ReceiptCandidateRevision = $null
$script:ReceiptGraphExecution = $null
$script:ReceiptRollbackStatus = 'not_used'
$script:ReceiptPriorSmokePassed = $false
$script:ReceiptCandidateSmokePassed = $false
$script:ReceiptPromotionCompleted = $false
$script:ReceiptStableSmokePassed = $false
$script:ReceiptTagCleanupCompleted = $false
trap {
    if (-not $Apply) {
        [Console]::Error.WriteLine([string]$_.Exception.Message)
        exit 1
    }
    $operatorAccessCode = $null
    $safeRevisionPattern = '^' + [regex]::Escape($service) + '-[0-9]{5}-[a-z0-9][a-z0-9-]*$'
    $safeExecutionPattern = '^' + [regex]::Escape($job) + '-[a-z0-9]{5}$'
    $priorReceipt = if (
        $script:ReceiptPriorRevision -is [string] -and
        $script:ReceiptPriorRevision -cmatch $safeRevisionPattern
    ) { $script:ReceiptPriorRevision } else { $null }
    $candidateReceipt = if (
        $script:ReceiptCandidateRevision -is [string] -and
        $script:ReceiptCandidateRevision -cmatch $safeRevisionPattern
    ) { $script:ReceiptCandidateRevision } else { $null }
    $executionReceipt = if (
        $script:ReceiptGraphExecution -is [string] -and
        $script:ReceiptGraphExecution -cmatch $safeExecutionPattern
    ) { $script:ReceiptGraphExecution } else { $null }
    [ordered]@{
        schema_version = 'rag-demo-deployment-result/v2'
        status = 'failed'
        stage = $script:DeploymentStage
        error_code = "deployment_$($script:DeploymentStage)_failed"
        release_id = $releaseId
        graph_atlas_enabled = [bool]$EnableGraphAtlas
        prior_revision = $priorReceipt
        candidate_revision = $candidateReceipt
        graph_execution = $executionReceipt
        prior_smoke_passed = [bool]$script:ReceiptPriorSmokePassed
        candidate_smoke_passed = [bool]$script:ReceiptCandidateSmokePassed
        promotion_completed = [bool]$script:ReceiptPromotionCompleted
        stable_smoke_passed = [bool]$script:ReceiptStableSmokePassed
        tag_cleanup_completed = [bool]$script:ReceiptTagCleanupCompleted
        rollback_status = $script:ReceiptRollbackStatus
    } | ConvertTo-Json -Depth 4 -Compress
    exit 1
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
$graphLogDeadlineSeconds = 300
$cloudRunV2PollMilliseconds = 1000
$cloudRunV2DeadlineSeconds = 600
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
    $graphLogDeadlineSeconds = $TestJobDeadlineSeconds
    $cloudRunV2PollMilliseconds = $TestJobPollMilliseconds
    $cloudRunV2DeadlineSeconds = $TestJobDeadlineSeconds
}

$script:CloudRunV2Origin = 'https://run.googleapis.com'
$script:CloudRunV2UsesTestCredential = $false
if (-not [string]::IsNullOrEmpty($TestCloudRunV2Origin)) {
    if (
        $env:RAG_DEMO_TEST_MODE -cne 'offline-fake-gcloud' -or
        [string]::IsNullOrWhiteSpace($env:PYTEST_CURRENT_TEST) -or
        [System.IO.Path]::GetExtension($script:Gcloud) -cne '.ps1' -or
        $TestJobPollMilliseconds -eq 0 -or
        $TestJobDeadlineSeconds -eq 0
    ) {
        throw 'Cloud Run v2 endpoint overrides are restricted to the exact offline pytest fixture'
    }
    $testOrigin = $null
    if (
        -not [System.Uri]::TryCreate(
            $TestCloudRunV2Origin,
            [System.UriKind]::Absolute,
            [ref]$testOrigin
        ) -or
        $testOrigin.Scheme -cne [System.Uri]::UriSchemeHttp -or
        $testOrigin.Host -cne '127.0.0.1' -or
        $testOrigin.IsDefaultPort -or
        $testOrigin.Port -lt 1 -or
        -not [string]::IsNullOrEmpty($testOrigin.UserInfo) -or
        -not [string]::IsNullOrEmpty($testOrigin.Query) -or
        -not [string]::IsNullOrEmpty($testOrigin.Fragment) -or
        $testOrigin.AbsolutePath -cne '/'
    ) {
        throw 'Cloud Run v2 test endpoint is not one exact loopback HTTP origin'
    }
    $script:CloudRunV2Origin = $testOrigin.GetLeftPart([System.UriPartial]::Authority)
    $script:CloudRunV2UsesTestCredential = $true
}

function New-GcloudStartInfo {
    param([Parameter(Mandatory = $true)][string[]]$Arguments)
    $startInfo = [System.Diagnostics.ProcessStartInfo]::new()
    foreach ($ambientGoogleVariable in @(
        $script:ChildSecretVariables + @('GOOGLE_CLOUD_LOCATION', 'GOOGLE_CLOUD_PROJECT')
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

function Invoke-GcloudObject {
    param(
        [Parameter(Mandatory = $true)][string[]]$Arguments,
        [ValidateRange(1, 86400)][int]$TimeoutSeconds = 3600
    )
    $text = Invoke-Gcloud -Arguments ($Arguments + '--format=json') -TimeoutSeconds $TimeoutSeconds
    if ([string]::IsNullOrWhiteSpace($text)) {
        throw 'gcloud returned no JSON object'
    }
    $document = [System.Text.Json.JsonDocument]::Parse($text)
    try {
        if ($document.RootElement.ValueKind -ne [System.Text.Json.JsonValueKind]::Object) {
            throw 'gcloud result is not one exact JSON object'
        }
    }
    finally {
        $document.Dispose()
    }
    $value = ConvertFrom-Json -InputObject $text -NoEnumerate
    if ($null -eq $value -or $value -isnot [pscustomobject]) {
        throw 'gcloud result is not one exact JSON object'
    }
    return $value
}

function Invoke-GcloudArray {
    param(
        [Parameter(Mandatory = $true)][string[]]$Arguments,
        [ValidateRange(1, 86400)][int]$TimeoutSeconds = 3600
    )
    $text = Invoke-Gcloud -Arguments ($Arguments + '--format=json') -TimeoutSeconds $TimeoutSeconds
    if ([string]::IsNullOrWhiteSpace($text)) {
        throw 'gcloud returned no JSON array'
    }
    $document = [System.Text.Json.JsonDocument]::Parse($text)
    try {
        if ($document.RootElement.ValueKind -ne [System.Text.Json.JsonValueKind]::Array) {
            throw 'gcloud result is not one exact JSON array'
        }
    }
    finally {
        $document.Dispose()
    }
    $value = ConvertFrom-Json -InputObject $text -NoEnumerate
    if ($null -eq $value -or $value -isnot [System.Array]) {
        throw 'gcloud result is not one exact JSON array'
    }
    foreach ($item in $value) {
        if ($null -eq $item -or $item -isnot [pscustomobject]) {
            throw 'gcloud JSON array contains a non-object entry'
        }
    }
    return $value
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
        [Parameter(Mandatory = $true)][string]$WorkingDirectory,
        [hashtable]$Environment = @{}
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
    foreach ($secretVariable in @(
        $script:ChildSecretVariables + $script:LocalOnlyCredentialVariables
    )) {
        $null = $startInfo.Environment.Remove($secretVariable)
    }
    foreach ($entry in $Environment.GetEnumerator()) {
        if (
            $entry.Key -isnot [string] -or
            [string]::IsNullOrWhiteSpace($entry.Key) -or
            $entry.Value -isnot [string]
        ) {
            throw 'local child environment override is invalid'
        }
        $startInfo.Environment[$entry.Key] = $entry.Value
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
        [hashtable]$Environment = @{},
        [ValidateRange(1, 86400)][int]$TimeoutSeconds = 1800
    )
    $process = [System.Diagnostics.Process]::new()
    $process.StartInfo = New-LocalStartInfo `
        -Executable $Executable `
        -Arguments $Arguments `
        -WorkingDirectory $WorkingDirectory `
        -Environment $Environment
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
    # Preserve a nested JSON array as an array even when it has one element.
    # PowerShell otherwise enumerates function output and silently collapses it.
    return ,$property.Value
}

function Test-ObjectProperty {
    param(
        [AllowNull()][object]$Object,
        [Parameter(Mandatory = $true)][string]$Name
    )
    return $null -ne $Object -and $null -ne $Object.PSObject.Properties[$Name]
}

function Test-ExactString {
    param(
        [AllowNull()][object]$Actual,
        [Parameter(Mandatory = $true)][string]$Expected
    )
    return (
        $Actual -is [string] -and
        [string]::Equals(
            [string]$Actual,
            $Expected,
            [System.StringComparison]::Ordinal
        )
    )
}

function Assert-ExactObjectProperties {
    param(
        [AllowNull()][object]$Object,
        [Parameter(Mandatory = $true)][string[]]$Names,
        [Parameter(Mandatory = $true)][string]$Context
    )
    if ($Object -isnot [pscustomobject]) {
        throw "$Context is not one exact JSON object"
    }
    $properties = @($Object.PSObject.Properties)
    if ($properties.Count -ne $Names.Count) {
        throw "$Context has unexpected properties"
    }
    $expected = [System.Collections.Generic.HashSet[string]]::new(
        [System.StringComparer]::Ordinal
    )
    foreach ($name in $Names) {
        $null = $expected.Add($name)
    }
    foreach ($property in $properties) {
        if (-not $expected.Contains([string]$property.Name)) {
            throw "$Context has unexpected properties"
        }
    }
}

function ConvertFrom-ExactJsonObject {
    param(
        [Parameter(Mandatory = $true)][string]$Text,
        [Parameter(Mandatory = $true)][string]$Context
    )
    if ([string]::IsNullOrWhiteSpace($Text)) {
        throw "$Context returned no JSON object"
    }
    $document = [System.Text.Json.JsonDocument]::Parse($Text)
    try {
        if ($document.RootElement.ValueKind -ne [System.Text.Json.JsonValueKind]::Object) {
            throw "$Context did not return one exact JSON object"
        }
    }
    finally {
        $document.Dispose()
    }
    $value = ConvertFrom-Json -InputObject $Text -NoEnumerate
    if ($null -eq $value -or $value -isnot [pscustomobject]) {
        throw "$Context did not return one exact JSON object"
    }
    return $value
}

function Get-CloudRunV2AccessToken {
    if ($script:CloudRunV2UsesTestCredential) {
        return 'offline-cloud-run-v2-test-token'
    }
    $result = Invoke-GcloudResult `
        -Arguments @('auth', 'print-access-token', '--quiet') `
        -AllowFailure `
        -TimeoutSeconds 60
    if ($result.ExitCode -ne 0) {
        throw 'Cloud Run v2 authorization failed without exposing credential output'
    }
    $token = $result.Output.Trim()
    if (
        [string]::IsNullOrWhiteSpace($token) -or
        $token.Length -gt 4096 -or
        $token -match '[\s\x00-\x1f]'
    ) {
        throw 'Cloud Run v2 authorization returned a malformed in-memory credential'
    }
    return $token
}

function Invoke-CloudRunV2Request {
    param(
        [Parameter(Mandatory = $true)]
        [ValidateSet('GET', 'PATCH')]
        [string]$Method,
        [Parameter(Mandatory = $true)][string]$PathAndQuery,
        [AllowNull()][object]$Body = $null
    )
    if (
        -not $PathAndQuery.StartsWith('/v2/', [System.StringComparison]::Ordinal) -or
        $PathAndQuery.Contains('#')
    ) {
        throw 'Cloud Run v2 request path is outside the fixed API boundary'
    }
    $requestUri = [System.Uri]::new("$($script:CloudRunV2Origin)$PathAndQuery")
    $handler = [System.Net.Http.HttpClientHandler]::new()
    $handler.AllowAutoRedirect = $false
    $client = [System.Net.Http.HttpClient]::new($handler, $true)
    $client.Timeout = [System.TimeSpan]::FromSeconds(60)
    $request = $null
    $response = $null
    $token = $null
    try {
        $token = Get-CloudRunV2AccessToken
        $request = [System.Net.Http.HttpRequestMessage]::new(
            [System.Net.Http.HttpMethod]::new($Method),
            $requestUri
        )
        $request.Headers.Authorization = [System.Net.Http.Headers.AuthenticationHeaderValue]::new(
            'Bearer',
            $token
        )
        $request.Headers.Accept.Add(
            [System.Net.Http.Headers.MediaTypeWithQualityHeaderValue]::new('application/json')
        )
        if ($Method -ceq 'PATCH') {
            if ($null -eq $Body) {
                throw 'Cloud Run v2 PATCH body is missing'
            }
            $json = ConvertTo-Json -InputObject $Body -Depth 8 -Compress
            $request.Content = [System.Net.Http.StringContent]::new(
                $json,
                [System.Text.Encoding]::UTF8,
                'application/json'
            )
        }
        elseif ($null -ne $Body) {
            throw 'Cloud Run v2 GET cannot carry a request body'
        }
        $response = $client.SendAsync($request).GetAwaiter().GetResult()
        if (-not $response.IsSuccessStatusCode) {
            throw 'Cloud Run v2 returned a non-success status'
        }
        $text = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult()
        return ConvertFrom-ExactJsonObject -Text $text -Context 'Cloud Run v2'
    }
    catch {
        throw 'Cloud Run v2 request failed without exposing authorization or response data'
    }
    finally {
        $token = $null
        if ($null -ne $response) {
            $response.Dispose()
        }
        if ($null -ne $request) {
            $request.Dispose()
        }
        $client.Dispose()
    }
}

function Assert-CloudRunHttpsOrigin {
    param(
        [Parameter(Mandatory = $true)][object]$Value,
        [Parameter(Mandatory = $true)][string]$Context
    )
    $parsed = $null
    if (
        $Value -isnot [string] -or
        -not [System.Uri]::TryCreate($Value, [System.UriKind]::Absolute, [ref]$parsed) -or
        $parsed.Scheme -cne [System.Uri]::UriSchemeHttps -or
        $parsed.HostNameType -ne [System.UriHostNameType]::Dns -or
        -not $parsed.DnsSafeHost.EndsWith('.run.app', [System.StringComparison]::Ordinal) -or
        -not $parsed.IsDefaultPort -or
        -not [string]::IsNullOrEmpty($parsed.UserInfo) -or
        -not [string]::IsNullOrEmpty($parsed.Query) -or
        -not [string]::IsNullOrEmpty($parsed.Fragment) -or
        $parsed.AbsolutePath -cne '/'
    ) {
        throw "$Context is not an exact Cloud Run HTTPS origin"
    }
    return [string]$Value
}

function Assert-AllowedObjectProperties {
    param(
        [AllowNull()][object]$Object,
        [Parameter(Mandatory = $true)][string[]]$Names,
        [Parameter(Mandatory = $true)][string]$Context
    )
    if ($Object -isnot [pscustomobject]) {
        throw "$Context is not one JSON object"
    }
    $allowed = [System.Collections.Generic.HashSet[string]]::new(
        [System.StringComparer]::Ordinal
    )
    foreach ($name in $Names) {
        $null = $allowed.Add($name)
    }
    foreach ($property in @($Object.PSObject.Properties)) {
        if (-not $allowed.Contains([string]$property.Name)) {
            throw "$Context has unexpected properties"
        }
    }
}

function Assert-CloudRunCandidateTagOrigin {
    param(
        [Parameter(Mandatory = $true)][object]$Value,
        [Parameter(Mandatory = $true)][string]$StableUrl,
        [Parameter(Mandatory = $true)][string]$Context
    )
    $candidateUrl = Assert-CloudRunHttpsOrigin -Value $Value -Context $Context
    $candidate = [System.Uri]::new($candidateUrl)
    $stable = [System.Uri]::new(
        (Assert-CloudRunHttpsOrigin -Value $StableUrl -Context "$Context stable origin")
    )
    $expectedHost = "$graphCandidateTag---$($stable.DnsSafeHost)"
    if (-not [string]::Equals(
        $candidate.DnsSafeHost,
        $expectedHost,
        [System.StringComparison]::Ordinal
    )) {
        throw "$Context is not the exact discovered owned tag origin"
    }
    return $candidateUrl
}

function Assert-CloudRunV2Traffic {
    param(
        [AllowNull()][object]$Traffic,
        [Parameter(Mandatory = $true)][string]$ExpectedStableRevision,
        [AllowEmptyString()][string]$ExpectedCandidateRevision = '',
        [AllowEmptyString()][string]$ExpectedStableUrl = '',
        [AllowEmptyString()][string]$ExpectedCandidateUrl = '',
        [switch]$RequireCandidateTag,
        [switch]$Observed,
        [Parameter(Mandatory = $true)][string]$Context
    )
    $expectedCount = if ($RequireCandidateTag) { 2 } else { 1 }
    if ($Traffic -isnot [System.Array] -or $Traffic.Count -ne $expectedCount) {
        throw "$Context is not the exact owned traffic array"
    }
    $stableCount = 0
    $candidateCount = 0
    $candidateUrl = ''
    foreach ($entry in $Traffic) {
        if (
            $entry -isnot [pscustomobject] -or
            -not (Test-ExactString `
                -Actual (Get-ObjectProperty -Object $entry -Name 'type') `
                -Expected 'TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION')
        ) {
            throw "$Context contains a floating or malformed traffic target"
        }
        $revision = Get-ObjectProperty -Object $entry -Name 'revision'
        $tag = Get-ObjectProperty -Object $entry -Name 'tag'
        $hasPercent = Test-ObjectProperty -Object $entry -Name 'percent'
        $percent = Get-ObjectProperty -Object $entry -Name 'percent'
        $uri = Get-ObjectProperty -Object $entry -Name 'uri'
        if ($null -eq $tag) {
            if (
                -not (Test-ExactString -Actual $revision -Expected $ExpectedStableRevision) -or
                -not $hasPercent -or
                $percent -isnot [long] -or
                $percent -ne 100
            ) {
                throw "$Context stable target is not the exact pinned 100-percent revision"
            }
            $stableCount += 1
            if ($Observed) {
                $observedStableUrl = Assert-CloudRunHttpsOrigin `
                    -Value $uri `
                    -Context "$Context stable URL"
                if (-not (Test-ExactString `
                    -Actual $observedStableUrl `
                    -Expected $ExpectedStableUrl)) {
                    throw "$Context stable URL changed"
                }
            }
            elseif ($null -ne $uri -and -not [string]::IsNullOrEmpty([string]$uri)) {
                throw "$Context desired stable target unexpectedly contains a URL"
            }
            continue
        }
        if (
            -not $RequireCandidateTag -or
            -not (Test-ExactString -Actual $tag -Expected $graphCandidateTag) -or
            [string]::IsNullOrEmpty($ExpectedCandidateRevision) -or
            -not (Test-ExactString -Actual $revision -Expected $ExpectedCandidateRevision) -or
            ($hasPercent -and ($percent -isnot [long] -or $percent -ne 0))
        ) {
            throw "$Context contains an unowned, duplicate, or malformed traffic tag"
        }
        $candidateCount += 1
        if ($Observed) {
            $candidateUrl = Assert-CloudRunCandidateTagOrigin `
                -Value $uri `
                -StableUrl $ExpectedStableUrl `
                -Context "$Context candidate URL"
            if (
                -not [string]::IsNullOrEmpty($ExpectedCandidateUrl) -and
                -not (Test-ExactString -Actual $candidateUrl -Expected $ExpectedCandidateUrl)
            ) {
                throw "$Context candidate tag URL changed"
            }
            if (Test-ExactString -Actual $candidateUrl -Expected $ExpectedStableUrl) {
                throw "$Context candidate tag URL aliases the stable origin"
            }
        }
        elseif ($null -ne $uri -and -not [string]::IsNullOrEmpty([string]$uri)) {
            throw "$Context desired candidate target unexpectedly contains a URL"
        }
    }
    if ($stableCount -ne 1 -or $candidateCount -ne $(if ($RequireCandidateTag) { 1 } else { 0 })) {
        throw "$Context does not contain exactly one stable target and the expected owned tag"
    }
    return $candidateUrl
}

function Assert-CloudRunV2ServiceState {
    param(
        [Parameter(Mandatory = $true)][pscustomobject]$Description,
        [Parameter(Mandatory = $true)][string]$ExpectedStableRevision,
        [AllowEmptyString()][string]$ExpectedCandidateRevision = '',
        [Parameter(Mandatory = $true)][string]$ExpectedLatestCreatedRevision,
        [Parameter(Mandatory = $true)][string[]]$ExpectedLatestReadyRevisions,
        [Parameter(Mandatory = $true)][string]$ExpectedUrl,
        [AllowEmptyString()][string]$ExpectedCandidateUrl = '',
        [switch]$RequireCandidateTag,
        [AllowEmptyString()][string]$ExpectedEtag = ''
    )
    $serviceName = "projects/$ProjectId/locations/$Region/services/$service"
    $latestCreatedRevisionName = "$serviceName/revisions/$ExpectedLatestCreatedRevision"
    $latestReadyRevision = Get-ObjectProperty `
        -Object $Description `
        -Name 'latestReadyRevision'
    $latestReadyMatches = $false
    foreach ($expectedLatestReadyRevision in $ExpectedLatestReadyRevisions) {
        if (
            Test-ExactString `
                -Actual $latestReadyRevision `
                -Expected "$serviceName/revisions/$expectedLatestReadyRevision"
        ) {
            $latestReadyMatches = $true
            break
        }
    }
    $generation = Get-ObjectProperty -Object $Description -Name 'generation'
    $observedGeneration = Get-ObjectProperty -Object $Description -Name 'observedGeneration'
    $etag = Get-ObjectProperty -Object $Description -Name 'etag'
    if (
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $Description -Name 'name') `
            -Expected $serviceName) -or
        $generation -isnot [string] -or
        $generation -cnotmatch '^[1-9][0-9]*$' -or
        -not (Test-ExactString -Actual $observedGeneration -Expected $generation) -or
        $etag -isnot [string] -or
        [string]::IsNullOrWhiteSpace($etag) -or
        $etag.Length -gt 4096 -or
        $etag -match '[\s\x00-\x1f]' -or
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $Description -Name 'uri') `
            -Expected $ExpectedUrl) -or
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $Description -Name 'latestCreatedRevision') `
            -Expected $latestCreatedRevisionName) -or
        -not $latestReadyMatches
    ) {
        throw 'Cloud Run v2 service identity, generation, URL, revision, or etag is not exact'
    }
    if (
        -not [string]::IsNullOrEmpty($ExpectedEtag) -and
        -not (Test-ExactString -Actual $etag -Expected $ExpectedEtag)
    ) {
        throw 'Cloud Run v2 service etag changed across the owned traffic boundary'
    }
    if (Test-ObjectProperty -Object $Description -Name 'reconciling') {
        $reconciling = Get-ObjectProperty -Object $Description -Name 'reconciling'
        if ($reconciling -isnot [bool] -or $reconciling) {
            throw 'Cloud Run v2 service is reconciling or has malformed reconciliation state'
        }
    }
    $terminalCondition = Get-ObjectProperty -Object $Description -Name 'terminalCondition'
    if (
        $terminalCondition -isnot [pscustomobject] -or
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $terminalCondition -Name 'state') `
            -Expected 'CONDITION_SUCCEEDED')
    ) {
        throw 'Cloud Run v2 service terminal condition did not succeed'
    }
    $null = Assert-CloudRunV2Traffic `
        -Traffic (Get-ObjectProperty -Object $Description -Name 'traffic') `
        -ExpectedStableRevision $ExpectedStableRevision `
        -ExpectedCandidateRevision $ExpectedCandidateRevision `
        -ExpectedStableUrl $ExpectedUrl `
        -ExpectedCandidateUrl $ExpectedCandidateUrl `
        -RequireCandidateTag:$RequireCandidateTag `
        -Context 'Cloud Run v2 desired traffic'
    $candidateUrl = Assert-CloudRunV2Traffic `
        -Traffic (Get-ObjectProperty -Object $Description -Name 'trafficStatuses') `
        -ExpectedStableRevision $ExpectedStableRevision `
        -ExpectedCandidateRevision $ExpectedCandidateRevision `
        -ExpectedStableUrl $ExpectedUrl `
        -ExpectedCandidateUrl $ExpectedCandidateUrl `
        -RequireCandidateTag:$RequireCandidateTag `
        -Observed `
        -Context 'Cloud Run v2 observed traffic'
    return [pscustomobject]@{
        Etag = [string]$etag
        Generation = [string]$generation
        CandidateUrl = if ($RequireCandidateTag) { [string]$candidateUrl } else { $null }
    }
}

function Get-CloudRunV2ServiceState {
    param(
        [Parameter(Mandatory = $true)][string]$ExpectedStableRevision,
        [AllowEmptyString()][string]$ExpectedCandidateRevision = '',
        [Parameter(Mandatory = $true)][string]$ExpectedLatestCreatedRevision,
        [Parameter(Mandatory = $true)][string[]]$ExpectedLatestReadyRevisions,
        [Parameter(Mandatory = $true)][string]$ExpectedUrl,
        [AllowEmptyString()][string]$ExpectedCandidateUrl = '',
        [switch]$RequireCandidateTag,
        [AllowEmptyString()][string]$ExpectedEtag = ''
    )
    $description = Invoke-CloudRunV2Request `
        -Method 'GET' `
        -PathAndQuery "/v2/projects/$ProjectId/locations/$Region/services/$service"
    return Assert-CloudRunV2ServiceState `
        -Description $description `
        -ExpectedStableRevision $ExpectedStableRevision `
        -ExpectedCandidateRevision $ExpectedCandidateRevision `
        -ExpectedLatestCreatedRevision $ExpectedLatestCreatedRevision `
        -ExpectedLatestReadyRevisions $ExpectedLatestReadyRevisions `
        -ExpectedUrl $ExpectedUrl `
        -ExpectedCandidateUrl $ExpectedCandidateUrl `
        -RequireCandidateTag:$RequireCandidateTag `
        -ExpectedEtag $ExpectedEtag
}

function Wait-CloudRunV2Operation {
    param([Parameter(Mandatory = $true)][pscustomobject]$InitialOperation)
    $operation = $InitialOperation
    $expectedName = $null
    $stopwatch = [System.Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        $name = Get-ObjectProperty -Object $operation -Name 'name'
        $pattern = (
            '^projects/' + [regex]::Escape($ProjectId) +
            '/locations/' + [regex]::Escape($Region) +
            '/operations/[A-Za-z0-9_-]{1,256}$'
        )
        if ($name -isnot [string] -or $name -cnotmatch $pattern) {
            throw 'Cloud Run v2 operation identity is outside the exact project and region'
        }
        if ($null -eq $expectedName) {
            $expectedName = [string]$name
        }
        elseif (-not (Test-ExactString -Actual $name -Expected $expectedName)) {
            throw 'Cloud Run v2 operation identity changed while polling'
        }
        $hasDone = Test-ObjectProperty -Object $operation -Name 'done'
        $done = if ($hasDone) {
            Get-ObjectProperty -Object $operation -Name 'done'
        }
        else {
            $false
        }
        if ($done -isnot [bool]) {
            throw 'Cloud Run v2 operation completion state is malformed'
        }
        $hasError = Test-ObjectProperty -Object $operation -Name 'error'
        $hasResponse = Test-ObjectProperty -Object $operation -Name 'response'
        if ($done) {
            if ($hasError -or -not $hasResponse) {
                throw 'Cloud Run v2 operation failed without exposing response data'
            }
            $response = Get-ObjectProperty -Object $operation -Name 'response'
            if ($response -isnot [pscustomobject]) {
                throw 'Cloud Run v2 operation response is not one exact service object'
            }
            return $response
        }
        if ($hasError -or $hasResponse) {
            throw 'Cloud Run v2 pending operation contains a terminal result'
        }
        if ($stopwatch.Elapsed.TotalSeconds -ge $cloudRunV2DeadlineSeconds) {
            throw 'Cloud Run v2 operation exceeded the controlled polling deadline'
        }
        Start-Sleep -Milliseconds $cloudRunV2PollMilliseconds
        $operation = Invoke-CloudRunV2Request `
            -Method 'GET' `
            -PathAndQuery "/v2/$expectedName"
    }
}

function Invoke-CloudRunV2TrafficCas {
    param(
        [Parameter(Mandatory = $true)][string]$ExpectedEtag,
        [Parameter(Mandatory = $true)]
        [ValidateSet('promote', 'cleanup', 'rollback', 'rollback_cleanup')]
        [string]$Transition,
        [Parameter(Mandatory = $true)][string]$StableRevision,
        [Parameter(Mandatory = $true)][string]$CandidateRevision,
        [switch]$PreserveCandidateTag,
        [Parameter(Mandatory = $true)][string]$ExpectedLatestCreatedRevision,
        [Parameter(Mandatory = $true)][string[]]$ExpectedLatestReadyRevisions,
        [Parameter(Mandatory = $true)][string]$ExpectedUrl,
        [AllowEmptyString()][string]$ExpectedCandidateUrl = ''
    )
    $revisionPattern = '^' + [regex]::Escape($service) + '-[0-9]{5}-[a-z0-9][a-z0-9-]*$'
    if (
        [string]::IsNullOrWhiteSpace($ExpectedEtag) -or
        $StableRevision -cnotmatch $revisionPattern -or
        $CandidateRevision -cnotmatch $revisionPattern -or
        ($PreserveCandidateTag -and [string]::IsNullOrEmpty($ExpectedCandidateUrl)) -or
        ($Transition -in @('promote', 'rollback') -and -not $PreserveCandidateTag) -or
        ($Transition -in @('cleanup', 'rollback_cleanup') -and $PreserveCandidateTag)
    ) {
        throw 'Cloud Run v2 traffic CAS input is outside the exact service scope'
    }
    $serviceName = "projects/$ProjectId/locations/$Region/services/$service"
    $traffic = [System.Collections.Generic.List[object]]::new()
    $traffic.Add([ordered]@{
        type = 'TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION'
        revision = $StableRevision
        percent = 100
    })
    if ($PreserveCandidateTag) {
        $traffic.Add([ordered]@{
            type = 'TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION'
            revision = $CandidateRevision
            percent = 0
            tag = $graphCandidateTag
        })
    }
    $body = [ordered]@{
        name = $serviceName
        etag = $ExpectedEtag
        traffic = @($traffic)
    }
    $operation = Invoke-CloudRunV2Request `
        -Method 'PATCH' `
        -PathAndQuery (
            "/v2/$serviceName" +
            '?updateMask=traffic&allowMissing=false&forceNewRevision=false'
        ) `
        -Body $body
    $response = Wait-CloudRunV2Operation -InitialOperation $operation
    return Assert-CloudRunV2ServiceState `
        -Description $response `
        -ExpectedStableRevision $StableRevision `
        -ExpectedCandidateRevision $CandidateRevision `
        -ExpectedLatestCreatedRevision $ExpectedLatestCreatedRevision `
        -ExpectedLatestReadyRevisions $ExpectedLatestReadyRevisions `
        -ExpectedUrl $ExpectedUrl `
        -ExpectedCandidateUrl $ExpectedCandidateUrl `
        -RequireCandidateTag:$PreserveCandidateTag
}

function Get-EnabledSecretVersion {
    param([Parameter(Mandatory = $true)][string]$Name)
    $versions = @(Invoke-GcloudArray -Arguments @(
        'secrets', 'versions', 'list', $Name,
        '--filter=state=ENABLED',
        '--limit=2',
        "--project=$ProjectId"
    ))
    if ($versions.Count -ne 1) {
        throw 'deployment secret must have exactly one enabled numeric version'
    }
    $state = Get-ObjectProperty -Object $versions[0] -Name 'state'
    $versionName = Get-ObjectProperty -Object $versions[0] -Name 'name'
    $prefix = "projects/$projectNumber/secrets/$Name/versions/"
    if (
        $state -cne 'ENABLED' -or
        $versionName -isnot [string] -or
        -not $versionName.StartsWith($prefix, [System.StringComparison]::Ordinal)
    ) {
        throw 'deployment secret enabled version metadata is invalid'
    }
    $version = $versionName.Substring($prefix.Length)
    if ($version -cnotmatch '^[1-9][0-9]*$') {
        throw 'deployment secret enabled version is not numeric'
    }
    return $version
}

function Assert-ObservedResource {
    param(
        [Parameter(Mandatory = $true)][pscustomobject]$Description,
        [Parameter(Mandatory = $true)][string]$ExpectedName,
        [Parameter(Mandatory = $true)][string]$Kind
    )
    $metadata = Get-ObjectProperty -Object $Description -Name 'metadata'
    $status = Get-ObjectProperty -Object $Description -Name 'status'
    $name = Get-ObjectProperty -Object $metadata -Name 'name'
    $generation = Get-ObjectProperty -Object $metadata -Name 'generation'
    $observedGeneration = Get-ObjectProperty -Object $status -Name 'observedGeneration'
    if (
        $metadata -isnot [pscustomobject] -or
        $status -isnot [pscustomobject] -or
        -not (Test-ExactString -Actual $name -Expected $ExpectedName) -or
        $generation -isnot [long] -or
        $observedGeneration -isnot [long] -or
        $generation -lt 1 -or
        $generation -ne $observedGeneration
    ) {
        throw "$Kind identity or observed generation is not exact"
    }
    $conditions = Get-ObjectProperty -Object $status -Name 'conditions'
    if ($conditions -isnot [System.Array]) {
        throw "$Kind conditions are not an exact JSON array"
    }
    $ready = [System.Collections.Generic.List[object]]::new()
    foreach ($condition in $conditions) {
        if ($condition -isnot [pscustomobject]) {
            throw "$Kind conditions contain a non-object entry"
        }
        $conditionType = Get-ObjectProperty -Object $condition -Name 'type'
        if (Test-ExactString -Actual $conditionType -Expected 'Ready') {
            $ready.Add($condition)
        }
    }
    if (
        $ready.Count -ne 1 -or
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $ready[0] -Name 'status') `
            -Expected 'True')
    ) {
        throw "$Kind is not exactly Ready at the observed generation"
    }
    return [pscustomobject]@{
        Metadata = $metadata
        Status = $status
    }
}

function Assert-ServiceObservation {
    param(
        [Parameter(Mandatory = $true)][pscustomobject]$Description,
        [AllowEmptyString()][string]$ExpectedUrl = ''
    )
    $observation = Assert-ObservedResource `
        -Description $Description `
        -ExpectedName $service `
        -Kind 'Cloud Run service'
    $annotations = Get-ObjectProperty -Object $observation.Metadata -Name 'annotations'
    $invokerIamDisabled = Get-ObjectProperty `
        -Object $annotations `
        -Name 'run.googleapis.com/invoker-iam-disabled'
    $url = Get-ObjectProperty -Object $observation.Status -Name 'url'
    if (-not (Test-ExactString -Actual $invokerIamDisabled -Expected 'true')) {
        throw 'Cloud Run service invoker IAM check is not disabled'
    }
    $parsedUrl = $null
    if (
        $url -isnot [string] -or
        -not [System.Uri]::TryCreate(
            [string]$url,
            [System.UriKind]::Absolute,
            [ref]$parsedUrl
        ) -or
        -not [string]::Equals(
            $parsedUrl.Scheme,
            [System.Uri]::UriSchemeHttps,
            [System.StringComparison]::Ordinal
        ) -or
        $parsedUrl.HostNameType -ne [System.UriHostNameType]::Dns -or
        -not $parsedUrl.DnsSafeHost.EndsWith(
            '.run.app',
            [System.StringComparison]::Ordinal
        ) -or
        -not $parsedUrl.IsDefaultPort -or
        -not [string]::IsNullOrEmpty($parsedUrl.UserInfo) -or
        -not [string]::IsNullOrEmpty($parsedUrl.Query) -or
        -not [string]::IsNullOrEmpty($parsedUrl.Fragment) -or
        $parsedUrl.AbsolutePath -cne '/'
    ) {
        throw 'Cloud Run service does not have an exact HTTPS URL'
    }
    if (
        -not [string]::IsNullOrEmpty($ExpectedUrl) -and
        -not (Test-ExactString -Actual $url -Expected $ExpectedUrl)
    ) {
        throw 'Cloud Run service URL changed across candidate promotion'
    }
    return [pscustomobject]@{
        Metadata = $observation.Metadata
        Status = $observation.Status
        Url = $url
    }
}

function Get-ServiceRevisionName {
    param(
        [Parameter(Mandatory = $true)][pscustomobject]$Status,
        [Parameter(Mandatory = $true)][string]$Name
    )
    $revision = Get-ObjectProperty -Object $Status -Name $Name
    $pattern = '^' + [regex]::Escape($service) + '-[0-9]{5}-[a-z0-9][a-z0-9-]*$'
    if ($revision -isnot [string] -or $revision -cnotmatch $pattern) {
        throw "Cloud Run service $Name is outside the exact service revision scope"
    }
    return $revision
}

function Get-ExactPinnedTrafficState {
    param(
        [Parameter(Mandatory = $true)][pscustomobject]$Status,
        [AllowEmptyString()][string]$ExpectedCandidateRevision = '',
        [switch]$RequireCandidateTag,
        [switch]$AllowCandidateTag
    )
    $traffic = Get-ObjectProperty -Object $Status -Name 'traffic'
    if ($traffic -isnot [System.Array]) {
        throw 'Cloud Run service traffic is not an exact JSON array'
    }
    $candidateAllowed = $RequireCandidateTag -or $AllowCandidateTag
    if (
        $traffic.Count -lt 1 -or
        $traffic.Count -gt $(if ($candidateAllowed) { 2 } else { 1 })
    ) {
        throw 'Cloud Run service traffic is not the exact stable and owned-tag state'
    }
    $revisionPattern = '^' + [regex]::Escape($service) + '-[0-9]{5}-[a-z0-9][a-z0-9-]*$'
    $stableRevision = ''
    $candidateRevision = ''
    $candidateUrl = ''
    foreach ($entry in $traffic) {
        if ($entry -isnot [pscustomobject]) {
            throw 'Cloud Run service traffic contains a non-object target'
        }
        $revision = Get-ObjectProperty -Object $entry -Name 'revisionName'
        $hasPercent = Test-ObjectProperty -Object $entry -Name 'percent'
        $percent = Get-ObjectProperty -Object $entry -Name 'percent'
        $tag = Get-ObjectProperty -Object $entry -Name 'tag'
        if (
            $revision -isnot [string] -or
            $revision -cnotmatch $revisionPattern -or
            ($null -ne $tag -and $hasPercent -and $percent -isnot [long])
        ) {
            throw 'Cloud Run service traffic uses a malformed revision target'
        }
        if (Test-ObjectProperty -Object $entry -Name 'configurationName') {
            $configurationName = Get-ObjectProperty -Object $entry -Name 'configurationName'
            if ($null -ne $configurationName) {
                throw 'Cloud Run service traffic uses a floating configuration target'
            }
        }
        if (Test-ObjectProperty -Object $entry -Name 'latestRevision') {
            $latestRevision = Get-ObjectProperty -Object $entry -Name 'latestRevision'
            if (
                $null -ne $latestRevision -and
                ($latestRevision -isnot [bool] -or $latestRevision)
            ) {
                throw 'Cloud Run service traffic uses a floating or malformed latest revision target'
            }
        }
        if ($null -eq $tag) {
            $stableTargetUrl = Get-ObjectProperty -Object $entry -Name 'url'
            if (
                -not $hasPercent -or
                $percent -isnot [long] -or
                $percent -ne 100 -or
                -not [string]::IsNullOrEmpty($stableRevision) -or
                ($null -ne $stableTargetUrl -and -not [string]::IsNullOrEmpty([string]$stableTargetUrl))
            ) {
                throw 'Cloud Run service traffic does not have one pinned 100-percent stable target'
            }
            $stableRevision = $revision
            continue
        }
        if (
            -not $candidateAllowed -or
            -not (Test-ExactString -Actual $tag -Expected $graphCandidateTag) -or
            ($hasPercent -and ($percent -isnot [long] -or $percent -ne 0)) -or
            -not [string]::IsNullOrEmpty($candidateRevision) -or
            (
                -not [string]::IsNullOrEmpty($ExpectedCandidateRevision) -and
                -not (Test-ExactString -Actual $revision -Expected $ExpectedCandidateRevision)
            )
        ) {
            throw 'Cloud Run service traffic contains an unowned or malformed candidate tag'
        }
        $candidateRevision = $revision
        $stableUrl = Get-ObjectProperty -Object $Status -Name 'url'
        $candidateUrl = Assert-CloudRunCandidateTagOrigin `
            -Value (Get-ObjectProperty -Object $entry -Name 'url') `
            -StableUrl $stableUrl `
            -Context 'Cloud Run service candidate tag URL'
    }
    if (
        [string]::IsNullOrEmpty($stableRevision) -or
        ($RequireCandidateTag -and [string]::IsNullOrEmpty($candidateRevision)) -or
        (-not $candidateAllowed -and -not [string]::IsNullOrEmpty($candidateRevision))
    ) {
        throw 'Cloud Run service traffic does not match the exact owned candidate state'
    }
    return [pscustomobject]@{
        StableRevision = $stableRevision
        CandidateRevision = if ([string]::IsNullOrEmpty($candidateRevision)) { $null } else { $candidateRevision }
        CandidateUrl = if ([string]::IsNullOrEmpty($candidateUrl)) { $null } else { $candidateUrl }
    }
}

function Assert-AbsentOrEmptyArrayProperty {
    param(
        [Parameter(Mandatory = $true)][pscustomobject]$Object,
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string]$Context
    )
    if (-not (Test-ObjectProperty -Object $Object -Name $Name)) {
        return
    }
    $value = Get-ObjectProperty -Object $Object -Name $Name
    if ($value -isnot [System.Array] -or $value.Count -ne 0) {
        throw "$Context must be absent or an empty array"
    }
}

function Assert-CandidateRevision {
    param(
        [Parameter(Mandatory = $true)][pscustomobject]$Description,
        [Parameter(Mandatory = $true)][string]$Revision,
        [Parameter(Mandatory = $true)][string]$ImmutableImage,
        [Parameter(Mandatory = $true)][string]$InstanceConnection,
        [Parameter(Mandatory = $true)][string]$DbSecretVersion,
        [Parameter(Mandatory = $true)][string]$DemoSecretVersion
    )
    $observation = Assert-ObservedResource `
        -Description $Description `
        -ExpectedName $Revision `
        -Kind 'Cloud Run revision'
    $annotations = Get-ObjectProperty -Object $observation.Metadata -Name 'annotations'
    $cloudSqlAnnotation = Get-ObjectProperty `
        -Object $annotations `
        -Name 'run.googleapis.com/cloudsql-instances'
    $maxScaleAnnotation = Get-ObjectProperty `
        -Object $annotations `
        -Name 'autoscaling.knative.dev/maxScale'
    if (
        $annotations -isnot [pscustomobject] -or
        -not (Test-ExactString -Actual $cloudSqlAnnotation -Expected $InstanceConnection) -or
        -not (Test-ExactString -Actual $maxScaleAnnotation -Expected '3') -or
        (Test-ObjectProperty -Object $annotations -Name 'autoscaling.knative.dev/minScale') -or
        (Test-ObjectProperty -Object $annotations -Name 'run.googleapis.com/secrets')
    ) {
        throw 'Cloud Run revision annotations do not match the exact runtime contract'
    }

    $spec = Get-ObjectProperty -Object $Description -Name 'spec'
    $revisionServiceAccount = Get-ObjectProperty -Object $spec -Name 'serviceAccountName'
    if (
        $spec -isnot [pscustomobject] -or
        -not (Test-ExactString -Actual $revisionServiceAccount -Expected $serviceAccount) -or
        (Get-ObjectProperty -Object $spec -Name 'containerConcurrency') -isnot [long] -or
        (Get-ObjectProperty -Object $spec -Name 'containerConcurrency') -ne 20 -or
        (Get-ObjectProperty -Object $spec -Name 'timeoutSeconds') -isnot [long] -or
        (Get-ObjectProperty -Object $spec -Name 'timeoutSeconds') -ne 300
    ) {
        throw 'Cloud Run revision service account, concurrency, or timeout is not exact'
    }
    Assert-AbsentOrEmptyArrayProperty -Object $spec -Name 'volumes' -Context 'revision volumes'
    $containers = Get-ObjectProperty -Object $spec -Name 'containers'
    if ($containers -isnot [System.Array]) {
        throw 'Cloud Run revision containers are not an exact JSON array'
    }
    if ($containers.Count -ne 1 -or $containers[0] -isnot [pscustomobject]) {
        throw 'Cloud Run revision does not have exactly one container'
    }
    $container = $containers[0]
    if (-not (Test-ExactString `
        -Actual (Get-ObjectProperty -Object $container -Name 'image') `
        -Expected $ImmutableImage)) {
        throw 'Cloud Run revision does not use the exact immutable image'
    }
    Assert-AbsentOrEmptyArrayProperty -Object $container -Name 'command' -Context 'container command'
    Assert-AbsentOrEmptyArrayProperty -Object $container -Name 'args' -Context 'container arguments'
    Assert-AbsentOrEmptyArrayProperty `
        -Object $container `
        -Name 'volumeMounts' `
        -Context 'container volume mounts'

    $resources = Get-ObjectProperty -Object $container -Name 'resources'
    Assert-ExactObjectProperties `
        -Object $resources `
        -Names @('limits') `
        -Context 'Cloud Run revision resources'
    $limits = Get-ObjectProperty -Object $resources -Name 'limits'
    Assert-ExactObjectProperties `
        -Object $limits `
        -Names @('cpu', 'memory') `
        -Context 'Cloud Run revision resource limits'
    if (
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $limits -Name 'cpu') `
            -Expected '1') -or
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $limits -Name 'memory') `
            -Expected '1Gi')
    ) {
        throw 'Cloud Run revision CPU or memory limit is not exact'
    }
    $ports = Get-ObjectProperty -Object $container -Name 'ports'
    if ($ports -isnot [System.Array]) {
        throw 'Cloud Run revision ports are not an exact JSON array'
    }
    if (
        $ports.Count -ne 1 -or
        $ports[0] -isnot [pscustomobject] -or
        (Get-ObjectProperty -Object $ports[0] -Name 'containerPort') -isnot [long] -or
        (Get-ObjectProperty -Object $ports[0] -Name 'containerPort') -ne 8080
    ) {
        throw 'Cloud Run revision port is not the exact 8080 http1 contract'
    }
    Assert-ExactObjectProperties `
        -Object $ports[0] `
        -Names @('containerPort', 'name') `
        -Context 'Cloud Run revision port'
    if (-not (Test-ExactString `
        -Actual (Get-ObjectProperty -Object $ports[0] -Name 'name') `
        -Expected 'http1')) {
        throw 'Cloud Run revision port is not the exact 8080 http1 contract'
    }

    $expectedPlainEnvironment = [ordered]@{
        GOOGLE_CLOUD_PROJECT = $ProjectId
        VERTEX_LOCATION = 'global'
        RAG_RELEASE_ID = $releaseId
        RAG_EMBEDDING_MODEL = 'gemini-embedding-2'
        RAG_EMBEDDING_DIMENSION = '768'
        RAG_GENERATION_MODEL = 'gemini-3.5-flash-lite'
        RAG_RELEASE_BUCKET = $bucket
        RAG_RELEVANCE_POLICY_SHA256 = '5242afc5e5c91b74dd012b558ed5eb929f4acf78e98defe6d14bf4f7cce1a8c2'
        RAG_POSTER_AUTHORITY_SHA256 = 'ca99a5c04d8e61029f58e90cb3017730dc2b3511361834d7a0cf4860b54005e4'
        RAG_IMAGE_DIGEST = $imageDigest
        DB_NAME = $database
        DB_USER = $databaseUser
        INSTANCE_CONNECTION_NAME = $InstanceConnection
        RAG_GRAPH_ENABLED = if ($EnableGraphAtlas) { 'true' } else { 'false' }
    }
    if ($EnableGraphAtlas) {
        $expectedPlainEnvironment.Add(
            'RAG_GRAPH_PROJECTION_SHA256',
            [string]$graphProjection.ProjectionDigest
        )
    }
    $expectedSecrets = [ordered]@{
        DB_PASSWORD = [ordered]@{ name = $dbSecret; key = $DbSecretVersion }
        RAG_DEMO_ACCESS_KEY = [ordered]@{ name = $demoSecret; key = $DemoSecretVersion }
    }
    $environment = Get-ObjectProperty -Object $container -Name 'env'
    if ($environment -isnot [System.Array]) {
        throw 'Cloud Run revision environment is not an exact JSON array'
    }
    if ($environment.Count -ne ($expectedPlainEnvironment.Count + $expectedSecrets.Count)) {
        throw 'Cloud Run revision environment does not have the exact variable count'
    }
    $actualEnvironment = [System.Collections.Generic.Dictionary[string, object]]::new(
        [System.StringComparer]::Ordinal
    )
    foreach ($entry in $environment) {
        $name = Get-ObjectProperty -Object $entry -Name 'name'
        if (
            $entry -isnot [pscustomobject] -or
            $name -isnot [string] -or
            [string]::IsNullOrWhiteSpace($name) -or
            $actualEnvironment.ContainsKey($name)
        ) {
            throw 'Cloud Run revision environment contains an invalid or duplicate variable'
        }
        $actualEnvironment.Add($name, $entry)
    }
    foreach ($expected in $expectedPlainEnvironment.GetEnumerator()) {
        if (-not $actualEnvironment.ContainsKey($expected.Key)) {
            throw 'Cloud Run revision is missing a fixed plain environment variable'
        }
        $entry = $actualEnvironment[$expected.Key]
        Assert-ExactObjectProperties `
            -Object $entry `
            -Names @('name', 'value') `
            -Context "Cloud Run revision plain environment $($expected.Key)"
        $actualValue = Get-ObjectProperty -Object $entry -Name 'value'
        if (
            -not (Test-ExactString -Actual $actualValue -Expected ([string]$expected.Value))
        ) {
            throw 'Cloud Run revision plain environment contract drifted'
        }
    }
    foreach ($expected in $expectedSecrets.GetEnumerator()) {
        if (-not $actualEnvironment.ContainsKey($expected.Key)) {
            throw 'Cloud Run revision is missing an exact secret environment variable'
        }
        $entry = $actualEnvironment[$expected.Key]
        Assert-ExactObjectProperties `
            -Object $entry `
            -Names @('name', 'valueFrom') `
            -Context "Cloud Run revision secret environment $($expected.Key)"
        $valueFrom = Get-ObjectProperty -Object $entry -Name 'valueFrom'
        Assert-ExactObjectProperties `
            -Object $valueFrom `
            -Names @('secretKeyRef') `
            -Context "Cloud Run revision secret valueFrom $($expected.Key)"
        $secretKeyRef = Get-ObjectProperty -Object $valueFrom -Name 'secretKeyRef'
        Assert-ExactObjectProperties `
            -Object $secretKeyRef `
            -Names @('name', 'key') `
            -Context "Cloud Run revision secretKeyRef $($expected.Key)"
        $actualSecretName = Get-ObjectProperty -Object $secretKeyRef -Name 'name'
        $actualSecretKey = Get-ObjectProperty -Object $secretKeyRef -Name 'key'
        if (
            -not (Test-ExactString `
                -Actual $actualSecretName `
                -Expected ([string]$expected.Value.name)) -or
            -not (Test-ExactString `
                -Actual $actualSecretKey `
                -Expected ([string]$expected.Value.key))
        ) {
            throw 'Cloud Run revision secret name or numeric version drifted'
        }
    }
}

function Get-RevisionSmokeOracle {
    param(
        [Parameter(Mandatory = $true)][pscustomobject]$Description,
        [Parameter(Mandatory = $true)][string]$Revision
    )
    $observation = Assert-ObservedResource `
        -Description $Description `
        -ExpectedName $Revision `
        -Kind 'Cloud Run smoke oracle revision'
    $spec = Get-ObjectProperty -Object $Description -Name 'spec'
    $containers = Get-ObjectProperty -Object $spec -Name 'containers'
    if (
        $spec -isnot [pscustomobject] -or
        $containers -isnot [System.Array] -or
        $containers.Count -ne 1 -or
        $containers[0] -isnot [pscustomobject]
    ) {
        throw 'Cloud Run smoke oracle revision does not have one exact container'
    }
    $container = $containers[0]
    $image = Get-ObjectProperty -Object $container -Name 'image'
    $expectedImagePattern = (
        '^' + [regex]::Escape("${Region}-docker.pkg.dev/$ProjectId/$repository/demo@") +
        '(?<digest>sha256:[0-9a-f]{64})$'
    )
    if (
        $image -isnot [string] -or
        $image -cnotmatch $expectedImagePattern
    ) {
        throw 'Cloud Run smoke oracle revision does not use an immutable image digest'
    }
    $imageDigest = [string]$Matches.digest

    $environment = Get-ObjectProperty -Object $container -Name 'env'
    if ($environment -isnot [System.Array]) {
        throw 'Cloud Run smoke oracle revision environment is not an exact JSON array'
    }
    $graphEnvironment = [System.Collections.Generic.Dictionary[string, object]]::new(
        [System.StringComparer]::Ordinal
    )
    $imageDigestEntry = $null
    foreach ($entry in $environment) {
        $name = Get-ObjectProperty -Object $entry -Name 'name'
        if (
            $entry -isnot [pscustomobject] -or
            $name -isnot [string] -or
            [string]::IsNullOrWhiteSpace($name)
        ) {
            throw 'Cloud Run smoke oracle revision environment contains an invalid entry'
        }
        if (Test-ExactString -Actual $name -Expected 'RAG_IMAGE_DIGEST') {
            if ($null -ne $imageDigestEntry) {
                throw 'Cloud Run smoke oracle revision has duplicate image digest binding'
            }
            $imageDigestEntry = $entry
        }
        if ($name.StartsWith('RAG_GRAPH_', [System.StringComparison]::Ordinal)) {
            if ($graphEnvironment.ContainsKey($name)) {
                throw 'Cloud Run smoke oracle revision has duplicate graph binding'
            }
            $graphEnvironment.Add($name, $entry)
        }
    }
    if ($null -eq $imageDigestEntry) {
        throw 'Cloud Run smoke oracle revision is missing its image digest binding'
    }
    Assert-ExactObjectProperties `
        -Object $imageDigestEntry `
        -Names @('name', 'value') `
        -Context 'Cloud Run smoke oracle image digest'
    if (-not (Test-ExactString `
        -Actual (Get-ObjectProperty -Object $imageDigestEntry -Name 'value') `
        -Expected $imageDigest)) {
        throw 'Cloud Run smoke oracle image digest binding drifted'
    }
    $allowedGraphNames = @('RAG_GRAPH_ENABLED', 'RAG_GRAPH_PROJECTION_SHA256')
    foreach ($name in $graphEnvironment.Keys) {
        if ($name -cnotin $allowedGraphNames) {
            throw 'Cloud Run smoke oracle revision has an unsupported graph binding'
        }
    }
    if (-not $graphEnvironment.ContainsKey('RAG_GRAPH_ENABLED')) {
        if ($graphEnvironment.Count -ne 0) {
            throw 'Cloud Run legacy smoke oracle has an incomplete graph binding'
        }
        return [pscustomobject]@{
            Revision = $Revision
            ImageDigest = $imageDigest
            GraphMode = 'legacy'
            ProjectionDigest = $null
            AssetDigest = $null
        }
    }
    $enabledEntry = $graphEnvironment['RAG_GRAPH_ENABLED']
    Assert-ExactObjectProperties `
        -Object $enabledEntry `
        -Names @('name', 'value') `
        -Context 'Cloud Run smoke oracle graph flag'
    $enabledValue = Get-ObjectProperty -Object $enabledEntry -Name 'value'
    if (Test-ExactString -Actual $enabledValue -Expected 'false') {
        if ($graphEnvironment.Count -ne 1) {
            throw 'Cloud Run disabled smoke oracle contains a projection digest'
        }
        return [pscustomobject]@{
            Revision = $Revision
            ImageDigest = $imageDigest
            GraphMode = 'disabled'
            ProjectionDigest = $null
            AssetDigest = $null
        }
    }
    if (-not (Test-ExactString -Actual $enabledValue -Expected 'true')) {
        throw 'Cloud Run smoke oracle graph flag is not a literal lowercase Boolean'
    }
    if (
        $graphEnvironment.Count -ne 2 -or
        -not $graphEnvironment.ContainsKey('RAG_GRAPH_PROJECTION_SHA256')
    ) {
        throw 'Cloud Run enabled smoke oracle is missing the exact projection digest'
    }
    $digestEntry = $graphEnvironment['RAG_GRAPH_PROJECTION_SHA256']
    Assert-ExactObjectProperties `
        -Object $digestEntry `
        -Names @('name', 'value') `
        -Context 'Cloud Run smoke oracle projection digest'
    if (-not (Test-ExactString `
        -Actual (Get-ObjectProperty -Object $digestEntry -Name 'value') `
        -Expected $packagedGraphProjectionSha256)) {
        throw 'Cloud Run enabled smoke oracle projection digest is not packaged authority'
    }
    return [pscustomobject]@{
        Revision = $Revision
        ImageDigest = $imageDigest
        GraphMode = 'enabled'
        ProjectionDigest = $packagedGraphProjectionSha256
        AssetDigest = $packagedGraphAssetSha256
    }
}

function Invoke-DeploymentSmoke {
    param(
        [Parameter(Mandatory = $true)]
        [ValidateSet('prior', 'candidate', 'stable', 'rollback')]
        [string]$Role,
        [Parameter(Mandatory = $true)][string]$BaseUrl,
        [Parameter(Mandatory = $true)][string]$Revision,
        [Parameter(Mandatory = $true)][string]$ImageDigest,
        [Parameter(Mandatory = $true)]
        [ValidateSet('legacy', 'disabled', 'enabled')]
        [string]$GraphMode,
        [AllowNull()][string]$ProjectionDigest = $null,
        [AllowNull()][string]$AssetDigest = $null
    )
    $arguments = @(
        'run',
        'python',
        (Join-Path $repoRoot 'scripts/gcp/live-smoke.py'),
        '--base-url', $BaseUrl,
        '--expected-revision', $Revision,
        '--expected-image-digest', $ImageDigest,
        '--expected-graph-mode', $GraphMode,
        '--access-code-env', 'RAG_DEMO_ACCESS_KEY'
    )
    if ($GraphMode -ceq 'enabled') {
        if (
            $ProjectionDigest -cnotmatch '^[0-9a-f]{64}$' -or
            $AssetDigest -cnotmatch '^[0-9a-f]{64}$'
        ) {
            throw 'enabled deployment smoke requires exact graph digests'
        }
        $arguments += @(
            '--expected-graph-projection-sha256', $ProjectionDigest,
            '--expected-graph-asset-sha256', $AssetDigest
        )
    }
    elseif (
        -not [string]::IsNullOrEmpty($ProjectionDigest) -or
        -not [string]::IsNullOrEmpty($AssetDigest)
    ) {
        throw 'deployment smoke forbids graph digests outside enabled mode'
    }
    $reportText = Invoke-Local `
        -Executable 'uv' `
        -Arguments $arguments `
        -WorkingDirectory $repoRoot `
        -Environment @{
            RAG_DEMO_ACCESS_KEY = $operatorAccessCode
            RAG_EXPECTED_PRIVATE_BUCKET = $bucket
        } `
        -TimeoutSeconds 1800
    $report = ConvertFrom-ExactJsonObject `
        -Text $reportText `
        -Context "$Role deployment smoke"
    Assert-ExactObjectProperties `
        -Object $report `
        -Names @('access_code', 'base_url', 'checks', 'passed', 'schema_version') `
        -Context "$Role deployment smoke report"
    $expectedCheckNames = @(
        'authenticated_config',
        'comedy_exact_three',
        'deep_aces_go_places',
        'deep_drunken_master',
        'followup_inherits_comedy_and_excludes_prior',
        'general_relevance_movie_cases',
        'general_relevance_ood_cases',
        'incorrect_access_code_rejected',
        'known_unavailable_poster',
        'known_unavailable_poster_card',
        'login',
        'logout',
        'metadata_answer',
        'out_of_domain_rejected',
        'person_and_genre_exact_three',
        'person_followup_excludes_prior',
        'person_simplified_default_five',
        'person_simplified_exact_three',
        'person_traditional_default_five',
        'person_traditional_exact_three',
        'post_logout_chat_rejected',
        'post_logout_config_rejected',
        'poster_aces_go_places',
        'poster_drunken_master',
        'public_health',
        'returned_posters',
        's_tier_only_excludes_b_tier',
        'tampered_session_cookie_rejected',
        'unauthenticated_chat_rejected',
        'unauthenticated_poster_rejected'
    )
    if ($GraphMode -ceq 'enabled') {
        $expectedCheckNames += @(
            'graph_auth_first',
            'graph_available_poster',
            'graph_exact_movie',
            'graph_explanation_ordered',
            'graph_paths',
            'graph_person_name_only',
            'graph_recommendations_deterministic',
            'graph_simplified_collision',
            'graph_three_hop_and_fourth_rejected',
            'graph_unavailable_poster'
        )
    }
    Assert-ExactObjectProperties `
        -Object $report.checks `
        -Names $expectedCheckNames `
        -Context "$Role deployment smoke checks"
    foreach ($property in @($report.checks.PSObject.Properties)) {
        if ($property.Name -in @(
            'general_relevance_movie_cases',
            'general_relevance_ood_cases'
        )) {
            if ($property.Value -isnot [long] -or $property.Value -ne 20) {
                throw "$Role deployment smoke did not complete the fixed golden cases"
            }
        }
        elseif ($property.Value -isnot [bool] -or $property.Value -ne $true) {
            throw "$Role deployment smoke contains an incomplete check"
        }
    }
    if (
        $report.passed -isnot [bool] -or
        $report.passed -ne $true -or
        $report.checks -isnot [pscustomobject] -or
        -not (Test-ExactString -Actual $report.schema_version -Expected 'rag-demo-live-smoke/v1') -or
        -not (Test-ExactString -Actual $report.access_code -Expected '[REDACTED]') -or
        -not (Test-ExactString -Actual $report.base_url -Expected $BaseUrl)
    ) {
        throw "$Role deployment smoke did not return the exact passing report"
    }
    return [pscustomobject]@{
        Role = $Role
        Revision = $Revision
        GraphMode = $GraphMode
        Passed = $true
    }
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

function Assert-CloudRunJobIdentity {
    param(
        [Parameter(Mandatory = $true)][pscustomobject]$Description,
        [Parameter(Mandatory = $true)][string]$JobName,
        [Parameter(Mandatory = $true)][string]$Context
    )
    $metadata = Get-ObjectProperty -Object $description -Name 'metadata'
    $labels = Get-ObjectProperty -Object $metadata -Name 'labels'
    $namespace = Get-ObjectProperty -Object $metadata -Name 'namespace'
    if (
        (Test-ObjectProperty -Object $Description -Name 'name') -or
        -not (Test-ExactString -Actual (Get-ObjectProperty -Object $Description -Name 'apiVersion') -Expected 'run.googleapis.com/v1') -or
        -not (Test-ExactString -Actual (Get-ObjectProperty -Object $Description -Name 'kind') -Expected 'Job') -or
        $metadata -isnot [pscustomobject] -or
        $labels -isnot [pscustomobject] -or
        -not (Test-ExactString -Actual (Get-ObjectProperty -Object $metadata -Name 'name') -Expected $JobName) -or
        $namespace -isnot [string] -or
        $namespace -cnotin @($ProjectId, $projectNumber) -or
        -not (Test-ExactString -Actual (Get-ObjectProperty -Object $labels -Name 'cloud.googleapis.com/location') -Expected $Region)
    ) {
        throw "$Context identity drifted from the exact deployment contract"
    }
}

function Assert-ExistingJobIdentity {
    param([Parameter(Mandatory = $true)][string]$JobName)
    $description = Invoke-GcloudJson -Arguments @(
        'run', 'jobs', 'describe', $JobName,
        "--region=$Region",
        "--project=$ProjectId"
    ) -TimeoutSeconds 300
    Assert-CloudRunJobIdentity `
        -Description $description `
        -JobName $JobName `
        -Context 'pre-existing Cloud Run Job'
}

function Test-ExactStringArray {
    param(
        [AllowNull()][object]$Actual,
        [Parameter(Mandatory = $true)][string[]]$Expected
    )
    if ($Actual -isnot [System.Array] -or $Actual.Count -ne $Expected.Count) {
        return $false
    }
    for ($index = 0; $index -lt $Expected.Count; $index += 1) {
        if (-not (Test-ExactString -Actual $Actual[$index] -Expected $Expected[$index])) {
            return $false
        }
    }
    return $true
}

function Assert-ObservedJobDeployment {
    param(
        [Parameter(Mandatory = $true)][string]$JobName,
        [Parameter(Mandatory = $true)][string]$ImmutableImage,
        [Parameter(Mandatory = $true)][string]$InstanceConnection,
        [Parameter(Mandatory = $true)][System.Collections.IDictionary]$ExpectedPlainEnvironment,
        [Parameter(Mandatory = $true)][string[]]$ExpectedArguments,
        [Parameter(Mandatory = $true)][string]$DbSecretVersion
    )
    $description = Invoke-GcloudJson -Arguments @(
        'run', 'jobs', 'describe', $JobName,
        "--region=$Region",
        "--project=$ProjectId"
    ) -TimeoutSeconds 300
    Assert-CloudRunJobIdentity `
        -Description $description `
        -JobName $JobName `
        -Context 'deployed Cloud Run Job'
    $null = Assert-ObservedResource `
        -Description $description `
        -ExpectedName $JobName `
        -Kind 'deployed Cloud Run Job'

    Assert-ExactObjectProperties `
        -Object $description `
        -Names @('apiVersion', 'kind', 'metadata', 'spec', 'status') `
        -Context 'deployed Cloud Run Job root'
    $jobMetadata = Get-ObjectProperty -Object $description -Name 'metadata'
    Assert-AllowedObjectProperties `
        -Object $jobMetadata `
        -Names @(
            'annotations',
            'creationTimestamp',
            'generation',
            'labels',
            'name',
            'namespace',
            'resourceVersion',
            'selfLink',
            'uid'
        ) `
        -Context 'deployed Cloud Run Job metadata'
    $jobLabels = Get-ObjectProperty -Object $jobMetadata -Name 'labels'
    Assert-AllowedObjectProperties `
        -Object $jobLabels `
        -Names @('cloud.googleapis.com/location', 'run.googleapis.com/lastUpdatedTime') `
        -Context 'deployed Cloud Run Job labels'
    $jobAnnotations = Get-ObjectProperty -Object $jobMetadata -Name 'annotations'
    Assert-AllowedObjectProperties `
        -Object $jobAnnotations `
        -Names @(
            'run.googleapis.com/client-name',
            'run.googleapis.com/client-version',
            'run.googleapis.com/creatorEmail',
            'run.googleapis.com/lastModifierEmail',
            'run.googleapis.com/operation-id',
            'serving.knative.dev/creator',
            'serving.knative.dev/lastModifier'
        ) `
        -Context 'deployed Cloud Run Job provider annotations'
    foreach ($property in @($jobAnnotations.PSObject.Properties)) {
        if ($property.Value -isnot [string]) {
            throw 'deployed Cloud Run Job provider annotations must be strings'
        }
    }
    $jobClientName = Get-ObjectProperty `
        -Object $jobAnnotations `
        -Name 'run.googleapis.com/client-name'
    $jobClientVersion = Get-ObjectProperty `
        -Object $jobAnnotations `
        -Name 'run.googleapis.com/client-version'
    if (
        -not (Test-ExactString -Actual $jobClientName -Expected 'gcloud') -or
        $jobClientVersion -isnot [string] -or
        $jobClientVersion -cnotmatch '^[0-9]+(?:\.[0-9]+){2}$'
    ) {
        throw 'deployed Cloud Run Job gcloud client identity is not exact'
    }

    $spec = Get-ObjectProperty -Object $description -Name 'spec'
    $jobTemplate = Get-ObjectProperty -Object $spec -Name 'template'
    $jobTemplateMetadata = Get-ObjectProperty -Object $jobTemplate -Name 'metadata'
    $annotations = Get-ObjectProperty -Object $jobTemplateMetadata -Name 'annotations'
    $executionSpec = Get-ObjectProperty -Object $jobTemplate -Name 'spec'
    $taskTemplate = Get-ObjectProperty -Object $executionSpec -Name 'template'
    $taskSpec = Get-ObjectProperty -Object $taskTemplate -Name 'spec'
    if (
        $spec -isnot [pscustomobject] -or
        $jobTemplate -isnot [pscustomobject] -or
        $jobTemplateMetadata -isnot [pscustomobject] -or
        $annotations -isnot [pscustomobject] -or
        $executionSpec -isnot [pscustomobject] -or
        $taskTemplate -isnot [pscustomobject] -or
        $taskSpec -isnot [pscustomobject] -or
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $annotations -Name 'run.googleapis.com/cloudsql-instances') `
            -Expected $InstanceConnection) -or
        (Test-ObjectProperty -Object $annotations -Name 'run.googleapis.com/secrets') -or
        (Get-ObjectProperty -Object $executionSpec -Name 'taskCount') -isnot [long] -or
        (Get-ObjectProperty -Object $executionSpec -Name 'taskCount') -ne 1 -or
        (Get-ObjectProperty -Object $executionSpec -Name 'parallelism') -isnot [long] -or
        (Get-ObjectProperty -Object $executionSpec -Name 'parallelism') -ne 1 -or
        (Get-ObjectProperty -Object $taskSpec -Name 'maxRetries') -isnot [long] -or
        (Get-ObjectProperty -Object $taskSpec -Name 'maxRetries') -ne 0 -or
        (Get-ObjectProperty -Object $taskSpec -Name 'timeoutSeconds') -isnot [long] -or
        (Get-ObjectProperty -Object $taskSpec -Name 'timeoutSeconds') -ne 86400 -or
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $taskSpec -Name 'serviceAccountName') `
            -Expected $serviceAccount)
    ) {
        throw 'deployed Cloud Run Job runtime template drifted from the exact contract'
    }
    Assert-ExactObjectProperties `
        -Object $spec `
        -Names @('template') `
        -Context 'deployed Cloud Run Job spec'
    Assert-ExactObjectProperties `
        -Object $jobTemplate `
        -Names @('metadata', 'spec') `
        -Context 'deployed Cloud Run Job execution template'
    Assert-ExactObjectProperties `
        -Object $jobTemplateMetadata `
        -Names @('annotations', 'labels') `
        -Context 'deployed Cloud Run Job execution template metadata'
    $jobTemplateLabels = Get-ObjectProperty -Object $jobTemplateMetadata -Name 'labels'
    Assert-ExactObjectProperties `
        -Object $jobTemplateLabels `
        -Names @('client.knative.dev/nonce') `
        -Context 'deployed Cloud Run Job execution template labels'
    $jobNonce = Get-ObjectProperty `
        -Object $jobTemplateLabels `
        -Name 'client.knative.dev/nonce'
    if ($jobNonce -isnot [string] -or [string]::IsNullOrWhiteSpace($jobNonce)) {
        throw 'deployed Cloud Run Job execution template nonce is not exact'
    }
    Assert-ExactObjectProperties `
        -Object $annotations `
        -Names @(
            'run.googleapis.com/client-name',
            'run.googleapis.com/client-version',
            'run.googleapis.com/cloudsql-instances'
        ) `
        -Context 'deployed Cloud Run Job execution annotations'
    if (
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $annotations -Name 'run.googleapis.com/client-name') `
            -Expected $jobClientName) -or
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $annotations -Name 'run.googleapis.com/client-version') `
            -Expected $jobClientVersion)
    ) {
        throw 'deployed Cloud Run Job execution client identity is not exact'
    }
    Assert-ExactObjectProperties `
        -Object $executionSpec `
        -Names @('parallelism', 'taskCount', 'template') `
        -Context 'deployed Cloud Run Job execution spec'
    Assert-ExactObjectProperties `
        -Object $taskTemplate `
        -Names @('spec') `
        -Context 'deployed Cloud Run Job task template'
    $taskSpecProperties = @(
        'containers',
        'maxRetries',
        'serviceAccountName',
        'timeoutSeconds'
    )
    if (Test-ObjectProperty -Object $taskSpec -Name 'volumes') {
        $taskSpecProperties += 'volumes'
    }
    Assert-ExactObjectProperties `
        -Object $taskSpec `
        -Names $taskSpecProperties `
        -Context 'deployed Cloud Run Job task spec'
    Assert-AbsentOrEmptyArrayProperty `
        -Object $taskSpec `
        -Name 'volumes' `
        -Context 'deployed Cloud Run Job volumes'
    $containers = Get-ObjectProperty -Object $taskSpec -Name 'containers'
    if (
        $containers -isnot [System.Array] -or
        $containers.Count -ne 1 -or
        $containers[0] -isnot [pscustomobject]
    ) {
        throw 'deployed Cloud Run Job does not have exactly one container'
    }
    $container = $containers[0]
    if (
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $container -Name 'image') `
            -Expected $ImmutableImage) -or
        -not (Test-ExactStringArray `
            -Actual (Get-ObjectProperty -Object $container -Name 'command') `
            -Expected @('hk-movie-rag')) -or
        -not (Test-ExactStringArray `
            -Actual (Get-ObjectProperty -Object $container -Name 'args') `
            -Expected $ExpectedArguments)
    ) {
        throw 'deployed Cloud Run Job image, command, or ordered arguments drifted'
    }
    $containerProperties = @('args', 'command', 'env', 'image', 'resources')
    foreach ($optionalProperty in @('envFrom', 'volumeMounts')) {
        if (Test-ObjectProperty -Object $container -Name $optionalProperty) {
            $containerProperties += $optionalProperty
        }
    }
    Assert-ExactObjectProperties `
        -Object $container `
        -Names $containerProperties `
        -Context 'deployed Cloud Run Job container'
    Assert-AbsentOrEmptyArrayProperty `
        -Object $container `
        -Name 'envFrom' `
        -Context 'deployed Cloud Run Job envFrom'
    Assert-AbsentOrEmptyArrayProperty `
        -Object $container `
        -Name 'volumeMounts' `
        -Context 'deployed Cloud Run Job volume mounts'

    $resources = Get-ObjectProperty -Object $container -Name 'resources'
    Assert-ExactObjectProperties `
        -Object $resources `
        -Names @('limits') `
        -Context 'deployed Cloud Run Job resources'
    $limits = Get-ObjectProperty -Object $resources -Name 'limits'
    Assert-ExactObjectProperties `
        -Object $limits `
        -Names @('cpu', 'memory') `
        -Context 'deployed Cloud Run Job resource limits'
    if (
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $limits -Name 'cpu') `
            -Expected '2') -or
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $limits -Name 'memory') `
            -Expected '2Gi')
    ) {
        throw 'deployed Cloud Run Job CPU or memory limit drifted'
    }

    $environment = Get-ObjectProperty -Object $container -Name 'env'
    if (
        $environment -isnot [System.Array] -or
        $environment.Count -ne ($ExpectedPlainEnvironment.Count + 1)
    ) {
        throw 'deployed Cloud Run Job environment does not have the exact allowlist count'
    }
    $actualEnvironment = [System.Collections.Generic.Dictionary[string, object]]::new(
        [System.StringComparer]::Ordinal
    )
    foreach ($entry in $environment) {
        $name = Get-ObjectProperty -Object $entry -Name 'name'
        if (
            $entry -isnot [pscustomobject] -or
            $name -isnot [string] -or
            [string]::IsNullOrWhiteSpace($name) -or
            $actualEnvironment.ContainsKey($name)
        ) {
            throw 'deployed Cloud Run Job environment contains an invalid or duplicate variable'
        }
        $actualEnvironment.Add($name, $entry)
    }
    foreach ($expected in $ExpectedPlainEnvironment.GetEnumerator()) {
        if (-not $actualEnvironment.ContainsKey([string]$expected.Key)) {
            throw 'deployed Cloud Run Job is missing a fixed plain environment variable'
        }
        $entry = $actualEnvironment[[string]$expected.Key]
        Assert-ExactObjectProperties `
            -Object $entry `
            -Names @('name', 'value') `
            -Context "deployed Cloud Run Job plain environment $($expected.Key)"
        if (-not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $entry -Name 'value') `
            -Expected ([string]$expected.Value))) {
            throw 'deployed Cloud Run Job plain environment contract drifted'
        }
    }
    if (-not $actualEnvironment.ContainsKey('DB_PASSWORD')) {
        throw 'deployed Cloud Run Job is missing DB_PASSWORD'
    }
    $secretEntry = $actualEnvironment['DB_PASSWORD']
    Assert-ExactObjectProperties `
        -Object $secretEntry `
        -Names @('name', 'valueFrom') `
        -Context 'deployed Cloud Run Job DB_PASSWORD environment'
    $valueFrom = Get-ObjectProperty -Object $secretEntry -Name 'valueFrom'
    Assert-ExactObjectProperties `
        -Object $valueFrom `
        -Names @('secretKeyRef') `
        -Context 'deployed Cloud Run Job DB_PASSWORD valueFrom'
    $secretKeyRef = Get-ObjectProperty -Object $valueFrom -Name 'secretKeyRef'
    Assert-ExactObjectProperties `
        -Object $secretKeyRef `
        -Names @('name', 'key') `
        -Context 'deployed Cloud Run Job DB_PASSWORD secretKeyRef'
    $secretVersion = Get-ObjectProperty -Object $secretKeyRef -Name 'key'
    if (
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $secretKeyRef -Name 'name') `
            -Expected $dbSecret) -or
        -not (Test-ExactString -Actual $secretVersion -Expected $DbSecretVersion) -or
        $secretVersion -cnotmatch '^[1-9][0-9]*$'
    ) {
        throw 'deployed Cloud Run Job DB_PASSWORD secret reference drifted'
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

function Get-GraphRuntimeSummary {
    param(
        [Parameter(Mandatory = $true)][string]$ExecutionId,
        [Parameter(Mandatory = $true)][string]$ProjectionDigest
    )
    $filter = (
        'resource.type="cloud_run_job"' +
        ' AND resource.labels.job_name="' + $job + '"' +
        ' AND resource.labels.location="' + $Region + '"' +
        ' AND resource.labels.project_id="' + $ProjectId + '"' +
        ' AND labels."run.googleapis.com/execution_name"="' + $ExecutionId + '"' +
        ' AND logName="projects/' + $ProjectId +
            '/logs/run.googleapis.com%2Fstdout"' +
        ' AND (jsonPayload.projection_id="' + $graphProjectionId + '"' +
            ' OR textPayload=~"\\\"projection_id\\\":\\\"v1\\.2-kg1\\\"")'
    )
    $stopwatch = [System.Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        $entries = @(Invoke-GcloudArray -Arguments @(
            'logging', 'read', $filter,
            '--limit=2',
            '--order=asc',
            '--freshness=1d',
            "--project=$ProjectId"
        ) -TimeoutSeconds 300)
        if ($entries.Count -gt 0) {
            break
        }
        if ($stopwatch.Elapsed.TotalSeconds -ge $graphLogDeadlineSeconds) {
            throw 'graph runtime summary was not observed for the exact execution'
        }
        Start-Sleep -Milliseconds $jobPollMilliseconds
    }
    if ($entries.Count -ne 1) {
        throw 'graph runtime summary is missing or duplicated for the exact execution'
    }
    $entry = $entries[0]
    $resource = Get-ObjectProperty -Object $entry -Name 'resource'
    $resourceLabels = Get-ObjectProperty -Object $resource -Name 'labels'
    $labels = Get-ObjectProperty -Object $entry -Name 'labels'
    if (
        $resource -isnot [pscustomobject] -or
        $resourceLabels -isnot [pscustomobject] -or
        $labels -isnot [pscustomobject] -or
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $resource -Name 'type') `
            -Expected 'cloud_run_job') -or
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $resourceLabels -Name 'job_name') `
            -Expected $job) -or
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $resourceLabels -Name 'location') `
            -Expected $Region) -or
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $resourceLabels -Name 'project_id') `
            -Expected $ProjectId) -or
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $entry -Name 'logName') `
            -Expected "projects/$ProjectId/logs/run.googleapis.com%2Fstdout") -or
        -not (Test-ExactString `
            -Actual (
                Get-ObjectProperty `
                    -Object $labels `
                    -Name 'run.googleapis.com/execution_name'
            ) `
            -Expected $ExecutionId)
    ) {
        throw 'graph runtime log entry is outside the exact execution scope'
    }
    $hasJsonPayload = Test-ObjectProperty -Object $entry -Name 'jsonPayload'
    $hasTextPayload = Test-ObjectProperty -Object $entry -Name 'textPayload'
    if ($hasJsonPayload -eq $hasTextPayload) {
        throw 'graph runtime summary log payload shape is ambiguous'
    }
    $summary = if ($hasJsonPayload) {
        Get-ObjectProperty -Object $entry -Name 'jsonPayload'
    }
    else {
        $textPayload = Get-ObjectProperty -Object $entry -Name 'textPayload'
        if ($textPayload -isnot [string]) {
            throw 'graph runtime summary text payload is invalid'
        }
        ConvertFrom-ExactJsonObject `
            -Text $textPayload `
            -Context 'graph runtime summary text payload'
    }
    Assert-ExactObjectProperties `
        -Object $summary `
        -Names @(
            'active',
            'alias_count',
            'edge_count',
            'entity_count',
            'predicate_counts',
            'projection_digest',
            'projection_id',
            'rag_release_id',
            'run_id'
        ) `
        -Context 'graph runtime summary'
    Assert-ExactObjectProperties `
        -Object $summary.predicate_counts `
        -Names @('ACTED_IN', 'DIRECTED_BY', 'HAS_GENRE', 'WRITTEN_BY') `
        -Context 'graph runtime predicate counts'
    if (
        $summary.active -isnot [bool] -or
        $summary.active -ne $true -or
        $summary.alias_count -isnot [long] -or
        $summary.alias_count -ne 14602 -or
        $summary.edge_count -isnot [long] -or
        $summary.edge_count -ne 32083 -or
        $summary.entity_count -isnot [long] -or
        $summary.entity_count -ne 10730 -or
        $summary.predicate_counts.ACTED_IN -isnot [long] -or
        $summary.predicate_counts.ACTED_IN -ne 13740 -or
        $summary.predicate_counts.DIRECTED_BY -isnot [long] -or
        $summary.predicate_counts.DIRECTED_BY -ne 5185 -or
        $summary.predicate_counts.HAS_GENRE -isnot [long] -or
        $summary.predicate_counts.HAS_GENRE -ne 6189 -or
        $summary.predicate_counts.WRITTEN_BY -isnot [long] -or
        $summary.predicate_counts.WRITTEN_BY -ne 6969 -or
        $summary.run_id -isnot [string] -or
        $summary.run_id -cnotmatch '^[0-9a-f]{32}$' -or
        -not (Test-ExactString -Actual $summary.projection_id -Expected $graphProjectionId) -or
        -not (Test-ExactString -Actual $summary.rag_release_id -Expected $releaseId) -or
        -not (Test-ExactString `
            -Actual $summary.projection_digest `
            -Expected $ProjectionDigest)
    ) {
        throw 'graph runtime summary does not match the exact activated projection'
    }
    return [pscustomobject]@{
        active = [bool]$summary.active
        alias_count = [long]$summary.alias_count
        edge_count = [long]$summary.edge_count
        entity_count = [long]$summary.entity_count
        predicate_counts = [ordered]@{
            ACTED_IN = [long]$summary.predicate_counts.ACTED_IN
            DIRECTED_BY = [long]$summary.predicate_counts.DIRECTED_BY
            HAS_GENRE = [long]$summary.predicate_counts.HAS_GENRE
            WRITTEN_BY = [long]$summary.predicate_counts.WRITTEN_BY
        }
        projection_digest = [string]$summary.projection_digest
        projection_id = [string]$summary.projection_id
        rag_release_id = [string]$summary.rag_release_id
        run_id = [string]$summary.run_id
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
                $record.derived_byte_length -isnot [long] -or
                [int64]$record.derived_byte_length -lt 1 -or
                [int64]$record.derived_byte_length -gt 16777216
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
            $file.Length -lt 1 -or
            $file.Length -gt 16777216 -or
            [int64]$record.derived_byte_length -ne $file.Length -or
            (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash.ToLowerInvariant() -ne
                $record.derived_content_sha256
        ) {
            throw 'derived poster bytes changed after bundle construction'
        }
    }
    return $resolvedDerivedRoot
}

function Assert-ContainedGraphProjection {
    param([Parameter(Mandatory = $true)][System.IO.DirectoryInfo]$Directory)

    if (-not $Directory.Exists) {
        throw 'graph projection directory does not exist'
    }
    $resolvedRoot = (Resolve-Path -LiteralPath $repoRoot).Path.TrimEnd(
        [System.IO.Path]::DirectorySeparatorChar
    )
    $lexicalProjection = [System.IO.Path]::GetFullPath($Directory.FullName).TrimEnd(
        [System.IO.Path]::DirectorySeparatorChar
    )
    $containedPrefix = $resolvedRoot + [System.IO.Path]::DirectorySeparatorChar
    if (-not $lexicalProjection.StartsWith(
        $containedPrefix,
        [System.StringComparison]::OrdinalIgnoreCase
    )) {
        throw 'graph projection directory must remain inside the implementation worktree'
    }
    $lexicalCursor = $lexicalProjection
    while ($true) {
        $lexicalItem = Get-Item -LiteralPath $lexicalCursor -Force
        if (
            ($lexicalItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0
        ) {
            throw 'graph projection path contains a reparse entry'
        }
        if ([string]::Equals(
            $lexicalCursor,
            $resolvedRoot,
            [System.StringComparison]::OrdinalIgnoreCase
        )) {
            break
        }
        $lexicalParent = [System.IO.Path]::GetDirectoryName($lexicalCursor)
        if ([string]::IsNullOrWhiteSpace($lexicalParent)) {
            throw 'graph projection path escaped the implementation worktree'
        }
        $lexicalCursor = $lexicalParent
    }
    $resolvedProjection = (Resolve-Path -LiteralPath $Directory.FullName).Path.TrimEnd(
        [System.IO.Path]::DirectorySeparatorChar
    )
    if (-not $resolvedProjection.StartsWith(
        $containedPrefix,
        [System.StringComparison]::OrdinalIgnoreCase
    )) {
        throw 'graph projection directory must remain inside the implementation worktree'
    }

    $cursor = $resolvedProjection
    while ($true) {
        $item = Get-Item -LiteralPath $cursor -Force
        if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw 'graph projection path contains a reparse entry'
        }
        if ([string]::Equals(
            $cursor,
            $resolvedRoot,
            [System.StringComparison]::OrdinalIgnoreCase
        )) {
            break
        }
        $parent = [System.IO.Path]::GetDirectoryName($cursor)
        if ([string]::IsNullOrWhiteSpace($parent)) {
            throw 'graph projection path escaped the implementation worktree'
        }
        $cursor = $parent
    }

    $expectedNames = @(
        'kg_aliases.jsonl',
        'kg_edges.jsonl',
        'kg_entities.jsonl',
        'kg_projection_manifest.json'
    )
    $entries = @(Get-ChildItem -LiteralPath $resolvedProjection -Force)
    if (
        $entries.Count -ne $expectedNames.Count -or
        (Compare-Object -CaseSensitive `
            -ReferenceObject $expectedNames `
            -DifferenceObject @($entries.Name | Sort-Object -CaseSensitive))
    ) {
        throw 'graph projection directory is not the exact four-file artifact set'
    }
    foreach ($entry in $entries) {
        if (
            $entry.PSIsContainer -or
            ($entry.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0
        ) {
            throw 'graph projection directory contains a non-regular or reparse entry'
        }
    }

    $manifestPath = Join-Path $resolvedProjection 'kg_projection_manifest.json'
    $authorityPath = Join-Path `
        $repoRoot `
        'src/hk_movie_rag/authorities/kg_projection_v1_2_kg1.json'
    $manifestBytes = [System.IO.File]::ReadAllBytes($manifestPath)
    $authorityBytes = [System.IO.File]::ReadAllBytes($authorityPath)
    if (-not [System.Linq.Enumerable]::SequenceEqual[byte](
        $manifestBytes,
        $authorityBytes
    )) {
        throw 'graph projection manifest bytes differ from the packaged authority'
    }
    $authority = ConvertFrom-ExactJsonObject `
        -Text ([System.Text.Encoding]::UTF8.GetString($authorityBytes)) `
        -Context 'packaged graph projection authority'
    Assert-ExactObjectProperties `
        -Object $authority `
        -Names @(
            'artifacts',
            'expected_counts',
            'movies_artifact_sha256',
            'normalization_policy_sha256',
            'projection_digest',
            'projection_id',
            'rag_config_sha256',
            'rag_movie_set_sha256',
            'rag_release_id',
            'recommendation_policy_sha256',
            'release_manifest_file_sha256',
            'schema_version',
            'upstream_source_manifest_sha256'
        ) `
        -Context 'packaged graph projection authority'
    if (
        -not (Test-ExactString -Actual $authority.projection_id -Expected $graphProjectionId) -or
        -not (Test-ExactString -Actual $authority.rag_release_id -Expected $releaseId) -or
        -not (Test-ExactString -Actual $authority.schema_version -Expected '1.0') -or
        $authority.projection_digest -isnot [string] -or
        -not (Test-ExactString `
            -Actual $authority.projection_digest `
            -Expected $packagedGraphProjectionSha256)
    ) {
        throw 'packaged graph projection identity is invalid'
    }
    Assert-ExactObjectProperties `
        -Object $authority.expected_counts `
        -Names @('aliases', 'edges', 'entities') `
        -Context 'packaged graph expected counts'
    $expectedCountContracts = [ordered]@{
        aliases = [ordered]@{ genre = 33; movie = 8526; person = 6043; total = 14602 }
        edges = [ordered]@{
            ACTED_IN = 13740
            DIRECTED_BY = 5185
            HAS_GENRE = 6189
            WRITTEN_BY = 6969
            total = 32083
        }
        entities = [ordered]@{ genre = 33; movie = 4658; person = 6039; total = 10730 }
    }
    foreach ($section in $expectedCountContracts.GetEnumerator()) {
        $actualSection = Get-ObjectProperty -Object $authority.expected_counts -Name $section.Key
        Assert-ExactObjectProperties `
            -Object $actualSection `
            -Names @($section.Value.Keys) `
            -Context "packaged graph $($section.Key) counts"
        foreach ($count in $section.Value.GetEnumerator()) {
            $actualCount = Get-ObjectProperty -Object $actualSection -Name $count.Key
            if ($actualCount -isnot [long] -or $actualCount -ne $count.Value) {
                throw 'packaged graph expected counts drifted'
            }
        }
    }

    $artifacts = Get-ObjectProperty -Object $authority -Name 'artifacts'
    if ($artifacts -isnot [System.Array] -or $artifacts.Count -ne 3) {
        throw 'packaged graph artifact authority is not an exact array'
    }
    $artifactByName = [System.Collections.Generic.Dictionary[string, object]]::new(
        [System.StringComparer]::Ordinal
    )
    foreach ($artifact in $artifacts) {
        Assert-ExactObjectProperties `
            -Object $artifact `
            -Names @('path', 'row_count', 'sha256', 'size_bytes') `
            -Context 'packaged graph artifact'
        $name = Get-ObjectProperty -Object $artifact -Name 'path'
        $rowCount = Get-ObjectProperty -Object $artifact -Name 'row_count'
        $sha256 = Get-ObjectProperty -Object $artifact -Name 'sha256'
        $sizeBytes = Get-ObjectProperty -Object $artifact -Name 'size_bytes'
        if (
            $name -isnot [string] -or
            $name -notin @('kg_aliases.jsonl', 'kg_edges.jsonl', 'kg_entities.jsonl') -or
            $artifactByName.ContainsKey($name) -or
            $rowCount -isnot [long] -or
            $sizeBytes -isnot [long] -or
            $sizeBytes -lt 1 -or
            $sha256 -isnot [string] -or
            $sha256 -cnotmatch '^[0-9a-f]{64}$'
        ) {
            throw 'packaged graph artifact authority is invalid'
        }
        $artifactByName.Add($name, $artifact)
    }
    $expectedRows = @{
        'kg_aliases.jsonl' = 14602
        'kg_edges.jsonl' = 32083
        'kg_entities.jsonl' = 10730
    }
    foreach ($name in $expectedRows.Keys) {
        if (-not $artifactByName.ContainsKey($name)) {
            throw 'packaged graph artifact authority is incomplete'
        }
        $artifact = $artifactByName[$name]
        $path = Join-Path $resolvedProjection $name
        if (
            $artifact.row_count -ne $expectedRows[$name] -or
            (Get-Item -LiteralPath $path).Length -ne $artifact.size_bytes -or
            (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant() -cne
                $artifact.sha256
        ) {
            throw 'graph projection artifact bytes differ from the packaged authority'
        }
    }
    return [pscustomobject]@{
        Directory = $resolvedProjection
        ManifestPath = $manifestPath
        ManifestSha256 = (
            Get-FileHash -LiteralPath $manifestPath -Algorithm SHA256
        ).Hash.ToLowerInvariant()
        ManifestSize = [int64]$manifestBytes.Length
        ProjectionDigest = [string]$authority.projection_digest
        Authority = $authority
        Artifacts = $artifactByName
    }
}

function Get-FileMd5Base64 {
    param([Parameter(Mandatory = $true)][string]$Path)
    $stream = [System.IO.File]::OpenRead($Path)
    $md5 = [System.Security.Cryptography.MD5]::Create()
    try {
        return [Convert]::ToBase64String($md5.ComputeHash($stream))
    }
    finally {
        $md5.Dispose()
        $stream.Dispose()
    }
}

function New-GraphProjectionSnapshot {
    param([Parameter(Mandatory = $true)][pscustomobject]$Projection)
    $temporaryBase = [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath()).TrimEnd(
        [System.IO.Path]::DirectorySeparatorChar
    )
    $snapshot = Join-Path $temporaryBase "hk-rag-graph-$([Guid]::NewGuid().ToString('N'))"
    $null = New-Item -ItemType Directory -Path $snapshot
    $snapshotItem = Get-Item -LiteralPath $snapshot -Force
    if (
        -not $snapshotItem.PSIsContainer -or
        ($snapshotItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0 -or
        [System.IO.Path]::GetDirectoryName($snapshot) -cne $temporaryBase -or
        [System.IO.Path]::GetFileName($snapshot) -cnotmatch '^hk-rag-graph-[0-9a-f]{32}$'
    ) {
        throw 'graph projection snapshot failed its exact temporary boundary'
    }
    try {
        foreach ($name in @(
            'kg_aliases.jsonl',
            'kg_edges.jsonl',
            'kg_entities.jsonl',
            'kg_projection_manifest.json'
        )) {
            Copy-Item `
                -LiteralPath (Join-Path $Projection.Directory $name) `
                -Destination (Join-Path $snapshot $name)
        }
        foreach ($name in @('kg_aliases.jsonl', 'kg_edges.jsonl', 'kg_entities.jsonl')) {
            $authority = $Projection.Artifacts[$name]
            $sourcePath = Join-Path $Projection.Directory $name
            $snapshotPath = Join-Path $snapshot $name
            foreach ($path in @($sourcePath, $snapshotPath)) {
                if (
                    (Get-Item -LiteralPath $path).Length -ne $authority.size_bytes -or
                    (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant() -cne
                        $authority.sha256
                ) {
                    throw 'graph projection changed before its immutable publication snapshot'
                }
            }
        }
        $snapshotManifest = Join-Path $snapshot 'kg_projection_manifest.json'
        if (
            (Get-FileHash -LiteralPath $Projection.ManifestPath -Algorithm SHA256).Hash.ToLowerInvariant() -cne
                $Projection.ManifestSha256 -or
            (Get-FileHash -LiteralPath $snapshotManifest -Algorithm SHA256).Hash.ToLowerInvariant() -cne
                $Projection.ManifestSha256
        ) {
            throw 'graph projection manifest changed before immutable publication'
        }
        $Projection | Add-Member -NotePropertyName SnapshotDirectory -NotePropertyValue $snapshot
        return $Projection
    }
    catch {
        Remove-Item -LiteralPath $snapshot -Recurse -Force
        throw
    }
}

function Remove-GraphProjectionSnapshot {
    param([Parameter(Mandatory = $true)][string]$Path)
    $temporaryBase = [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath()).TrimEnd(
        [System.IO.Path]::DirectorySeparatorChar
    )
    $resolved = (Resolve-Path -LiteralPath $Path).Path
    $item = Get-Item -LiteralPath $resolved -Force
    if (
        -not $item.PSIsContainer -or
        ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0 -or
        [System.IO.Path]::GetDirectoryName($resolved) -cne $temporaryBase -or
        [System.IO.Path]::GetFileName($resolved) -cnotmatch '^hk-rag-graph-[0-9a-f]{32}$'
    ) {
        throw 'graph projection snapshot cleanup failed its exact temporary boundary'
    }
    Remove-Item -LiteralPath $resolved -Recurse -Force
}

function Assert-ImmutableGraphObjectDescription {
    param(
        [Parameter(Mandatory = $true)][pscustomobject]$Description,
        [Parameter(Mandatory = $true)][pscustomobject]$Spec,
        [AllowEmptyString()][string]$ExpectedGeneration = ''
    )
    $actualSha256 = Get-ImmutableReleaseObjectSha256 -Description $Description
    $rawGeneration = Get-ObjectProperty -Object $Description -Name 'generation'
    $generationText = [string]$rawGeneration
    $generation = 0L
    $rawSize = Get-ObjectProperty -Object $Description -Name 'size'
    if (
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $Description -Name 'name') `
            -Expected $Spec.ObjectName) -or
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $Description -Name 'bucket') `
            -Expected $bucket) -or
        $rawGeneration -isnot [string] -or
        $generationText -cnotmatch '^[1-9][0-9]*$' -or
        -not [int64]::TryParse($generationText, [ref]$generation) -or
        $generation -lt 1 -or
        (
            -not [string]::IsNullOrEmpty($ExpectedGeneration) -and
            -not (Test-ExactString -Actual $generationText -Expected $ExpectedGeneration)
        ) -or
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $Description -Name 'md5_hash') `
            -Expected $Spec.Md5Base64) -or
        -not (Test-ExactString -Actual $actualSha256 -Expected $Spec.Sha256) -or
        $rawSize -isnot [long] -or
        $rawSize -ne $Spec.Size -or
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $Description -Name 'content_type') `
            -Expected $Spec.ContentType) -or
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $Description -Name 'cache_control') `
            -Expected 'private,no-store')
    ) {
        throw 'immutable graph object exists with different bytes or metadata'
    }
    return [pscustomobject]@{
        ObjectName = $Spec.ObjectName
        Generation = $generationText
        Sha256 = $Spec.Sha256
        Md5 = $Spec.Md5Base64
        Size = $Spec.Size
        ContentType = $Spec.ContentType
        CacheControl = 'private,no-store'
    }
}

function New-GraphObjectSpec {
    param(
        [Parameter(Mandatory = $true)][string]$FileName,
        [Parameter(Mandatory = $true)][string]$ContentType,
        [Parameter(Mandatory = $true)][pscustomobject]$Projection
    )
    if (-not (Test-ObjectProperty -Object $Projection -Name 'SnapshotDirectory')) {
        throw 'graph projection publication requires a verified private snapshot'
    }
    $path = Join-Path $Projection.SnapshotDirectory $FileName
    $artifact = if ($FileName -ceq 'kg_projection_manifest.json') {
        $null
    }
    else {
        $Projection.Artifacts[$FileName]
    }
    $expectedSha256 = if ($null -eq $artifact) {
        $Projection.ManifestSha256
    }
    else {
        [string]$artifact.sha256
    }
    $expectedSize = if ($null -eq $artifact) {
        $Projection.ManifestSize
    }
    else {
        [int64]$artifact.size_bytes
    }
    if (
        (Get-Item -LiteralPath $path).Length -ne $expectedSize -or
        (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant() -cne
            $expectedSha256
    ) {
        throw 'graph projection snapshot no longer matches packaged authority'
    }
    return [pscustomobject]@{
        FileName = $FileName
        LocalPath = $path
        ObjectName = "$graphPrefix$FileName"
        Uri = "gs://$bucket/$graphPrefix$FileName"
        ContentType = $ContentType
        Sha256 = $expectedSha256
        Md5Base64 = Get-FileMd5Base64 -Path $path
        Size = $expectedSize
    }
}

function Publish-ImmutableGraphProjection {
    param([Parameter(Mandatory = $true)][pscustomobject]$Projection)

    # The explicit list is an authority: never inherit the manifest's lexical order.
    $specs = @(
        New-GraphObjectSpec `
            -FileName 'kg_entities.jsonl' `
            -ContentType 'application/x-ndjson' `
            -Projection $Projection
        New-GraphObjectSpec `
            -FileName 'kg_aliases.jsonl' `
            -ContentType 'application/x-ndjson' `
            -Projection $Projection
        New-GraphObjectSpec `
            -FileName 'kg_edges.jsonl' `
            -ContentType 'application/x-ndjson' `
            -Projection $Projection
        New-GraphObjectSpec `
            -FileName 'kg_projection_manifest.json' `
            -ContentType 'application/json' `
            -Projection $Projection
    )
    $observed = [System.Collections.Generic.Dictionary[string, object]]::new(
        [System.StringComparer]::Ordinal
    )
    $identities = [System.Collections.Generic.Dictionary[string, object]]::new(
        [System.StringComparer]::Ordinal
    )

    # First pass is read-only. A conflicting published manifest or child fails
    # before any absent child can be created.
    foreach ($spec in $specs) {
        $description = Get-GcsObjectDescription -Uri $spec.Uri
        $observed.Add($spec.FileName, $description)
        if ($null -ne $description) {
            $identity = Assert-ImmutableGraphObjectDescription `
                -Description $description `
                -Spec $spec
            $identities.Add($spec.FileName, $identity)
        }
    }
    $manifestExists = $null -ne $observed['kg_projection_manifest.json']
    if ($manifestExists) {
        foreach ($spec in $specs[0..2]) {
            if ($null -eq $observed[$spec.FileName]) {
                throw 'published graph manifest has an incomplete immutable artifact set'
            }
        }
        foreach ($spec in $specs) {
            $description = Get-GcsObjectDescription -Uri $spec.Uri
            if ($null -eq $description) {
                throw 'published graph projection changed during replay verification'
            }
            $identities[$spec.FileName] = Assert-ImmutableGraphObjectDescription `
                -Description $description `
                -Spec $spec `
                -ExpectedGeneration $identities[$spec.FileName].Generation
        }
        return @($specs | ForEach-Object { $identities[$_.FileName] })
    }

    foreach ($spec in $specs[0..2]) {
        if ($null -ne $observed[$spec.FileName]) {
            continue
        }
        $createResult = Invoke-GcloudResult -Arguments @(
            'storage', 'cp', $spec.LocalPath, $spec.Uri,
            "--content-type=$($spec.ContentType)",
            "--content-md5=$($spec.Md5Base64)",
            '--cache-control=private,no-store',
            "--custom-metadata=sha256=$($spec.Sha256)",
            '--if-generation-match=0',
            "--project=$ProjectId",
            '--quiet'
        ) -AllowFailure
        $winner = Get-GcsObjectDescription -Uri $spec.Uri
        if ($null -eq $winner) {
            throw 'immutable graph object creation failed without a verifiable winner'
        }
        $identity = Assert-ImmutableGraphObjectDescription `
            -Description $winner `
            -Spec $spec
        $observed[$spec.FileName] = $winner
        $identities[$spec.FileName] = $identity
        if ($createResult.ExitCode -ne 0) {
            # Exact validation above is the only accepted generation-zero race winner.
        }
    }

    # Re-read all children and pin their generations before publishing authority.
    foreach ($spec in $specs[0..2]) {
        $description = Get-GcsObjectDescription -Uri $spec.Uri
        if ($null -eq $description) {
            throw 'immutable graph child disappeared before manifest publication'
        }
        $identities[$spec.FileName] = Assert-ImmutableGraphObjectDescription `
            -Description $description `
            -Spec $spec `
            -ExpectedGeneration $identities[$spec.FileName].Generation
    }

    $manifestSpec = $specs[3]
    $manifestCreate = Invoke-GcloudResult -Arguments @(
        'storage', 'cp', $manifestSpec.LocalPath, $manifestSpec.Uri,
        '--content-type=application/json',
        "--content-md5=$($manifestSpec.Md5Base64)",
        '--cache-control=private,no-store',
        "--custom-metadata=sha256=$($manifestSpec.Sha256)",
        '--if-generation-match=0',
        "--project=$ProjectId",
        '--quiet'
    ) -AllowFailure
    $manifestDescription = Get-GcsObjectDescription -Uri $manifestSpec.Uri
    if ($null -eq $manifestDescription) {
        throw 'immutable graph manifest creation failed without a verifiable winner'
    }
    $identities[$manifestSpec.FileName] = Assert-ImmutableGraphObjectDescription `
        -Description $manifestDescription `
        -Spec $manifestSpec
    if ($manifestCreate.ExitCode -ne 0) {
        # Concurrent publication is accepted only after exact manifest validation.
    }
    # Final receipt evidence spans the manifest-last window: re-read every object
    # at its pinned generation after the manifest winner is known.
    foreach ($spec in $specs) {
        $description = Get-GcsObjectDescription -Uri $spec.Uri
        if ($null -eq $description) {
            throw 'immutable graph projection changed after manifest publication'
        }
        $identities[$spec.FileName] = Assert-ImmutableGraphObjectDescription `
            -Description $description `
            -Spec $spec `
            -ExpectedGeneration $identities[$spec.FileName].Generation
    }
    return @($specs | ForEach-Object { $identities[$_.FileName] })
}

$script:DeploymentStage = 'local_preflight'
$trackedStatus = Invoke-Local -Executable 'git' -Arguments @(
    'status', '--porcelain', '--untracked-files=all'
) -WorkingDirectory $repoRoot
if (-not [string]::IsNullOrWhiteSpace($trackedStatus)) {
    throw 'deployment requires a clean worktree so the image tag identifies its source'
}
$gitCommit = Get-ExactGitCommit
$gitSha = $gitCommit.Substring(0, 12)

$operatorAccessCode = [string]$env:RAG_DEMO_ACCESS_KEY
if (
    [string]::IsNullOrWhiteSpace($operatorAccessCode) -or
    $operatorAccessCode.Length -gt 4096 -or
    $operatorAccessCode -match '[\x00-\x1f\x7f]'
) {
    throw 'Apply requires RAG_DEMO_ACCESS_KEY in the operator environment'
}

$graphProjection = $null
if ($EnableGraphAtlas) {
    $script:DeploymentStage = 'graph_projection_verify'
    $graphProjection = Assert-ContainedGraphProjection -Directory $GraphProjectionDirectory
    $graphVerificationText = Invoke-Local -Executable 'uv' -Arguments @(
        'run', 'hk-movie-rag', 'verify-kg-projection', $graphProjection.ManifestPath
    ) -WorkingDirectory $repoRoot
    $graphVerification = ConvertFrom-ExactJsonObject `
        -Text $graphVerificationText `
        -Context 'local graph projection verification'
    Assert-ExactObjectProperties `
        -Object $graphVerification `
        -Names @(
            'alias_count',
            'edge_count',
            'entity_count',
            'projection_digest',
            'projection_id',
            'rag_release_id',
            'valid'
        ) `
        -Context 'local graph projection verification'
    if (
        $graphVerification.valid -isnot [bool] -or
        $graphVerification.valid -ne $true -or
        $graphVerification.alias_count -isnot [long] -or
        $graphVerification.alias_count -ne 14602 -or
        $graphVerification.edge_count -isnot [long] -or
        $graphVerification.edge_count -ne 32083 -or
        $graphVerification.entity_count -isnot [long] -or
        $graphVerification.entity_count -ne 10730 -or
        -not (Test-ExactString `
            -Actual $graphVerification.projection_digest `
            -Expected $graphProjection.ProjectionDigest) -or
        -not (Test-ExactString `
            -Actual $graphVerification.projection_id `
            -Expected $graphProjectionId) -or
        -not (Test-ExactString `
            -Actual $graphVerification.rag_release_id `
            -Expected $releaseId)
    ) {
        throw 'local graph projection verification does not match packaged authority'
    }
}

$script:DeploymentStage = 'rag_bundle_verify'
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

# Capture a restorable, non-floating production state before any cloud mutation.
$script:DeploymentStage = 'prior_state_capture'
$priorServiceDescription = Invoke-GcloudObject -Arguments @(
    'run', 'services', 'describe', $service,
    "--region=$Region",
    "--project=$ProjectId"
)
$priorService = Assert-ServiceObservation -Description $priorServiceDescription
$priorServiceUrl = $priorService.Url
$priorTraffic = Get-ExactPinnedTrafficState `
    -Status $priorService.Status `
    -AllowCandidateTag
$priorRevision = $priorTraffic.StableRevision
$script:ReceiptPriorRevision = $priorRevision
$priorLatestCreatedRevision = Get-ServiceRevisionName `
    -Status $priorService.Status `
    -Name 'latestCreatedRevisionName'
$priorLatestReadyRevision = Get-ServiceRevisionName `
    -Status $priorService.Status `
    -Name 'latestReadyRevisionName'
if (
    $priorLatestReadyRevision -cne $priorRevision -and
    $priorLatestReadyRevision -cne $priorLatestCreatedRevision
) {
    throw 'Cloud Run prior ready revision is outside the captured serving/candidate set'
}
$capturedReusableCandidateRevision = [string]$priorTraffic.CandidateRevision
$capturedReusableCandidateUrl = [string]$priorTraffic.CandidateUrl
if (-not [string]::IsNullOrEmpty($capturedReusableCandidateRevision)) {
    if (
        $capturedReusableCandidateRevision -cne $priorLatestCreatedRevision -or
        $capturedReusableCandidateRevision -ceq $priorRevision
    ) {
        throw 'Cloud Run owned candidate tag is not the exact latest created revision'
    }
    $capturedPriorV2 = Get-CloudRunV2ServiceState `
        -ExpectedStableRevision $priorRevision `
        -ExpectedCandidateRevision $capturedReusableCandidateRevision `
        -ExpectedLatestCreatedRevision $capturedReusableCandidateRevision `
        -ExpectedLatestReadyRevisions @($priorRevision, $capturedReusableCandidateRevision) `
        -ExpectedUrl $priorServiceUrl `
        -ExpectedCandidateUrl $capturedReusableCandidateUrl `
        -RequireCandidateTag
}
else {
    if ($priorLatestCreatedRevision -cne $priorRevision) {
        throw 'Cloud Run has an untagged non-serving latest revision outside rollout ownership'
    }
    $capturedPriorV2 = Get-CloudRunV2ServiceState `
        -ExpectedStableRevision $priorRevision `
        -ExpectedLatestCreatedRevision $priorRevision `
        -ExpectedLatestReadyRevisions @($priorRevision) `
        -ExpectedUrl $priorServiceUrl
}
$priorRevisionDescription = Invoke-GcloudObject -Arguments @(
    'run', 'revisions', 'describe', $priorRevision,
    "--region=$Region",
    "--project=$ProjectId"
)
$priorSmokeOracle = Get-RevisionSmokeOracle `
    -Description $priorRevisionDescription `
    -Revision $priorRevision
$script:DeploymentStage = 'prior_stable_smoke'
$priorSmoke = Invoke-DeploymentSmoke -Role 'prior' `
    -BaseUrl $priorServiceUrl `
    -Revision $priorSmokeOracle.Revision `
    -ImageDigest $priorSmokeOracle.ImageDigest `
    -GraphMode $priorSmokeOracle.GraphMode `
    -ProjectionDigest $priorSmokeOracle.ProjectionDigest `
    -AssetDigest $priorSmokeOracle.AssetDigest
$script:ReceiptPriorSmokePassed = $true

$script:DeploymentStage = 'cloud_preflight'
$dbSecretVersion = Get-EnabledSecretVersion -Name $dbSecret
$demoSecretVersion = Get-EnabledSecretVersion -Name $demoSecret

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
$script:DeploymentStage = 'immutable_release_upload'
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
$graphObjectIdentities = @()
if ($EnableGraphAtlas) {
    $script:DeploymentStage = 'immutable_graph_upload'
    $graphPublicationSnapshot = New-GraphProjectionSnapshot -Projection $graphProjection
    try {
        $snapshotVerificationText = Invoke-Local -Executable 'uv' -Arguments @(
            'run',
            'hk-movie-rag',
            'verify-kg-projection',
            (Join-Path $graphPublicationSnapshot.SnapshotDirectory 'kg_projection_manifest.json')
        ) -WorkingDirectory $repoRoot
        $snapshotVerification = ConvertFrom-ExactJsonObject `
            -Text $snapshotVerificationText `
            -Context 'snapshotted graph projection verification'
        Assert-ExactObjectProperties `
            -Object $snapshotVerification `
            -Names @(
                'alias_count',
                'edge_count',
                'entity_count',
                'projection_digest',
                'projection_id',
                'rag_release_id',
                'valid'
            ) `
            -Context 'snapshotted graph projection verification'
        if (
            $snapshotVerification.valid -isnot [bool] -or
            $snapshotVerification.valid -ne $true -or
            $snapshotVerification.alias_count -isnot [long] -or
            $snapshotVerification.alias_count -ne 14602 -or
            $snapshotVerification.edge_count -isnot [long] -or
            $snapshotVerification.edge_count -ne 32083 -or
            $snapshotVerification.entity_count -isnot [long] -or
            $snapshotVerification.entity_count -ne 10730 -or
            -not (Test-ExactString `
                -Actual $snapshotVerification.projection_digest `
                -Expected $graphProjection.ProjectionDigest) -or
            -not (Test-ExactString `
                -Actual $snapshotVerification.projection_id `
                -Expected $graphProjectionId) -or
            -not (Test-ExactString `
                -Actual $snapshotVerification.rag_release_id `
                -Expected $releaseId)
        ) {
            throw 'snapshotted graph projection verification does not match authority'
        }
        $graphObjectIdentities = @(
            Publish-ImmutableGraphProjection -Projection $graphPublicationSnapshot
        )
    }
    finally {
        Remove-GraphProjectionSnapshot -Path $graphPublicationSnapshot.SnapshotDirectory
    }
}
$script:DeploymentStage = 'poster_upload_verify'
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
$script:DeploymentStage = 'image_build'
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

$script:DeploymentStage = 'existing_job_identity'
Assert-ExistingJobIdentity -JobName $job
Assert-ExistingJobIdentity -JobName $posterVerifyJob

$jobEnvironment = @(
    "DB_NAME=$database",
    "DB_USER=$databaseUser",
    "INSTANCE_CONNECTION_NAME=$instanceConnection",
    "RAG_GCP_PROJECT_ID=$ProjectId",
    'RAG_VERTEX_LOCATION=global'
) -join ','
$manifestUri = "gs://$bucket/$manifestObject"
$jobArguments = @(
    'ingest-rag-bundle',
    $manifestUri,
    '--require-existing-active',
    '--require-embedded',
    '0',
    '--require-skipped',
    '4664'
)
$script:DeploymentStage = 'rag_ingest_job'
Assert-NoActiveJobExecution -JobName $job
$null = Invoke-Gcloud -Arguments @(
    'run', 'jobs', 'deploy', $job,
    '--image', $immutableImage,
    "--region=$Region",
    "--service-account=$serviceAccount",
    '--set-cloudsql-instances', $instanceConnection,
    '--set-env-vars', $jobEnvironment,
    '--set-secrets', "DB_PASSWORD=$dbSecret`:$dbSecretVersion",
    '--command=hk-movie-rag',
    '--args', ($jobArguments -join ','),
    '--tasks=1',
    '--parallelism=1',
    '--max-retries=0',
    '--task-timeout=86400s',
    '--cpu=2',
    '--memory=2Gi',
    "--project=$ProjectId",
    '--quiet'
)
Assert-ObservedJobDeployment `
    -JobName $job `
    -ImmutableImage $immutableImage `
    -InstanceConnection $instanceConnection `
    -ExpectedPlainEnvironment ([ordered]@{
        DB_NAME = $database
        DB_USER = $databaseUser
        INSTANCE_CONNECTION_NAME = $instanceConnection
        RAG_GCP_PROJECT_ID = $ProjectId
        RAG_VERTEX_LOCATION = 'global'
    }) `
    -ExpectedArguments $jobArguments `
    -DbSecretVersion $dbSecretVersion
Assert-NoActiveJobExecution -JobName $job
$execution = Invoke-GcloudJson -Arguments @(
    'run', 'jobs', 'execute', $job,
    "--region=$Region",
    "--project=$ProjectId",
    '--quiet'
)
$executionId = Get-ControlledExecutionId -Execution $execution -JobName $job
$null = Wait-JobExecution -ExecutionId $executionId -JobName $job

$graphExecutionId = $null
$graphRuntimeSummary = $null
if ($EnableGraphAtlas) {
    $script:DeploymentStage = 'graph_activation_job'
    $graphManifestUri = "gs://$bucket/${graphPrefix}kg_projection_manifest.json"
    $graphJobEnvironment = @(
        "DB_NAME=$database",
        "DB_USER=$databaseUser",
        "INSTANCE_CONNECTION_NAME=$instanceConnection",
        "RAG_GCP_PROJECT_ID=$ProjectId",
        "RAG_RELEASE_BUCKET=$bucket"
    ) -join ','
    $graphJobArguments = @(
        'ingest-kg-projection',
        $graphManifestUri,
        '--require-projection-id',
        $graphProjectionId,
        '--require-projection-sha256',
        [string]$graphProjection.ProjectionDigest
    )
    Assert-NoActiveJobExecution -JobName $job
    $null = Invoke-Gcloud -Arguments @(
        'run', 'jobs', 'deploy', $job,
        '--image', $immutableImage,
        "--region=$Region",
        "--service-account=$serviceAccount",
        '--set-cloudsql-instances', $instanceConnection,
        '--set-env-vars', $graphJobEnvironment,
        '--set-secrets', "DB_PASSWORD=$dbSecret`:$dbSecretVersion",
        '--command=hk-movie-rag',
        '--args', ($graphJobArguments -join ','),
        '--tasks=1',
        '--parallelism=1',
        '--max-retries=0',
        '--task-timeout=86400s',
        '--cpu=2',
        '--memory=2Gi',
        "--project=$ProjectId",
        '--quiet'
    )
    Assert-ObservedJobDeployment `
        -JobName $job `
        -ImmutableImage $immutableImage `
        -InstanceConnection $instanceConnection `
        -ExpectedPlainEnvironment ([ordered]@{
            DB_NAME = $database
            DB_USER = $databaseUser
            INSTANCE_CONNECTION_NAME = $instanceConnection
            RAG_GCP_PROJECT_ID = $ProjectId
            RAG_RELEASE_BUCKET = $bucket
        }) `
        -ExpectedArguments $graphJobArguments `
        -DbSecretVersion $dbSecretVersion
    Assert-NoActiveJobExecution -JobName $job
    $graphExecution = Invoke-GcloudJson -Arguments @(
        'run', 'jobs', 'execute', $job,
        "--region=$Region",
        "--project=$ProjectId",
        '--quiet'
    )
    $graphExecutionId = Get-ControlledExecutionId `
        -Execution $graphExecution `
        -JobName $job
    $script:ReceiptGraphExecution = $graphExecutionId
    $null = Wait-JobExecution -ExecutionId $graphExecutionId -JobName $job
    $graphRuntimeSummary = Get-GraphRuntimeSummary `
        -ExecutionId $graphExecutionId `
        -ProjectionDigest $graphProjection.ProjectionDigest
}

$posterVerifyEnvironment = @(
    "DB_NAME=$database",
    "DB_USER=$databaseUser",
    "INSTANCE_CONNECTION_NAME=$instanceConnection",
    "GOOGLE_CLOUD_PROJECT=$ProjectId"
) -join ','
$posterVerifyArguments = @(
    'verify-poster-fleet',
    '--release-id',
    $releaseId,
    '--bucket',
    $bucket,
    '--workers',
    '16'
)
$script:DeploymentStage = 'poster_verify_job'
Assert-NoActiveJobExecution -JobName $posterVerifyJob
$null = Invoke-Gcloud -Arguments @(
    'run', 'jobs', 'deploy', $posterVerifyJob,
    '--image', $immutableImage,
    "--region=$Region",
    "--service-account=$serviceAccount",
    '--set-cloudsql-instances', $instanceConnection,
    '--set-env-vars', $posterVerifyEnvironment,
    '--set-secrets', "DB_PASSWORD=$dbSecret`:$dbSecretVersion",
    '--command=hk-movie-rag',
    '--args', ($posterVerifyArguments -join ','),
    '--tasks=1',
    '--parallelism=1',
    '--max-retries=0',
    '--task-timeout=86400s',
    '--cpu=2',
    '--memory=2Gi',
    "--project=$ProjectId",
    '--quiet'
)
Assert-ObservedJobDeployment `
    -JobName $posterVerifyJob `
    -ImmutableImage $immutableImage `
    -InstanceConnection $instanceConnection `
    -ExpectedPlainEnvironment ([ordered]@{
        DB_NAME = $database
        DB_USER = $databaseUser
        INSTANCE_CONNECTION_NAME = $instanceConnection
        GOOGLE_CLOUD_PROJECT = $ProjectId
    }) `
    -ExpectedArguments $posterVerifyArguments `
    -DbSecretVersion $dbSecretVersion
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
    'RAG_RELEVANCE_POLICY_SHA256=5242afc5e5c91b74dd012b558ed5eb929f4acf78e98defe6d14bf4f7cce1a8c2',
    'RAG_POSTER_AUTHORITY_SHA256=ca99a5c04d8e61029f58e90cb3017730dc2b3511361834d7a0cf4860b54005e4',
    "RAG_IMAGE_DIGEST=$imageDigest",
    "DB_NAME=$database",
    "DB_USER=$databaseUser",
    "INSTANCE_CONNECTION_NAME=$instanceConnection",
    "RAG_GRAPH_ENABLED=$(if ($EnableGraphAtlas) { 'true' } else { 'false' })"
) -join ','
if ($EnableGraphAtlas) {
    $serviceEnvironment = (
        $serviceEnvironment,
        "RAG_GRAPH_PROJECTION_SHA256=$($graphProjection.ProjectionDigest)"
    ) -join ','
}
$candidateGraphMode = if ($EnableGraphAtlas) { 'enabled' } else { 'disabled' }
$candidateProjectionDigest = if ($EnableGraphAtlas) {
    [string]$graphProjection.ProjectionDigest
}
else { $null }
$candidateAssetDigest = if ($EnableGraphAtlas) { $packagedGraphAssetSha256 } else { $null }
$reusingCapturedCandidate = -not [string]::IsNullOrEmpty($capturedReusableCandidateRevision)

$script:DeploymentStage = 'candidate_deploy'
if ($reusingCapturedCandidate) {
    $candidateRevision = $capturedReusableCandidateRevision
}
else {
    $serviceDeployment = Invoke-GcloudObject -Arguments @(
        'run', 'deploy', $service,
        '--image', $immutableImage,
        "--region=$Region",
        "--service-account=$serviceAccount",
        '--set-cloudsql-instances', $instanceConnection,
        '--set-env-vars', $serviceEnvironment,
        '--set-secrets', "DB_PASSWORD=$dbSecret`:$dbSecretVersion,RAG_DEMO_ACCESS_KEY=$demoSecret`:$demoSecretVersion",
        '--no-invoker-iam-check',
        '--port=8080',
        '--cpu=1',
        '--memory=1Gi',
        '--concurrency=20',
        '--min-instances=0',
        '--max-instances=3',
        '--timeout=300s',
        '--no-traffic',
        '--tag', $graphCandidateTag,
        "--project=$ProjectId",
        '--quiet'
    )
    $deploymentObservation = Assert-ServiceObservation `
        -Description $serviceDeployment `
        -ExpectedUrl $priorServiceUrl
    $candidateRevision = Get-ServiceRevisionName `
        -Status $deploymentObservation.Status `
        -Name 'latestCreatedRevisionName'
}
if ($candidateRevision -ceq $priorRevision) {
    throw 'Cloud Run candidate revision is not distinct from captured stable traffic'
}
$script:ReceiptCandidateRevision = $candidateRevision

$candidateServiceDescription = Invoke-GcloudObject -Arguments @(
    'run', 'services', 'describe', $service,
    "--region=$Region",
    "--project=$ProjectId"
)
$candidateService = Assert-ServiceObservation `
    -Description $candidateServiceDescription `
    -ExpectedUrl $priorServiceUrl
$latestCreatedRevision = Get-ServiceRevisionName `
    -Status $candidateService.Status `
    -Name 'latestCreatedRevisionName'
$latestReadyRevision = Get-ServiceRevisionName `
    -Status $candidateService.Status `
    -Name 'latestReadyRevisionName'
$candidateTraffic = Get-ExactPinnedTrafficState `
    -Status $candidateService.Status `
    -ExpectedCandidateRevision $candidateRevision `
    -RequireCandidateTag
if (
    $latestCreatedRevision -cne $candidateRevision -or
    ($latestReadyRevision -cne $priorRevision -and $latestReadyRevision -cne $candidateRevision) -or
    $candidateTraffic.StableRevision -cne $priorRevision
) {
    throw 'Cloud Run candidate state changed the captured stable revision'
}
$candidateUrl = [string]$candidateTraffic.CandidateUrl
if (
    $reusingCapturedCandidate -and
    -not (Test-ExactString -Actual $candidateUrl -Expected $capturedReusableCandidateUrl)
) {
    throw 'Cloud Run reusable candidate tag URL changed'
}
$candidateRevisionDescription = Invoke-GcloudObject -Arguments @(
    'run', 'revisions', 'describe', $candidateRevision,
    "--region=$Region",
    "--project=$ProjectId"
)
Assert-CandidateRevision `
    -Description $candidateRevisionDescription `
    -Revision $candidateRevision `
    -ImmutableImage $immutableImage `
    -InstanceConnection $instanceConnection `
    -DbSecretVersion $dbSecretVersion `
    -DemoSecretVersion $demoSecretVersion
$candidateV2 = Get-CloudRunV2ServiceState `
    -ExpectedStableRevision $priorRevision `
    -ExpectedCandidateRevision $candidateRevision `
    -ExpectedLatestCreatedRevision $candidateRevision `
    -ExpectedLatestReadyRevisions @($priorRevision, $candidateRevision) `
    -ExpectedUrl $priorServiceUrl `
    -ExpectedCandidateUrl $candidateUrl `
    -RequireCandidateTag `
    -ExpectedEtag $(if ($reusingCapturedCandidate) { $capturedPriorV2.Etag } else { '' })
if (-not (Test-ExactString -Actual $candidateV2.CandidateUrl -Expected $candidateUrl)) {
    throw 'Cloud Run v1 and v2 candidate tag URLs disagree'
}

$script:DeploymentStage = 'candidate_smoke'
$candidateSmoke = Invoke-DeploymentSmoke -Role 'candidate' `
    -BaseUrl $candidateUrl `
    -Revision $candidateRevision `
    -ImageDigest $imageDigest `
    -GraphMode $candidateGraphMode `
    -ProjectionDigest $candidateProjectionDigest `
    -AssetDigest $candidateAssetDigest
$script:ReceiptCandidateSmokePassed = $true

# Re-resolve immutable ownership immediately before promotion.
$freshDbSecretVersion = Get-EnabledSecretVersion -Name $dbSecret
$freshDemoSecretVersion = Get-EnabledSecretVersion -Name $demoSecret
if (
    $freshDbSecretVersion -cne $dbSecretVersion -or
    $freshDemoSecretVersion -cne $demoSecretVersion
) {
    throw 'deployment secret versions changed before candidate promotion'
}
$freshCandidateRevisionDescription = Invoke-GcloudObject -Arguments @(
    'run', 'revisions', 'describe', $candidateRevision,
    "--region=$Region",
    "--project=$ProjectId"
)
Assert-CandidateRevision `
    -Description $freshCandidateRevisionDescription `
    -Revision $candidateRevision `
    -ImmutableImage $immutableImage `
    -InstanceConnection $instanceConnection `
    -DbSecretVersion $dbSecretVersion `
    -DemoSecretVersion $demoSecretVersion
$prePromotionV2 = Get-CloudRunV2ServiceState `
    -ExpectedStableRevision $priorRevision `
    -ExpectedCandidateRevision $candidateRevision `
    -ExpectedLatestCreatedRevision $candidateRevision `
    -ExpectedLatestReadyRevisions @($priorRevision, $candidateRevision) `
    -ExpectedUrl $priorServiceUrl `
    -ExpectedCandidateUrl $candidateUrl `
    -RequireCandidateTag `
    -ExpectedEtag $candidateV2.Etag

$promotedEtag = ''
$stableSmoke = $null
$script:DeploymentStage = 'candidate_promotion'
$promotionCas = Invoke-CloudRunV2TrafficCas `
        -ExpectedEtag $prePromotionV2.Etag `
        -Transition 'promote' `
        -StableRevision $candidateRevision `
        -CandidateRevision $candidateRevision `
        -PreserveCandidateTag `
        -ExpectedLatestCreatedRevision $candidateRevision `
        -ExpectedLatestReadyRevisions @($candidateRevision) `
        -ExpectedUrl $priorServiceUrl `
        -ExpectedCandidateUrl $candidateUrl
$promotedEtag = $promotionCas.Etag
$null = Get-CloudRunV2ServiceState `
        -ExpectedStableRevision $candidateRevision `
        -ExpectedCandidateRevision $candidateRevision `
        -ExpectedLatestCreatedRevision $candidateRevision `
        -ExpectedLatestReadyRevisions @($candidateRevision) `
        -ExpectedUrl $priorServiceUrl `
        -ExpectedCandidateUrl $candidateUrl `
        -RequireCandidateTag `
        -ExpectedEtag $promotedEtag
$postServiceDescription = Invoke-GcloudObject -Arguments @(
        'run', 'services', 'describe', $service,
        "--region=$Region",
        "--project=$ProjectId"
    )
$postService = Assert-ServiceObservation `
        -Description $postServiceDescription `
        -ExpectedUrl $priorServiceUrl
$postTraffic = Get-ExactPinnedTrafficState `
        -Status $postService.Status `
        -ExpectedCandidateRevision $candidateRevision `
        -RequireCandidateTag
if (
        $postTraffic.StableRevision -cne $candidateRevision -or
        -not (Test-ExactString -Actual $postTraffic.CandidateUrl -Expected $candidateUrl)
) {
    throw 'Cloud Run promoted v1 traffic is outside the owned candidate state'
}
$script:ReceiptPromotionCompleted = $true
$script:DeploymentStage = 'stable_smoke'
try {
    $stableSmoke = Invoke-DeploymentSmoke -Role 'stable' `
        -BaseUrl $priorServiceUrl `
        -Revision $candidateRevision `
        -ImageDigest $imageDigest `
        -GraphMode $candidateGraphMode `
        -ProjectionDigest $candidateProjectionDigest `
        -AssetDigest $candidateAssetDigest
    $script:ReceiptStableSmokePassed = $true
}
catch {
    $script:DeploymentStage = 'owned_rollback'
    try {
        $ownedPromotion = Get-CloudRunV2ServiceState `
            -ExpectedStableRevision $candidateRevision `
            -ExpectedCandidateRevision $candidateRevision `
            -ExpectedLatestCreatedRevision $candidateRevision `
            -ExpectedLatestReadyRevisions @($candidateRevision) `
            -ExpectedUrl $priorServiceUrl `
            -ExpectedCandidateUrl $candidateUrl `
            -RequireCandidateTag `
            -ExpectedEtag $promotedEtag
    }
    catch {
        $script:ReceiptRollbackStatus = 'skipped_ownership_drift'
        throw 'owned rollback was skipped because service ownership drifted'
    }
    $script:ReceiptRollbackStatus = 'attempted'
    # Exactly one rollback CAS is allowed and it always targets the captured prior revision.
    $rollbackCas = Invoke-CloudRunV2TrafficCas `
        -ExpectedEtag $ownedPromotion.Etag `
        -Transition 'rollback' `
        -StableRevision $priorRevision `
        -CandidateRevision $candidateRevision `
        -PreserveCandidateTag `
        -ExpectedLatestCreatedRevision $candidateRevision `
        -ExpectedLatestReadyRevisions @($priorRevision, $candidateRevision) `
        -ExpectedUrl $priorServiceUrl `
        -ExpectedCandidateUrl $candidateUrl
    $script:DeploymentStage = 'rollback_smoke'
    $rollbackSmoke = Invoke-DeploymentSmoke -Role 'rollback' `
        -BaseUrl $priorServiceUrl `
        -Revision $priorSmokeOracle.Revision `
        -ImageDigest $priorSmokeOracle.ImageDigest `
        -GraphMode $priorSmokeOracle.GraphMode `
        -ProjectionDigest $priorSmokeOracle.ProjectionDigest `
        -AssetDigest $priorSmokeOracle.AssetDigest
    $script:ReceiptRollbackStatus = 'verified'
    $script:DeploymentStage = 'rollback_tag_cleanup'
    $rollbackOwned = Get-CloudRunV2ServiceState `
        -ExpectedStableRevision $priorRevision `
        -ExpectedCandidateRevision $candidateRevision `
        -ExpectedLatestCreatedRevision $candidateRevision `
        -ExpectedLatestReadyRevisions @($priorRevision, $candidateRevision) `
        -ExpectedUrl $priorServiceUrl `
        -ExpectedCandidateUrl $candidateUrl `
        -RequireCandidateTag `
        -ExpectedEtag $rollbackCas.Etag
    $rollbackCleanup = Invoke-CloudRunV2TrafficCas `
        -ExpectedEtag $rollbackOwned.Etag `
        -Transition 'rollback_cleanup' `
        -StableRevision $priorRevision `
        -CandidateRevision $candidateRevision `
        -ExpectedLatestCreatedRevision $candidateRevision `
        -ExpectedLatestReadyRevisions @($priorRevision, $candidateRevision) `
        -ExpectedUrl $priorServiceUrl
    $null = Get-CloudRunV2ServiceState `
        -ExpectedStableRevision $priorRevision `
        -ExpectedLatestCreatedRevision $candidateRevision `
        -ExpectedLatestReadyRevisions @($priorRevision, $candidateRevision) `
        -ExpectedUrl $priorServiceUrl `
        -ExpectedEtag $rollbackCleanup.Etag
    $rollbackCleanupServiceDescription = Invoke-GcloudObject -Arguments @(
        'run', 'services', 'describe', $service,
        "--region=$Region",
        "--project=$ProjectId"
    )
    $rollbackCleanupService = Assert-ServiceObservation `
        -Description $rollbackCleanupServiceDescription `
        -ExpectedUrl $priorServiceUrl
    $rollbackCleanupTraffic = Get-ExactPinnedTrafficState `
        -Status $rollbackCleanupService.Status
    if ($rollbackCleanupTraffic.StableRevision -cne $priorRevision) {
        throw 'Cloud Run rollback cleanup v1 state is not the captured prior revision'
    }
    $script:ReceiptRollbackStatus = 'verified_and_tag_removed'
    $script:ReceiptTagCleanupCompleted = $true
    $script:DeploymentStage = 'stable_smoke_failed_rolled_back'
    throw 'stable candidate verification failed and the prior revision was restored'
}

# This cleanup is intentionally outside the rollback catch. The candidate is
# already healthy on the stable URL, so a tag-cleanup failure must not roll it back.
$script:DeploymentStage = 'candidate_tag_cleanup'
$cleanupOwned = Get-CloudRunV2ServiceState `
    -ExpectedStableRevision $candidateRevision `
    -ExpectedCandidateRevision $candidateRevision `
    -ExpectedLatestCreatedRevision $candidateRevision `
    -ExpectedLatestReadyRevisions @($candidateRevision) `
    -ExpectedUrl $priorServiceUrl `
    -ExpectedCandidateUrl $candidateUrl `
    -RequireCandidateTag `
    -ExpectedEtag $promotedEtag
$cleanupCas = Invoke-CloudRunV2TrafficCas `
    -ExpectedEtag $cleanupOwned.Etag `
    -Transition 'cleanup' `
    -StableRevision $candidateRevision `
    -CandidateRevision $candidateRevision `
    -ExpectedLatestCreatedRevision $candidateRevision `
    -ExpectedLatestReadyRevisions @($candidateRevision) `
    -ExpectedUrl $priorServiceUrl
$null = Get-CloudRunV2ServiceState `
    -ExpectedStableRevision $candidateRevision `
    -ExpectedLatestCreatedRevision $candidateRevision `
    -ExpectedLatestReadyRevisions @($candidateRevision) `
    -ExpectedUrl $priorServiceUrl `
    -ExpectedEtag $cleanupCas.Etag
$cleanupServiceDescription = Invoke-GcloudObject -Arguments @(
    'run', 'services', 'describe', $service,
    "--region=$Region",
    "--project=$ProjectId"
)
$cleanupService = Assert-ServiceObservation `
    -Description $cleanupServiceDescription `
    -ExpectedUrl $priorServiceUrl
$cleanupTraffic = Get-ExactPinnedTrafficState -Status $cleanupService.Status
if ($cleanupTraffic.StableRevision -cne $candidateRevision) {
    throw 'Cloud Run cleanup v1 state is not the exact healthy candidate revision'
}
$script:ReceiptTagCleanupCompleted = $true

$graphReceipt = if ($EnableGraphAtlas) {
    [ordered]@{
        enabled = $true
        local_verification = [ordered]@{
            projection_id = $graphProjectionId
            projection_digest = $graphProjection.ProjectionDigest
            entity_count = [long]$graphVerification.entity_count
            alias_count = [long]$graphVerification.alias_count
            edge_count = [long]$graphVerification.edge_count
        }
        manifest_file_sha256 = $graphProjection.ManifestSha256
        objects = @($graphObjectIdentities | ForEach-Object {
            [ordered]@{
                object_name = $_.ObjectName
                generation = $_.Generation
                sha256 = $_.Sha256
                md5 = $_.Md5
                size = $_.Size
                content_type = $_.ContentType
                cache_control = $_.CacheControl
            }
        })
        activation = [ordered]@{
            execution = $graphExecutionId
            runtime_summary = $graphRuntimeSummary
        }
    }
}
else {
    [ordered]@{
        enabled = $false
        local_verification = $null
        manifest_file_sha256 = $null
        objects = @()
        activation = $null
    }
}
$script:DeploymentStage = 'completed'
$operatorAccessCode = $null
[ordered]@{
    schema_version = 'rag-demo-deployment-result/v2'
    status = 'succeeded'
    project_id = $ProjectId
    region = $Region
    release_id = $releaseId
    prior_revision = $priorRevision
    prior_smoke = [ordered]@{
        passed = $priorSmoke.Passed
        revision = $priorRevision
        graph_mode = $priorSmoke.GraphMode
    }
    revision = $candidateRevision
    image_digest = $imageDigest
    job_execution = $executionId
    poster_verify_execution = $posterVerifyExecutionId
    bundle_sha256 = $bundleSha
    manifest_sha256 = $manifestSha
    poster_object_count = 4545
    graph_atlas = $graphReceipt
    candidate_smoke = [ordered]@{ passed = $candidateSmoke.Passed; revision = $candidateRevision }
    promotion = [ordered]@{ completed = $true; revision = $candidateRevision }
    stable_smoke = [ordered]@{ passed = $stableSmoke.Passed; revision = $candidateRevision }
    tag_cleanup = [ordered]@{ completed = $true; tag = $graphCandidateTag }
    rollback = [ordered]@{ status = $script:ReceiptRollbackStatus }
} | ConvertTo-Json -Depth 10 -Compress
