"""Build a local, versioned delivery from an inspected photo-to-Blender project."""
from __future__ import annotations
import argparse
from datetime import datetime, timezone
import runpy
from types import SimpleNamespace
import html
import json
from pathlib import Path
import shutil
import uuid
from urllib.parse import quote
from zipfile import ZipFile, ZIP_DEFLATED


contract = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name('workflow_contract.py'))))
within, digest, png_size = contract.within, contract.digest, contract.png_size


def build_page(title, pictures, blend, review, draft, handoff):
    esc = html.escape
    cards = '\n'.join(
        f'<button data-view="{i}">{esc(p["label"])}</button>' for i,p in enumerate(pictures)
    )
    payload = json.dumps(pictures, ensure_ascii=False).replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
    remaining = review.get('remaining_differences', [])
    notes = '\n'.join(f'<li>{esc(x if isinstance(x,str) else json.dumps(x,ensure_ascii=False))}</li>' for x in remaining)
    state = '预览 · 视图版本、依赖及评估待核实' if draft else '完整资产评估 · ' + esc(review['status'])
    if handoff:
        state += '　主视图结论 · ' + esc(handoff['status'])
        state += '　<a href="manifest.json">原报告、证据及未随包提供的来源清单</a>'
        for limitation in handoff.get('limitations', []):
            state += '　' + esc(limitation)
        if 'qa/report.md' in handoff['evidence']:
            state += '　<a href="qa/report.md">主视图报告</a>'

    return f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)} · 模型与对比</title><style>
