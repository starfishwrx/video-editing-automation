$ErrorActionPreference = 'Stop'
if (-not $env:CATALOG_BOT_HOST -or -not $env:CATALOG_BOT_CONFIG) { throw 'CATALOG_BOT_CONFIG_REQUIRED' }
if (-not (Test-Path -LiteralPath $env:CATALOG_BOT_CONFIG -PathType Leaf)) { throw 'PIPELINE_CONFIG_NOT_FOUND' }
$pinRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
. $env:CATALOG_BOT_CONFIG
$env:JY_SKILL_ROOT = Join-Path $pinRoot 'jianying-editor'
$env:JY_ORCHESTRATOR_ROOT = Join-Path $pinRoot 'doubao-jianying-orchestrator'
if (-not $env:JY_VISION_CACHE_DIR) { $env:JY_VISION_CACHE_DIR = Join-Path $env:CATALOG_BOT_HOST 'work/.cache' }
if (-not $env:JY_MATERIAL_EVIDENCE_DB) { $env:JY_MATERIAL_EVIDENCE_DB = Join-Path $env:JY_VISION_CACHE_DIR 'material_evidence.sqlite3' }
$env:JY_CATALOG_QC_REVIEWER = 'agent'
if ($env:CATALOG_BOT_STAGE -eq 'local') { $env:JY_SKIP_SHIP = '1' }
elseif ($env:CATALOG_BOT_STAGE -eq 'ship') { $env:JY_SKIP_SHIP = '0' }
else { throw 'CATALOG_BOT_STAGE_REQUIRED' }
