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
    if (-not [string]::IsNullOrEmpty($TestCloudRunV2Origin)) {
        throw 'Cloud Run v2 endpoint overrides are unavailable in plan mode'
    }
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

function Assert-CloudRunV2Traffic {
    param(
        [AllowNull()][object]$Traffic,
        [Parameter(Mandatory = $true)][string]$ExpectedRevision,
        [AllowEmptyString()][string]$ExpectedUrl = '',
        [Parameter(Mandatory = $true)][string]$Context
    )
    if ($Traffic -isnot [System.Array] -or $Traffic.Count -ne 1) {
        throw "$Context is not one exact JSON traffic array"
    }
    $entry = $Traffic[0]
    if (
        $entry -isnot [pscustomobject] -or
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $entry -Name 'type') `
            -Expected 'TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION') -or
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $entry -Name 'revision') `
            -Expected $ExpectedRevision) -or
        (Get-ObjectProperty -Object $entry -Name 'percent') -isnot [long] -or
        (Get-ObjectProperty -Object $entry -Name 'percent') -ne 100
    ) {
        throw "$Context is not one exact pinned numeric 100-percent revision"
    }
    if (
        (Test-ObjectProperty -Object $entry -Name 'tag') -and
        $null -ne (Get-ObjectProperty -Object $entry -Name 'tag')
    ) {
        throw "$Context contains a traffic tag"
    }
    if (
        -not [string]::IsNullOrEmpty($ExpectedUrl) -and
        (Test-ObjectProperty -Object $entry -Name 'uri') -and
        -not (Test-ExactString `
            -Actual (Get-ObjectProperty -Object $entry -Name 'uri') `
            -Expected $ExpectedUrl)
    ) {
        throw "$Context does not match the exact stable service URL"
    }
}

