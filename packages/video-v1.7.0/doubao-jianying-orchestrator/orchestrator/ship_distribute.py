# -*- coding: utf-8 -*-
import argparse, io, json, os, shutil, subprocess, sys, tempfile
from pathlib import Path

PIPE_ROOT = Path(__file__).resolve().parents[2]
if str(PIPE_ROOT) not in sys.path:
    sys.path.insert(0, str(PIPE_ROOT))
from tools.delivery_identity import tree_identity
from tools import nas_portable
from tools.delivery_runtime import require_ship_dependencies

NAS_SHARE_ENV = 'JY_NAS_SHARE'
NAS_USER_ENV = 'JY_NAS_USER'
NAS_PASSWORD_ENV = 'NAS_PASSWORD'
TEMPLATES = PIPE_ROOT / 'nas-tools'
TOOLS = ('素材本地化修复.bat', 'fix_local.ps1', '一键取稿.bat', '上传草稿.bat', 'nas-tool.ps1')


def log(m):
    try:
        print(m, flush=True)
    except UnicodeEncodeError:
        print(m.encode('unicode_escape').decode('ascii'), flush=True)


def rewrite(root, style, *, reference_root=None):
    if style not in ('unc', 'local'):
        raise ValueError('UNSUPPORTED_SHIP_STYLE:' + str(style))
    def document_snapshot():
        return {str(path.relative_to(root)): nas_portable.digest(path)
                for path in nas_portable.project_files(Path(root))
                if path.suffix.lower() == '.json' and path.relative_to(root).parts[0] != 'media'}
    before_documents = document_snapshot()
    verified_documents, verified_references = nas_portable.inspect(Path(root))
    base_name = os.path.basename(os.path.abspath(root))
    sep = os.sep
    if style == 'unc':
        if reference_root is None:
            from tools.draft_delivery import delivery_paths

            nas_share = os.environ.get(NAS_SHARE_ENV, '').strip()
            if not nas_share:
                raise RuntimeError(NAS_SHARE_ENV + '_MISSING')
            reference_root, _ = delivery_paths(Path(nas_share), Path(base_name))
        root_prefix = str(reference_root)
        root_dir_prefix = str(reference_root.parent)
        prefix = str(reference_root / 'media') + sep
    elif style == 'local':
        prefix = os.path.abspath(root) + os.sep + 'media' + os.sep
        root_prefix = os.path.abspath(root)
        root_dir_prefix = os.path.dirname(os.path.abspath(root))
    info_path = os.path.join(root, 'draft_info.json')
    meta_p = os.path.join(root, 'draft_meta_info.json')
    if not os.path.isfile(info_path):
        raise RuntimeError('DRAFT_INFO_MISSING')
    if not os.path.isfile(meta_p):
        raise RuntimeError('DRAFT_META_INFO_MISSING')
    with io.open(info_path, encoding='utf-8-sig') as f:
        primary_info = json.load(f)
    if primary_info.get('name') != base_name or not primary_info.get('id'):
        raise RuntimeError('DRAFT_INFO_ID_OR_NAME_INVALID')
    try:
        with io.open(meta_p, encoding='utf-8-sig') as f:
            md = json.load(f)
    except (OSError, ValueError) as exc:
        raise RuntimeError('DRAFT_META_INFO_INVALID') from exc
    if not isinstance(md, dict):
        raise RuntimeError('DRAFT_META_INFO_INVALID')

    mapping = {}
    for reference, source in verified_references.items():
        name = Path(source).name
        collected = Path(root) / 'media' / name
        if not collected.is_file() or nas_portable.digest(collected) != nas_portable.digest(source):
            raise RuntimeError('MEDIA_NOT_COLLECTED_OR_DIFFERENT: ' + name)
        mapping[nas_portable.normalized(reference)] = prefix + name
    md = nas_portable.map_values(md, mapping)
    md['draft_id'] = primary_info['id']
    md['draft_name'] = base_name
    md['draft_fold_path'] = root_prefix
    md['draft_root_path'] = root_dir_prefix
    md['draft_json_file'] = root_prefix + sep + 'draft_info.json'
    planned = {name: nas_portable.map_values(payload, mapping)
               for name, payload in verified_documents.items()}
    planned['draft_meta_info.json'] = md
    if document_snapshot() != before_documents:
        raise RuntimeError('DRAFT_CHANGED_DURING_REWRITE')
    for filename, payload in planned.items():
        nas_portable.write_json(Path(root) / filename, payload)
    return len(mapping)