*{{box-sizing:border-box}}body{{margin:0;background:#edf1f3;color:#243a44;font:15px/1.6 "Microsoft YaHei",sans-serif}}header{{padding:23px 4vw;background:white}}h1{{font-size:25px;margin:0}}p{{margin:6px 0;color:#617681}}main{{max-width:1450px;margin:20px auto;padding:0 20px;display:grid;grid-template-columns:195px 1fr;gap:20px}}nav{{display:flex;flex-direction:column;gap:7px}}button,a{{font:inherit}}button{{background:white;color:#345563;padding:10px;border:1px solid #d5dfe3;border-radius:7px;text-align:left;cursor:pointer}}button.active{{background:#345d6b;color:white}}a{{color:#31596a}}article{{background:white;border-radius:12px;overflow:hidden;border:1px solid #d9e1e5}}.toolbar{{padding:10px 16px;display:flex;gap:18px;align-items:center}}.viewer{{display:grid;grid-template-columns:1fr;min-height:350px;height:65vh}}.viewer.compare{{grid-template-columns:1fr 1fr}}figure{{margin:0;min-width:0;display:flex;flex-direction:column;background:#f6f7f8}}figure[hidden]{{display:none}}figure img{{width:100%;min-height:0;flex:1;object-fit:contain}}figcaption{{text-align:center;padding:7px;font-size:12px}}footer{{padding:15px 20px;border-top:1px solid #e0e7ea}}small{{font-size:12px;color:#67808b}}details{{padding:14px 4vw;background:white}}@media(max-width:700px){{main{{display:block}}nav{{display:grid;grid-template-columns:1fr 1fr;margin-bottom:15px}}.viewer{{height:58vh}}.toolbar{{flex-wrap:wrap}}}}
</style><header><h1>{esc(title)}</h1><p>{state}</p><small>可编辑 Blender 工程 · 原图保留 · 几何检查与视觉评估分别记录</small></header>
<main><nav>{cards}<a href="{quote(blend, safe='/')}">打开 Blender 工程</a><a href="reviews/review.json">查看评估记录</a></nav>
<article><div class="toolbar"><label><input type="checkbox" id="compare"> 与原图并排</label><a id="full" target="_blank" rel="noopener">查看原尺寸</a></div><div class="viewer" id="viewer"><figure><img id="image" alt="模型视图"><figcaption id="caption"></figcaption></figure><figure id="referenceFigure" hidden><img id="reference" alt="原始参考图"><figcaption>原始参考图</figcaption></figure></div><footer><p id="description"></p><small>并排图用于人工比较；未自动对齐视角或校准尺寸。</small></footer></article></main>
<details><summary>剩余差异与推定部分</summary><ul>{notes or '<li>请查看评估记录；未列出差异不等于整体严格 1:1。</li>'}</ul></details>
<script>const items={payload};let current=0;const buttons=[...document.querySelectorAll('[data-view]')];const reference=items.find(x=>x.kind==='reference');function show(i){{current=i;const x=items[i];document.getElementById('image').src=x.url;document.getElementById('full').href=x.url;document.getElementById('caption').textContent=x.label;document.getElementById('description').textContent=x.description;buttons.forEach((b,j)=>b.classList.toggle('active',i===j));}}buttons.forEach((b,i)=>b.onclick=()=>show(i));document.getElementById('compare').onchange=e=>{{const on=e.target.checked&&!!reference;document.getElementById('viewer').classList.toggle('compare',on);document.getElementById('referenceFigure').hidden=!on;if(reference)document.getElementById('reference').src=reference.url;}};show(0);</script></html>'''


def inspect_version(root, config, blend, checked):
    if (checked.get('loaded_blend_sha256') != digest(blend)
            or checked.get('render_index_sha256') != digest(within(root, contract.INDEX, must_exist=True))
            or checked.get('project_sha256') != contract.project_hash(config)
            or checked.get('project_id') != config.get('project_id')
            or checked.get('hero_signature') != contract.fingerprint(config.get('hero_handoff'))):
        raise ValueError('Stale inspection or changed project. Reopen the saved derived blend and inspect.')
    if not checked.get('fresh_background') or checked.get('in_memory_dirty'):
        raise ValueError('Inspect the saved file in its own background process')
    if checked.get('nonfinite_meshes') or not checked.get('unit_scale_matches_manifest'):
        raise ValueError('Invalid geometry or unit mismatch')
    if not checked.get('subject_object_count') or not checked.get('bounds'):
        raise ValueError('No measurable subject geometry')
    if not checked.get('dependencies', {}).get('portable'):
        raise ValueError(f"Missing or unpacked dependencies: {checked.get('dependencies')}")
    checked_refs = {r['path']: r for r in checked['references']}
    for ref in config['reference_images']:
        record = checked_refs.get(ref['path'], {})
        if (not record.get('source_matches_manifest') or not record.get('packed_and_persistent')
                or record.get('sha256') != ref['sha256']):
            raise ValueError(f"Missing packed reference: {ref['path']}")
    if checked.get('hero_camera') != config.get('hero_handoff', {}).get('camera'):
        raise ValueError('Hero camera not verified')


def check_frame(config, job, record, checked, sha256):
    name = job['file']
    context = checked['jobs'][name]
    if (record.get('status') != 'complete' or record.get('file') != name
            or record.get('job_sha256') != contract.job_hash(config, job)
            or record.get('sha256') != sha256 or not record.get('blend_sha256')
            or record.get('actual_dimensions') != [job['width'], job['height']]
            or record.get('camera_actual') != context['camera']
            or record.get('scene') != context['scene'] or record.get('frame') != context['frame']
            or record.get('observed') != [context, context]):
        raise ValueError(f'Missing or mismatched render evidence: {name}. Render this output again.')


def review_scope(root, config, review, index, checked, evidence, *, reuse=(), reason=''):
    if review.get('status') not in {'reviewed', 'accepted', 'needs_refinement'} or review.get('blockers'):
        raise ValueError('Visual review is pending or blocked. Resolve it or use --draft.')
    version = checked['loaded_blend_sha256']
    frames = {}
    previous = {}
    for job in config['render_jobs']:
        name = job['file']
        record = index.get(name, {})
        check_frame(config, job, record, checked, digest(within(root, name)))
        frames[name] = contract.fingerprint(record)
        if record['blend_sha256'] != version:
            previous[name] = record['blend_sha256']
    hero = config.get('hero_handoff')
    if hero and not any(j['kind'] == 'beauty' and checked['jobs'][j['file']]['camera'] == hero['camera']
                        and checked['jobs'][j['file']]['scene'] == config['scene'] for j in config['render_jobs']):
        raise ValueError('Include a review render from the original hero camera')
    if set(previous) != set(reuse):
        raise ValueError(f'Render versions differ. Re-render affected outputs or document unaffected '
                         f'ones individually during review. Older frames: {sorted(previous)}')
    if previous and (not reason.strip() or not review.get('evidence')):
        raise ValueError('Reusing earlier frames requires an impact assessment and review.evidence')
    return {'blend_sha256': version, 'project_sha256': contract.project_hash(config),
            'review_sha256': digest(within(root, contract.REVIEW)),
            'brief_sha256': digest(within(root, 'brief.json')),
            'frames': frames, 'evidence': evidence, 'reused': previous, 'reason': reason}


def collect(root, draft, record_review=False, reuse=(), reason=''):
    config = contract.load_project(root)
    review = contract.read(within(root, contract.REVIEW))
    blend = within(root, config['blend_file'], must_exist=True)
    if not blend.stat().st_size:
        raise ValueError('Empty derived Blender file')
    files = {'brief.json', contract.REVIEW, config['blend_file']}
    handoff = config.get('hero_handoff', {})
    files.update(handoff.get('evidence', {}))
    attachments = review.get('evidence', [])
    if not isinstance(attachments, list):
        raise ValueError('review.evidence must list relative paths')
    evidence = {}
    for name in attachments:
        path = within(root, name, must_exist=True)
        if path.suffix.lower() == '.blend' or path.relative_to(root).parts[0] == 'delivery':
            raise ValueError('Do not include source blends or other releases as review evidence')
        evidence[path.relative_to(root).as_posix()] = digest(path)
    files.update(evidence)
    if config.get('baseline_image'):
        evidence[config['baseline_image']] = digest(within(root, config['baseline_image'], must_exist=True))
    pictures = []
    for job in config.get('render_jobs', []):
        name = job['file']
        path = within(root, name)
        if draft and not path.is_file():
            continue
        w, h = png_size(path)
        if (w, h) != (job['width'], job['height']):
            raise ValueError(f'Render size mismatch: {name}: {w} x {h}')
        files.add(name)
        pictures.append({'url': quote(path.relative_to(root).as_posix(), safe='/'),
                         'label': job.get('label', path.stem), 'kind': job['kind'],
                         'description': f'{w} × {h} · ' + ('灰模结构检查' if job['kind'] == 'gray' else '模型渲染')})
    if not pictures or (not draft and not any(p['kind'] == 'beauty' for p in pictures)):
        raise ValueError('No usable render, or final delivery lacks a beauty view')
    for ref in config['reference_images']:
        files.add(ref['path'])
        pictures.append({'url': quote(ref['path'].replace('\\', '/'), safe='/'),
                         'label': '原图 · ' + ref.get('original_name', ref['path']),
                         'kind': 'reference', 'description': '原始字节与项目初始化记录一致'})
    baseline = config.get('baseline_image')
    if baseline:
        files.add(baseline)
        pictures.append({'url': quote(baseline, safe='/'), 'label': '上一版', 'kind': 'baseline',
                         'description': '项目指定的上一版效果图'})
    if not draft:
        checked = contract.read(within(root, contract.INSPECTION, must_exist=True))
        inspect_version(root, config, blend, checked)
        index = contract.read(within(root, contract.INDEX, must_exist=True))
        scope_file = within(root, contract.SCOPE)
        if record_review:
            scope = review_scope(root, config, review, index, checked, evidence, reuse=reuse, reason=reason)
            contract.write(scope_file, scope)
            return {'review_scope': str(scope_file), 'frames': len(scope['frames']), 'reused': scope['reused']}
        if not scope_file.is_file():
            raise ValueError('Record the completed review with --record-review before final delivery')
        saved = contract.read(scope_file)
        current = review_scope(root, config, review, index, checked, evidence,
                               reuse=saved['reused'], reason=saved['reason'])
        if current != saved:
            raise ValueError('Review is stale. Reassess changed evidence and record the current review.')
    for name in (contract.INSPECTION, contract.INDEX, contract.SCOPE):
        if within(root, name).is_file():
            files.add(name)
    files = {within(root, rel, must_exist=True).relative_to(root).as_posix() for rel in files}
    return config, review, files, pictures


def deliver(project, draft=False, *, record_review=False, reuse=(), reason=''):
    contract.require_python()
    root = Path(project).resolve(strict=True)
    if (record_review and draft) or ((reuse or reason) and not record_review):
        raise ValueError('Use --reuse and --reason only with --record-review, separately from --draft')
    data = collect(root, draft, record_review, reuse, reason)
    if record_review:
        return data
    config, review, files, pictures = data
    handoff = config.get('hero_handoff', {})
    delivery = within(root, 'delivery')
    delivery.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:6]
    parent = within(root, 'delivery/' + ('preview-' if draft else 'release-'))
    out = parent / stamp
    out.mkdir(parents=True, exist_ok=False)
    for rel in sorted(files):
        target = out / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(within(root, rel), target)
    contract.write(out / 'project.json', contract.portable(config))
    # Recheck the actual staged tree, including its portable manifest and copies.
    collect(out, draft)
    (out / 'index.html').write_text(build_page(config['title'], pictures, config['blend_file'],
                                                review, draft, handoff), encoding='utf-8')
    manifest = {'schema_version': 1, 'title': config['title'], 'draft': draft, 'created_utc': stamp,
                'visual_review_status': review.get('status'), 'hero_status': handoff.get('status'),
                'hero_limitations': handoff.get('limitations'), 'hero_evidence': handoff.get('evidence'),
                'source_checkpoints_excluded': config.get('provenance', {}),
                'warning': 'Source checkpoints and historic absolute paths are provenance only. '
                           'Use project.json blend_file and project-relative evidence. '
                           'Draft frames and dependencies may be incomplete or stale.' if draft else
                           'Use project.json blend_file. Source checkpoints and historic absolute paths '
                           'are provenance only. File checks do not establish visual similarity.',
                'files': [{'path': p.relative_to(out).as_posix(), 'bytes': p.stat().st_size, 'sha256': digest(p)}
                          for p in sorted(out.rglob('*')) if p.is_file()]}
    contract.write(out / 'manifest.json', manifest)
    archive = out.with_suffix('.zip')
    with ZipFile(archive, 'x', ZIP_DEFLATED, compresslevel=6) as z:
        for p in sorted(out.rglob('*')):
            if p.is_file():
                z.write(p, p.relative_to(out).as_posix())
    with ZipFile(archive) as z:
        if z.testzip() is not None:
            raise ValueError('Archive CRC validation failed')
    result = {'directory': str(out), 'gallery': str(out / 'index.html'), 'archive': str(archive),
              'files': len(manifest['files']) + 1, 'archive_bytes': archive.stat().st_size, 'draft': draft,
              'hero_status': handoff.get('status')}
    contract.write(delivery / 'latest.json', result)
    return result


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--project', required=True)
    ap.add_argument('--draft', action='store_true')
    ap.add_argument('--record-review', action='store_true', help='Bind an existing human review to these outputs')
    ap.add_argument('--reuse', action='append', default=[], help='Earlier unaffected output (repeatable)')
    ap.add_argument('--reason', default='', help='Why earlier outputs are unaffected, supported by review.evidence')
    args = ap.parse_args()
    try:
        print(json.dumps(deliver(**vars(args)), ensure_ascii=False, indent=2))
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
        ap.exit(1, f'Delivery stopped: {exc}\n')
