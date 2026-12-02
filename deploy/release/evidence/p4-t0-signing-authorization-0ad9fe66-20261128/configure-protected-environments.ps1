<#
Default: public read-only preflight and a proposed API plan. -Apply configures only
Environment reviewer/self-review/custom-branch controls. It never accesses keys,
dispatches workflows, creates tags or deploys. GitHub admin-bypass remains an
explicit manual gate: this helper does not send an unsupported API parameter.
Exit 0 = dry-run plan only; 2 = API controls applied, manual gate still pending;
3 = blocked/error. Even a successful API application does not authorize dispatch.
GhInvoker is an optional offline-test seam returning { ExitCode; Output }.
#>
[CmdletBinding()]
param(
    [switch]$Apply,
    [scriptblock]$GhInvoker
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$repo = 'nobita6986/new-crm'
$expectedLogin = 'nobita6986'
$expectedUserId = 244050686
$branch = 'codex/worker-care-marketing'
$expectedSha = '9e214407d334b1c40efe0971068f5eaf2e0a894f'
$apiRoot = "repos/$repo"
$failureStatus = 'BLOCKED_PREFLIGHT'
$publicContext = [ordered]@{ mode = $(if ($Apply) { 'Apply' } else { 'DryRun' }); mutations_attempted = 0 }

function Invoke-PublicApi {
    param([string]$Method, [string]$Path, [object]$Body = $null)
    $ghArgs = @('api', '--method', $Method, $Path,
        '--header', 'Accept: application/vnd.github+json',
        '--header', 'X-GitHub-Api-Version: 2022-11-28')
    $inputJson = ''
    if ($null -ne $Body) {
        $inputJson = ConvertTo-Json -InputObject $Body -Depth 12 -Compress
        $ghArgs += @('--input', '-')
    }
    if ($null -ne $GhInvoker) {
        $result = & $GhInvoker -Arguments $ghArgs -InputJson $inputJson
        $exitCode = [int]$result.ExitCode
        $output = [string]$result.Output
    } else {
        $priorPreference = $ErrorActionPreference
        try {
            $ErrorActionPreference = 'Continue'
            $lines = if ($inputJson) { $inputJson | & gh @ghArgs 2>&1 } else { & gh @ghArgs 2>&1 }
            $exitCode = $LASTEXITCODE
            $output = ($lines | ForEach-Object { [string]$_ }) -join "`n"
        } finally { $ErrorActionPreference = $priorPreference }
    }
    if ($exitCode -ne 0) { throw "GitHub $Method $Path failed (exit $exitCode): $output" }
    if ([string]::IsNullOrWhiteSpace($output)) { return $null }
    return ConvertFrom-Json -InputObject $output
}

function Assert-ExactRef {
    $ref = Invoke-PublicApi GET "$apiRoot/git/ref/heads/$branch"
    if ($ref.object.type -ne 'commit' -or $ref.object.sha -cne $expectedSha) {
        throw "Exact-source gate failed: refs/heads/$branch must remain $expectedSha."
    }
}

function Assert-EnvironmentControls {
    param([object]$Environment, [object[]]$Policies)
    $reviewRules = @($Environment.protection_rules | Where-Object { $_.type -eq 'required_reviewers' })
    if ($reviewRules.Count -ne 1 -or -not $reviewRules[0].prevent_self_review) {
        throw 'Required reviewer/self-review verification failed.'
    }
    $reviewers = @($reviewRules[0].reviewers)
    if ($reviewers.Count -ne 1 -or $reviewers[0].type -ne 'User' -or
        $reviewers[0].reviewer.id -ne $expectedUserId -or
        $reviewers[0].reviewer.login -ine $expectedLogin) {
        throw 'Environment must have exactly the appointed reviewer user ID/login.'
    }
    if ($null -eq $Environment.deployment_branch_policy -or
        $Environment.deployment_branch_policy.protected_branches -or
        -not $Environment.deployment_branch_policy.custom_branch_policies) {
        throw 'Custom exact-branch policy verification failed; All branches is prohibited.'
    }
    if ($Policies.Count -ne 1 -or $Policies[0].name -cne $branch -or $Policies[0].type -ne 'branch') {
        throw 'Expected exactly one deployment policy for the appointed branch, with type=branch.'
    }
}

try {
    $actor = Invoke-PublicApi GET 'user'
    $repository = Invoke-PublicApi GET $apiRoot
    $publicContext.actor = [ordered]@{ login = $actor.login; id = $actor.id; repository_admin = $repository.permissions.admin }
    if ($actor.login -ine $expectedLogin -or $actor.id -ne $expectedUserId -or -not $repository.permissions.admin) {
        $failureStatus = 'BLOCKED_ADMIN_REQUIRED'
        throw 'Authenticate the appointed administrator nobita6986 (244050686) with repository admin permission; no mutation was attempted.'
    }
    $reviewer = Invoke-PublicApi GET "users/$expectedLogin"
    if ($reviewer.id -ne $expectedUserId -or $reviewer.login -ine $expectedLogin -or $reviewer.type -ne 'User') {
        throw 'Reviewer identity does not match the appointed GitHub User.'
    }
    Assert-ExactRef
    $inventory = Invoke-PublicApi GET "$apiRoot/environments?per_page=100"
    if ($inventory.total_count -gt 100) { throw 'Environment inventory exceeds one page; inspect explicitly before applying.' }
    $operations = @()
    $snapshots = @()
    foreach ($name in @('registry-build', 'registry-verify')) {
        $existing = $null
        $policies = @()
        $waitTimer = 0
        if (@($inventory.environments | Where-Object { $_.name -ceq $name }).Count -gt 0) {
            $existing = Invoke-PublicApi GET "$apiRoot/environments/$name"
            $unknownRules = @($existing.protection_rules | Where-Object { $_.type -notin @('required_reviewers', 'wait_timer', 'branch_policy') })
            if ($unknownRules.Count -gt 0) { throw "Existing $name has additional protection rules; preserve and review them before applying." }
            $currentReviewers = @($existing.protection_rules | Where-Object { $_.type -eq 'required_reviewers' })
            if ($currentReviewers.Count -gt 0) {
                $otherReviewers = @($currentReviewers[0].reviewers | Where-Object { $_.type -ne 'User' -or $_.reviewer.id -ne $expectedUserId })
                if ($otherReviewers.Count -gt 0) { throw "Existing $name has different reviewers; explicit reconciliation is required before applying." }
            }
            $timers = @($existing.protection_rules | Where-Object { $_.type -eq 'wait_timer' })
            if ($timers.Count -gt 0) { $waitTimer = $timers[0].wait_timer }
            if ($null -ne $existing.deployment_branch_policy -and $existing.deployment_branch_policy.custom_branch_policies) {
                $policyResponse = Invoke-PublicApi GET "$apiRoot/environments/$name/deployment-branch-policies?per_page=100"
                if ($policyResponse.total_count -gt 100) { throw "Existing $name has too many branch policies; inspect explicitly." }
                $policies = @($policyResponse.branch_policies)
                $otherPolicies = @($policies | Where-Object { $_.name -cne $branch -or $_.type -ne 'branch' })
                if ($otherPolicies.Count -gt 0 -or $policies.Count -gt 1) {
                    throw "Existing $name permits other branches/tags; helper will not delete or broaden policies silently."
                }
            }
        }
        $snapshots += [ordered]@{ name = $name; existing_environment = $existing; existing_branch_policies = $policies }
        $operations += [ordered]@{
            method = 'PUT'; path = "$apiRoot/environments/$name"
            body = [ordered]@{
                wait_timer = $waitTimer
                reviewers = @([ordered]@{ type = 'User'; id = $expectedUserId })
                prevent_self_review = $true
                deployment_branch_policy = [ordered]@{ protected_branches = $false; custom_branch_policies = $true }
            }
        }
        if ($policies.Count -eq 0) {
            $operations += [ordered]@{
                method = 'POST'; path = "$apiRoot/environments/$name/deployment-branch-policies"
                body = [ordered]@{ name = $branch; type = 'branch' }
            }
        }
    }
    $publicContext.exact_source_sha = $expectedSha
    $publicContext.snapshots = $snapshots
    $publicContext.proposed_operations = $operations
    $publicContext.manual_gate = 'ADMIN_BYPASS_MUST_BE_DISABLED_AND_INDEPENDENTLY_VERIFIED_IN_SUPPORTED_UI_OR_API_BEFORE_KEY_LOADING_OR_DISPATCH'
    $publicContext.human_acceptance = 'NOT_ASSERTED'
    $publicContext.secret_material_accessed = $false
    $publicContext.workflow_dispatched = $false
    if (-not $Apply) {
        $publicContext.status = 'DRY_RUN_PLAN_ONLY_MANUAL_GATE_PENDING'
        $publicContext | ConvertTo-Json -Depth 18
        exit 0
    }
    foreach ($operation in $operations) {
        Assert-ExactRef
        $publicContext.mutations_attempted++
        $null = Invoke-PublicApi $operation.method $operation.path $operation.body
    }
    foreach ($name in @('registry-build', 'registry-verify')) {
        $environment = Invoke-PublicApi GET "$apiRoot/environments/$name"
        $branchPolicies = Invoke-PublicApi GET "$apiRoot/environments/$name/deployment-branch-policies?per_page=100"
        if ($branchPolicies.total_count -ne 1) { throw "Post-application $name branch policy count is not exactly one." }
        Assert-EnvironmentControls $environment @($branchPolicies.branch_policies)
    }
    $publicContext.status = 'API_CONTROLS_APPLIED_MANUAL_ADMIN_BYPASS_VERIFICATION_REQUIRED'
    $publicContext | ConvertTo-Json -Depth 18
    exit 2
} catch {
    $publicContext.status = $failureStatus
    $publicContext.error = $_.Exception.Message
    $publicContext.key_loading_and_dispatch_allowed = $false
    $publicContext | ConvertTo-Json -Depth 18
    exit 3
}