def inject_tools(root):
    injected = []
    required = [TEMPLATES / name for name in TOOLS] + [PIPE_ROOT / 'tools' / 'nas_portable.py']
    if not all(path.is_file() for path in required):
        raise RuntimeError('NAS_TRANSPORT_TOOLS_MISSING')
    for t in TOOLS:
        src = TEMPLATES / t
        if src.is_file():
            shutil.copyfile(str(src), os.path.join(root, t))
            injected.append(t)
    shutil.copyfile(PIPE_ROOT / 'tools' / 'nas_portable.py', Path(root) / 'nas_portable.py')
    injected.append('nas_portable.py')
    return injected


def mount_nas():
    nas_share = os.environ.get(NAS_SHARE_ENV, '').strip()
    nas_user = os.environ.get(NAS_USER_ENV, '').strip()
    if not nas_share:
        raise RuntimeError(NAS_SHARE_ENV + '_MISSING')
    password = os.environ.get(NAS_PASSWORD_ENV, '').strip()
    if (not nas_user and not password and nas_share.startswith('\\\\')
            and (Path(nas_share) / '测试产出').is_dir()):
        return 0
    if not nas_user:
        raise RuntimeError(NAS_USER_ENV + '_MISSING')
    if not password:
        raise RuntimeError(NAS_PASSWORD_ENV + '_MISSING')
    r = subprocess.run(['net', 'use', nas_share, password, '/user:' + nas_user],
                       capture_output=True, text=True, timeout=30)
    if r.returncode == 0 or os.path.isdir(nas_share):
        return 0
    return r.returncode


def robocopy(src, dst):
    r = subprocess.run(['robocopy', src, dst, '/E', '/R:3', '/W:2', '/NJH', '/NJS', '/NFL', '/NDL', '/NP',
                        '/XD', '.recycle_bin', '/XF', '*.source.sha256'],
                       capture_output=True, text=True, timeout=240)
    return r.returncode