function Assert-CloudRunV2ServiceState {
    param(
        [Parameter(Mandatory = $true)][pscustomobject]$Description,
        [Parameter(Mandatory = $true)][string]$ExpectedTrafficRevision,
        [Parameter(Mandatory = $true)][string]$ExpectedLatestCreatedRevision,
        [Parameter(Mandatory = $true)][string[]]$ExpectedLatestReadyRevisions,
        [Parameter(Mandatory = $true)][string]$ExpectedUrl,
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
    Assert-CloudRunV2Traffic `
        -Traffic (Get-ObjectProperty -Object $Description -Name 'traffic') `
        -ExpectedRevision $ExpectedTrafficRevision `
        -Context 'Cloud Run v2 desired traffic'
    Assert-CloudRunV2Traffic `
        -Traffic (Get-ObjectProperty -Object $Description -Name 'trafficStatuses') `
        -ExpectedRevision $ExpectedTrafficRevision `
        -ExpectedUrl $ExpectedUrl `
        -Context 'Cloud Run v2 observed traffic'
    return [pscustomobject]@{
        Etag = [string]$etag
        Generation = [string]$generation
    }
}

function Get-CloudRunV2ServiceState {
    param(
        [Parameter(Mandatory = $true)][string]$ExpectedTrafficRevision,
        [Parameter(Mandatory = $true)][string]$ExpectedLatestCreatedRevision,
        [Parameter(Mandatory = $true)][string[]]$ExpectedLatestReadyRevisions,
        [Parameter(Mandatory = $true)][string]$ExpectedUrl,
        [AllowEmptyString()][string]$ExpectedEtag = ''
    )
    $description = Invoke-CloudRunV2Request `
        -Method 'GET' `
        -PathAndQuery "/v2/projects/$ProjectId/locations/$Region/services/$service"
    return Assert-CloudRunV2ServiceState `
        -Description $description `
        -ExpectedTrafficRevision $ExpectedTrafficRevision `
        -ExpectedLatestCreatedRevision $ExpectedLatestCreatedRevision `
        -ExpectedLatestReadyRevisions $ExpectedLatestReadyRevisions `
        -ExpectedUrl $ExpectedUrl `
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
        [Parameter(Mandatory = $true)][string]$TargetRevision,
        [Parameter(Mandatory = $true)][string]$ExpectedLatestCreatedRevision,
        [Parameter(Mandatory = $true)][string[]]$ExpectedLatestReadyRevisions,
        [Parameter(Mandatory = $true)][string]$ExpectedUrl
    )
    $revisionPattern = '^' + [regex]::Escape($service) + '-[0-9]{5}-[a-z0-9][a-z0-9-]*$'
    if (
        [string]::IsNullOrWhiteSpace($ExpectedEtag) -or
        $TargetRevision -cnotmatch $revisionPattern
    ) {
        throw 'Cloud Run v2 traffic CAS input is outside the exact service scope'
    }
    $serviceName = "projects/$ProjectId/locations/$Region/services/$service"
    $body = [ordered]@{
        name = $serviceName
        etag = $ExpectedEtag
        traffic = @(
            [ordered]@{
                type = 'TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION'
                revision = $TargetRevision
                percent = 100
            }
        )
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
        -ExpectedTrafficRevision $TargetRevision `
        -ExpectedLatestCreatedRevision $ExpectedLatestCreatedRevision `
        -ExpectedLatestReadyRevisions $ExpectedLatestReadyRevisions `
        -ExpectedUrl $ExpectedUrl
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

function Get-ExactPinnedTrafficRevision {
    param([Parameter(Mandatory = $true)][pscustomobject]$Status)
    $traffic = Get-ObjectProperty -Object $Status -Name 'traffic'
    if ($traffic -isnot [System.Array]) {
        throw 'Cloud Run service traffic is not an exact JSON array'
    }
    if ($traffic.Count -ne 1 -or $traffic[0] -isnot [pscustomobject]) {
        throw 'Cloud Run service traffic is not one exact pinned revision'
    }
    $entry = $traffic[0]
    $revision = Get-ObjectProperty -Object $entry -Name 'revisionName'
    $percent = Get-ObjectProperty -Object $entry -Name 'percent'
    $tag = Get-ObjectProperty -Object $entry -Name 'tag'
    if (
        $revision -isnot [string] -or
        $percent -isnot [long] -or
        $percent -ne 100 -or
        $null -ne $tag
    ) {
        throw 'Cloud Run service traffic is not one exact untagged numeric 100-percent revision'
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
    $pattern = '^' + [regex]::Escape($service) + '-[0-9]{5}-[a-z0-9][a-z0-9-]*$'
    if ($revision -cnotmatch $pattern) {
        throw 'Cloud Run service traffic revision is outside the exact service scope'
    }
    return $revision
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

# Capture a restorable, non-floating production state before any cloud mutation.
$priorServiceDescription = Invoke-GcloudObject -Arguments @(
    'run', 'services', 'describe', $service,
    "--region=$Region",
    "--project=$ProjectId"
)
$priorService = Assert-ServiceObservation -Description $priorServiceDescription
$priorServiceUrl = $priorService.Url
$priorRevision = Get-ExactPinnedTrafficRevision -Status $priorService.Status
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
$capturedReusableCandidateV2 = $null
if ($priorLatestCreatedRevision -cne $priorRevision) {
    # A rerun may encounter the same verified no-traffic candidate. Capture its
    # v2 etag before any mutation so reuse cannot hide a concurrent owner.
    $capturedReusableCandidateV2 = Get-CloudRunV2ServiceState `
        -ExpectedTrafficRevision $priorRevision `
        -ExpectedLatestCreatedRevision $priorLatestCreatedRevision `
        -ExpectedLatestReadyRevisions @(
            $priorRevision,
            $priorLatestCreatedRevision
        ) `
        -ExpectedUrl $priorServiceUrl
}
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
    '--set-secrets', "DB_PASSWORD=$dbSecret`:$dbSecretVersion",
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
    '--set-secrets', "DB_PASSWORD=$dbSecret`:$dbSecretVersion",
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
    'RAG_RELEVANCE_POLICY_SHA256=5242afc5e5c91b74dd012b558ed5eb929f4acf78e98defe6d14bf4f7cce1a8c2',
    'RAG_POSTER_AUTHORITY_SHA256=ca99a5c04d8e61029f58e90cb3017730dc2b3511361834d7a0cf4860b54005e4',
    "RAG_IMAGE_DIGEST=$imageDigest",
    "DB_NAME=$database",
    "DB_USER=$databaseUser",
    "INSTANCE_CONNECTION_NAME=$instanceConnection"
) -join ','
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
    "--project=$ProjectId",
    '--quiet'
)
$deploymentObservation = Assert-ServiceObservation `
    -Description $serviceDeployment `
    -ExpectedUrl $priorServiceUrl
$candidateRevision = Get-ServiceRevisionName `
    -Status $deploymentObservation.Status `
    -Name 'latestCreatedRevisionName'
if ($candidateRevision -ceq $priorRevision) {
    throw 'Cloud Run deploy did not produce a distinct no-traffic candidate revision'
}
$reusingCapturedCandidate = $candidateRevision -ceq $priorLatestCreatedRevision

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
if (
    $latestCreatedRevision -cne $candidateRevision -or
    (
        $latestReadyRevision -cne $priorRevision -and
        $latestReadyRevision -cne $candidateRevision
    )
) {
    throw 'Cloud Run candidate service contains an unexpected created or ready revision'
}
$unchangedPriorRevision = Get-ExactPinnedTrafficRevision -Status $candidateService.Status
if ($unchangedPriorRevision -cne $priorRevision) {
    throw 'Cloud Run no-traffic deploy changed the captured prior traffic'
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

# Re-resolve immediately before promotion so a disabled/replaced version cannot receive traffic.
$freshDbSecretVersion = Get-EnabledSecretVersion -Name $dbSecret
$freshDemoSecretVersion = Get-EnabledSecretVersion -Name $demoSecret
if (
    $freshDbSecretVersion -cne $dbSecretVersion -or
    $freshDemoSecretVersion -cne $demoSecretVersion
) {
    throw 'deployment secret versions changed before candidate promotion'
}

$promotionOwned = $false
$promotedEtag = ''
try {
    $expectedPrePromotionEtag = if ($reusingCapturedCandidate) {
        if ($null -eq $capturedReusableCandidateV2) {
            throw 'Cloud Run reusable candidate has no captured v2 ownership snapshot'
        }
        $capturedReusableCandidateV2.Etag
    }
    else {
        ''
    }
    $prePromotionV2 = Get-CloudRunV2ServiceState `
        -ExpectedTrafficRevision $priorRevision `
        -ExpectedLatestCreatedRevision $candidateRevision `
        -ExpectedLatestReadyRevisions @($priorRevision, $candidateRevision) `
        -ExpectedUrl $priorServiceUrl `
        -ExpectedEtag $expectedPrePromotionEtag
    $promotionCas = Invoke-CloudRunV2TrafficCas `
        -ExpectedEtag $prePromotionV2.Etag `
        -TargetRevision $candidateRevision `
        -ExpectedLatestCreatedRevision $candidateRevision `
        -ExpectedLatestReadyRevisions @($candidateRevision) `
        -ExpectedUrl $priorServiceUrl
    $promotedEtag = $promotionCas.Etag
    $null = Get-CloudRunV2ServiceState `
        -ExpectedTrafficRevision $candidateRevision `
        -ExpectedLatestCreatedRevision $candidateRevision `
        -ExpectedLatestReadyRevisions @($candidateRevision) `
        -ExpectedUrl $priorServiceUrl `
        -ExpectedEtag $promotedEtag
    $promotionOwned = $true

    $postServiceDescription = Invoke-GcloudObject -Arguments @(
        'run', 'services', 'describe', $service,
        "--region=$Region",
        "--project=$ProjectId"
    )
    $postService = Assert-ServiceObservation `
        -Description $postServiceDescription `
        -ExpectedUrl $priorServiceUrl
    $postCreatedRevision = Get-ServiceRevisionName `
        -Status $postService.Status `
        -Name 'latestCreatedRevisionName'
    $postReadyRevision = Get-ServiceRevisionName `
        -Status $postService.Status `
        -Name 'latestReadyRevisionName'
    $postTrafficRevision = Get-ExactPinnedTrafficRevision -Status $postService.Status
    if (
        $postCreatedRevision -cne $candidateRevision -or
        $postReadyRevision -cne $candidateRevision -or
        $postTrafficRevision -cne $candidateRevision
    ) {
        throw 'Cloud Run post-promotion state is not the exact candidate revision'
    }
    $postRevisionDescription = Invoke-GcloudObject -Arguments @(
        'run', 'revisions', 'describe', $candidateRevision,
        "--region=$Region",
        "--project=$ProjectId"
    )
    Assert-CandidateRevision `
        -Description $postRevisionDescription `
        -Revision $candidateRevision `
        -ImmutableImage $immutableImage `
        -InstanceConnection $instanceConnection `
        -DbSecretVersion $dbSecretVersion `
        -DemoSecretVersion $demoSecretVersion
    $null = Get-CloudRunV2ServiceState `
        -ExpectedTrafficRevision $candidateRevision `
        -ExpectedLatestCreatedRevision $candidateRevision `
        -ExpectedLatestReadyRevisions @($candidateRevision) `
        -ExpectedUrl $priorServiceUrl `
        -ExpectedEtag $promotedEtag
}
catch {
    $rollbackStatus = 'rollback_skipped_unowned'
    if ($promotionOwned) {
        $stillOwned = $false
        try {
            $null = Get-CloudRunV2ServiceState `
                -ExpectedTrafficRevision $candidateRevision `
                -ExpectedLatestCreatedRevision $candidateRevision `
                -ExpectedLatestReadyRevisions @($candidateRevision) `
                -ExpectedUrl $priorServiceUrl `
                -ExpectedEtag $promotedEtag
            $stillOwned = $true
        }
        catch {
            # Any state or etag drift belongs to another actor; never overwrite it.
        }
        if ($stillOwned) {
            $rollbackStatus = 'rollback_failed_or_unverified'
            try {
                # At most one conditional rollback attempt is allowed.
                $rollbackCas = Invoke-CloudRunV2TrafficCas `
                    -ExpectedEtag $promotedEtag `
                    -TargetRevision $priorRevision `
                    -ExpectedLatestCreatedRevision $candidateRevision `
                    -ExpectedLatestReadyRevisions @($priorRevision, $candidateRevision) `
                    -ExpectedUrl $priorServiceUrl
                $null = Get-CloudRunV2ServiceState `
                    -ExpectedTrafficRevision $priorRevision `
                    -ExpectedLatestCreatedRevision $candidateRevision `
                    -ExpectedLatestReadyRevisions @($priorRevision, $candidateRevision) `
                    -ExpectedUrl $priorServiceUrl `
                    -ExpectedEtag $rollbackCas.Etag
                $rollbackServiceDescription = Invoke-GcloudObject -Arguments @(
                    'run', 'services', 'describe', $service,
                    "--region=$Region",
                    "--project=$ProjectId"
                )
                $rollbackService = Assert-ServiceObservation `
                    -Description $rollbackServiceDescription `
                    -ExpectedUrl $priorServiceUrl
                $rollbackCreatedRevision = Get-ServiceRevisionName `
                    -Status $rollbackService.Status `
                    -Name 'latestCreatedRevisionName'
                $rollbackReadyRevision = Get-ServiceRevisionName `
                    -Status $rollbackService.Status `
                    -Name 'latestReadyRevisionName'
                $rollbackTrafficRevision = Get-ExactPinnedTrafficRevision `
                    -Status $rollbackService.Status
                if (
                    $rollbackCreatedRevision -cne $candidateRevision -or
                    (
                        $rollbackReadyRevision -cne $priorRevision -and
                        $rollbackReadyRevision -cne $candidateRevision
                    ) -or
                    $rollbackTrafficRevision -cne $priorRevision
                ) {
                    throw 'Cloud Run rollback state contains an unexpected revision'
                }
                $null = Get-CloudRunV2ServiceState `
                    -ExpectedTrafficRevision $priorRevision `
                    -ExpectedLatestCreatedRevision $candidateRevision `
                    -ExpectedLatestReadyRevisions @($priorRevision, $candidateRevision) `
                    -ExpectedUrl $priorServiceUrl `
                    -ExpectedEtag $rollbackCas.Etag
                $rollbackStatus = 'rollback_verified'
            }
            catch {
                # Never retry a conditional rollback or expose HTTP, etag, or credential data.
            }
        }
    }
    throw "Cloud Run candidate promotion or post-verification failed; $rollbackStatus"
}

$serviceUrl = $priorServiceUrl
$revision = $candidateRevision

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
