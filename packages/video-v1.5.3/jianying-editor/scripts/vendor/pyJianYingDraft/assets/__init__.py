from pathlib import Path

ASSETS_DIR = Path(__file__).parent

ASSET_FILES = {
    'DRAFT_INFO_TEMPLATE': 'draft_info_template.json',
    'DRAFT_META_TEMPLATE': 'draft_meta_info.json',
    'DRAFT_SETTINGS_TEMPLATE': 'draft_settings_template',
    'KEY_VALUE_TEMPLATE': 'key_value_template.json',
}

def get_asset_path(asset_name: str) -> Path:
    if asset_name not in ASSET_FILES:
        raise KeyError(f"Asset '{asset_name}' not found. Available assets: {list(ASSET_FILES.keys())}")

    file_path = ASSETS_DIR / ASSET_FILES[asset_name]

    if not file_path.exists():
        raise FileNotFoundError(f"Asset file '{file_path}' does not exist")

    return file_path

__all__ = [
    'get_asset_path',
    'ASSET_FILES'
]