def _ship_staged(args, root, original_source=None, original_identity=None):
    if args.style == 'unc' and not args.skip_dist:
        try:
            from tools.acceptance.delivery_gate import authorize_source
            if not getattr(args, "task_dir", None) or original_source is None:
                raise ValueError('DELIVERY_TASK_REQUIRED')
            authorize_source(args.task_dir, original_source)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log(json.dumps({'status': 'BLOCKED', 'reason': str(exc),
                            'formal_delivery_allowed': False}, ensure_ascii=False))
            return 11
    try:
        require_ship_dependencies(PIPE_ROOT)
        from tools.draft_delivery import delivery_paths, publish_tree, verify_shared, verify_shared_tree
    except (ImportError, RuntimeError) as exc:
        log(json.dumps({'status': 'FAIL', 'reason': str(exc)}, ensure_ascii=False))
        return 11

    root = os.path.abspath(root)
    if not os.path.isdir(os.path.join(root, 'media')):
        log(json.dumps({'status': 'FAIL', 'reason': 'media dir missing: ' + root}, ensure_ascii=False))
        return 2

    name = os.path.basename(root)
    nas_root = nas_dist = None
    if args.style == 'unc':
        nas_share = os.environ.get(NAS_SHARE_ENV, '').strip()
        if not nas_share:
            raise RuntimeError(NAS_SHARE_ENV + '_MISSING')
        nas_root, nas_dist = delivery_paths(Path(nas_share), args.delivery_path or Path(name))
    n = rewrite(root, args.style, reference_root=nas_root)
    injected = inject_tools(root)

    dist = False
    dist_skipped = False
    root_copied = False
    if args.style == 'unc' and not args.skip_dist:
        staged_identity = tree_identity(Path(root))
        if mount_nas() != 0:
            log(json.dumps({'status': 'FAIL', 'reason': 'net use failed'}, ensure_ascii=False))
            return 3
        try:
            for target in (nas_root, nas_dist):
                if os.path.exists(target) and tree_identity(Path(target))['sha256'] != staged_identity['sha256']:
                    raise RuntimeError(f'DELIVERY_TARGET_IDENTITY_CONFLICT: {target}')
            root_copied = publish_tree(Path(root), Path(nas_root), staged_identity, copier=robocopy)
            shared_check = verify_shared(Path(nas_root), Path(nas_root))
            dist = publish_tree(Path(root), Path(nas_dist), staged_identity, copier=robocopy,
                                reference_root=Path(nas_root))
            dist_skipped = not dist
            dist_identity, _ = verify_shared_tree(Path(nas_dist), Path(nas_root))
            nas_identity = tree_identity(Path(nas_root))
            if tree_identity(Path(root))['sha256'] != staged_identity['sha256']:
                raise RuntimeError('STAGING_CHANGED_DURING_DELIVERY')
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
            log(json.dumps({'status': 'FAIL', 'reason': str(exc)}, ensure_ascii=False))
            return 10
    else:
        staged_identity = tree_identity(Path(root))
        nas_identity = None
        dist_identity = None
        shared_check = None

    if original_source is not None and tree_identity(original_source) != original_identity:
        log(json.dumps({'status': 'FAIL', 'reason': 'SOURCE_CHANGED_DURING_DELIVERY'}))
        return 12
    log(json.dumps({
        'status': 'OK',
        'draft': name,
        'style': args.style,
        'rewrote': n,
        'injected': injected,
        'root_copied': root_copied,
        'dist_copied': dist,
        'dist_skipped': dist_skipped,
        'staged_tree_sha256': staged_identity['sha256'],
        'staged_file_count': staged_identity['file_count'],
        'nas_root_verified': bool(nas_identity and nas_identity['sha256'] == staged_identity['sha256']),
        'distribution_verified': bool(dist_identity and dist_identity['sha256'] == staged_identity['sha256']),
        'shared_media_references_verified': bool(shared_check),
        'literal_media_reference_count': shared_check['literal_references'] if shared_check else 0,
        'shared_reference_root': shared_check['reference_root'] if shared_check else None,
        'dist_target': str(nas_dist) if nas_dist is not None else None,
    }, ensure_ascii=False))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--draft', required=True)
    ap.add_argument('--style', default='unc', choices=('unc', 'local'))
    ap.add_argument('--skip-dist', action='store_true')
    ap.add_argument('--work', type=Path, help='new private delivery evidence directory')
    ap.add_argument('--delivery-path', type=Path, help='optional relative NAS draft path')
    ap.add_argument('--task-dir', type=Path, help='current task directory for formal delivery')
    args = ap.parse_args()
    if args.style == 'unc' and not args.skip_dist:
        try:
            from tools.acceptance.delivery_gate import authorize_source
            if not args.task_dir:
                raise ValueError('DELIVERY_TASK_REQUIRED')
            authorize_source(args.task_dir, Path(args.draft))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log(json.dumps({'status': 'BLOCKED', 'reason': str(exc),
                            'formal_delivery_allowed': False}, ensure_ascii=False))
            return 11
    try:
        require_ship_dependencies(PIPE_ROOT)
        from tools.draft_delivery import collect_delivery_stage, delivery_paths
        source = Path(args.draft).resolve()
        if args.delivery_path is not None:
            if args.style != 'unc' or args.skip_dist:
                raise ValueError('DELIVERY_PATH_REQUIRES_SHARED_PUBLICATION')
            delivery_paths(Path(), args.delivery_path)
        if args.style != 'unc' or args.skip_dist:
            return _ship_staged(args, str(source))
        before = tree_identity(source)
        if args.work is None:
            work = Path(tempfile.mkdtemp(prefix='jy-shipping-'))
        else:
            work = args.work.resolve()
            if work.exists():
                raise RuntimeError('DELIVERY_WORK_EXISTS')
            if work.is_relative_to(source) or source.is_relative_to(work):
                raise RuntimeError('SOURCE_DESTINATION_OVERLAP')
            work.mkdir(parents=True, exist_ok=False)
        staging = work / (args.delivery_path.name if args.delivery_path is not None else source.name)
        collect_delivery_stage(source, staging, work / 'transport')
        return _ship_staged(args, str(staging), source, before)
    except (ImportError, RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        log(json.dumps({'status': 'FAIL', 'reason': str(exc)}, ensure_ascii=False))
        return 11


if __name__ == '__main__':
    sys.exit(main())
