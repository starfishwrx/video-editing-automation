$examplePackageRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$exampleDraftRoot = Join-Path $examplePackageRoot 'work/quickstart/drafts'

$env:JY_SKILL_ROOT = Join-Path $examplePackageRoot 'jianying-editor'
$env:JY_CONFIG_SOURCE = $PSCommandPath
$env:JY_DRAFT_ROOT = $exampleDraftRoot
$env:JY_DRAFTS_ROOT = $exampleDraftRoot
$env:JY_PROJECTS_ROOT = $exampleDraftRoot
# Optional background-only writer. Omit for the default headless backend.
# $env:JY_BACKGROUND_DRAFTS_ONLY = '1'
# Independent review of the actual cuts. Supply the endpoint and key privately
# through JY_QWEN_BASE_URL and JY_QWEN_API_KEY in the host environment.
$env:JY_VISION_TRANSPORT = 'qwen'
$env:JY_QWEN_MODEL = 'qwen3.8-flash'

$env:JY_TASK_WORKERS = '9'
$env:JY_DELIVERY_WORKERS = '1'
$env:JY_BUILD_TIMEOUT_S = '7200'
$env:JY_TASK_BUDGET_S = '14400'
