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
$service = 'hk-movie-rag-demo'
$manifestObject = "rag/$releaseId/rag_release_manifest.json"
$bundleObject = "rag/$releaseId/rag_bundle.jsonl"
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
        image_template = "$Region-docker.pkg.dev/$ProjectId/$repository/demo:<git-sha-12>"
        cloud_run_job = $job
        cloud_run_service = $service
        service_iam = 'public_invoker_with_app_access_gate'
        gcs_publication = $false
        steps = @(
            'verify_source_release',
            'build_and_verify_bundle',
            'validate_exact_poster_allowlist',
            'upload_private_release',
            'build_image',
            'deploy_ingest_job',
            'execute_and_wait_ingest_job',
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

function New-GcloudStartInfo {
    param([Parameter(Mandatory = $true)][string[]]$Arguments)
    $startInfo = [System.Diagnostics.ProcessStartInfo]::new()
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
        return ($result.Output | ConvertFrom-Json)
    }
    if ($result.ErrorOutput -match '(?i)(\b404\b|not[ -]?found)') {
        return $null
    }
    throw "gcloud object lookup failed without exposing command output (exit $($result.ExitCode))"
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
    $metadataNames = @($description.metadata.PSObject.Properties.Name | Sort-Object)
    if (
        $description.metadata.sha256 -ne $Sha256 -or
        $metadataNames.Count -ne 1 -or
        $metadataNames[0] -ne 'sha256' -or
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
$gitSha = (Invoke-Local -Executable 'git' -Arguments @(
    'rev-parse', '--short=12', 'HEAD'
) -WorkingDirectory $repoRoot).Trim()
if ($gitSha -notmatch '^[0-9a-f]{12}$') {
    throw 'git did not return a 12-character commit identity'
}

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

$image = "$Region-docker.pkg.dev/$ProjectId/$repository/demo:$gitSha"
$null = Invoke-Gcloud -Arguments @(
    'builds', 'submit', $repoRoot,
    "--tag=$image",
    "--project=$ProjectId",
    '--quiet'
)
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
    "--image=$image",
    "--region=$Region",
    "--service-account=$serviceAccount",
    "--set-cloudsql-instances=$instanceConnection",
    "--set-env-vars=$jobEnvironment",
    "--set-secrets=DB_PASSWORD=$dbSecret`:latest",
    '--command=hk-movie-rag',
    "--args=ingest-rag-bundle,$manifestUri",
    '--tasks=1',
    '--max-retries=1',
    '--task-timeout=86400s',
    '--cpu=2',
    '--memory=2Gi',
    "--project=$ProjectId",
    '--quiet'
)
$execution = Invoke-GcloudJson -Arguments @(
    'run', 'jobs', 'execute', $job,
    "--region=$Region",
    '--wait',
    "--project=$ProjectId",
    '--quiet'
)
$executionName = $execution.metadata.name
if ([string]::IsNullOrWhiteSpace($executionName)) {
    throw 'Cloud Run Job completed without an execution identity'
}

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
$null = Invoke-Gcloud -Arguments @(
    'run', 'deploy', $service,
    "--image=$image",
    "--region=$Region",
    "--service-account=$serviceAccount",
    "--set-cloudsql-instances=$instanceConnection",
    "--set-env-vars=$serviceEnvironment",
    "--set-secrets=DB_PASSWORD=$dbSecret`:latest,RAG_DEMO_ACCESS_KEY=$demoSecret`:latest",
    '--allow-unauthenticated',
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
$serviceDescription = Invoke-GcloudJson -Arguments @(
    'run', 'services', 'describe', $service,
    "--region=$Region",
    "--project=$ProjectId"
)
$serviceUrl = $serviceDescription.status.url
$revision = $serviceDescription.status.latestReadyRevisionName
if ($serviceUrl -notmatch '^https://.+\.run\.app$' -or [string]::IsNullOrWhiteSpace($revision)) {
    throw 'Cloud Run service did not become ready with a usable HTTPS URL'
}

[ordered]@{
    schema_version = 'rag-demo-deployment-result/v1'
    project_id = $ProjectId
    region = $Region
    release_id = $releaseId
    service_url = $serviceUrl
    revision = $revision
    image = $image
    image_digest = $imageDigest
    job_execution = $executionName
    bundle_sha256 = $bundleSha
    manifest_sha256 = $manifestSha
    poster_object_count = 4545
    access_code = '[SECRET_MANAGER:hk-rag-demo-key]'
} | ConvertTo-Json -Depth 5 -Compress
