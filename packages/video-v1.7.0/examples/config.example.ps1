$examplePackageRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$exampleDraftRoot = Join-Path $examplePackageRoot 'work/quickstart/drafts'

$env:JY_SKILL_ROOT = Join-Path $examplePackageRoot 'jianying-editor'
$env:JY_CONFIG_SOURCE = $PSCommandPath
$env:JY_DRAFT_ROOT = $exampleDraftRoot
$env:JY_DRAFTS_ROOT = $exampleDraftRoot
$env:JY_PROJECTS_ROOT = $exampleDraftRoot
# Optional background-only writer. Omit for the default headless backend.
# $env:JY_BACKGROUND_DRAFTS_ONLY = '1'
# Use the scheduled account's authenticated native Codex CLI for independent review.
# Only for explicitly categorized paper or hygiene orders. General retains provider QC.
$env:JY_CATALOG_QC_REVIEWER = 'agent'
$env:JY_QC_AGENT_TIMEOUT_S = '1200'
# Source diagnosis and explicit legacy review only. Supply credentials privately.
$env:JY_VISION_TRANSPORT = 'qwen'
$env:JY_QWEN_MODEL = 'qwen3.8-flash'

$env:JY_TASK_WORKERS = '9'
$env:JY_DELIVERY_WORKERS = '1'
$env:JY_BUILD_TIMEOUT_S = '7200'
$env:JY_TASK_BUDGET_S = '14400'
