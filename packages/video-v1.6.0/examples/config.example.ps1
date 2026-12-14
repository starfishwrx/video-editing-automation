$examplePackageRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$exampleDraftRoot = Join-Path $examplePackageRoot 'work/quickstart/drafts'

$env:JY_SKILL_ROOT = Join-Path $examplePackageRoot 'jianying-editor'
$env:JY_CONFIG_SOURCE = $PSCommandPath
$env:JY_DRAFT_ROOT = $exampleDraftRoot
$env:JY_DRAFTS_ROOT = $exampleDraftRoot
$env:JY_PROJECTS_ROOT = $exampleDraftRoot
# Optional background-only writer. Omit for the default headless backend.
# $env:JY_BACKGROUND_DRAFTS_ONLY = '1'
$env:JY_VISION_TRANSPORT = 'volc_glm'
$env:JY_VISION_MODEL = 'glm-5.3-flash'
$env:JY_VOLC_BASE_URL = 'https://ark.cn-beijing.volces.com/api/plan/v3'


$env:JY_TASK_WORKERS = '3'
$env:JY_BUILD_TIMEOUT_S = '7200'
$env:JY_TASK_BUDGET_S = '14400'
