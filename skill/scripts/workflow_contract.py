"""Shared project and render evidence rules, usable in Blender and plain Python."""
from __future__ import annotations
import hashlib
import json
import math
from pathlib import PureWindowsPath
import struct
import sys
import unicodedata
import uuid
import zlib

INDEX = 'logs/render_index.json'
INSPECTION = 'logs/blender_inspection.json'
REVIEW = 'reviews/review.json'
SCOPE = 'reviews/review_scope.json'


def require_python():
    if sys.version_info < (3, 11):
        raise ValueError(f'Use Python 3.11+ for project and delivery tools. '
                         f'Current interpreter: {sys.executable} ({sys.version.split()[0]}).')


def digest(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def fingerprint(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False,
                                     separators=(',', ':')).encode()).hexdigest()


def read(path):
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError(f'Expected a JSON object: {path}')
    return data


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f'.{uuid.uuid4().hex}.tmp')
    try:
        temp.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + '\n',
                        encoding='utf-8')
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def within(root, relative, *, must_exist=False):
    if not isinstance(relative, str) or not relative.strip() or PureWindowsPath(relative).anchor:
        raise ValueError(f'Expected a project-relative path: {relative!r}')
    parts = relative.replace('\\', '/').split('/')
    if any(part in ('', '.', '..') or ':' in part for part in parts):
        raise ValueError(f'Invalid project path: {relative}')
    target = root.joinpath(*parts)
    if target.resolve() != target or target.is_symlink():
        raise ValueError(f'Links and path aliases are not supported: {relative}')
    if must_exist and not target.is_file():
        raise ValueError(f'Missing project file: {relative}')
    return target


def path_key(path):
    return unicodedata.normalize('NFC', str(path)).casefold()


def portable(config):
    """Original blend checkpoints are provenance, never a runtime dependency in a ZIP."""
    return {**config, 'source_blend': None, 'original_copy': None}


def project_hash(config):
    return fingerprint(portable(config))


def job_hash(config, job):
    return fingerprint({'scene': config['scene'], 'unit': config['unit_scale_length'],
                        'collection': config['subject_collection'], 'job': job,
                        'handoff': config.get('hero_handoff')})


def checked_files(root, evidence):
    for name, expected in evidence.items():
        if digest(within(root, name, must_exist=True)) != expected:
            raise ValueError(f'Evidence changed: {name}')


def load_project(root):
    config = read(within(root, 'project.json', must_exist=True))
    if config.get('schema_version') != 1:
        raise ValueError('Expected project.json schema_version 1')
    for key in ('subject_collection', 'scene'):
        if not isinstance(config.get(key), str) or not config[key].strip():
            raise ValueError(f'{key} must be a nonempty name')
    scale = config.get('unit_scale_length')
    if type(scale) not in (int, float) or not math.isfinite(scale) or scale <= 0:
        raise ValueError('unit_scale_length must be finite and positive')
    protected = {'project.json', 'brief.json', REVIEW, SCOPE, INDEX, INSPECTION,
                 'index.html', 'manifest.json', 'delivery/latest.json'}
    refs = config.get('reference_images')
    if not isinstance(refs, list) or not refs:
        raise ValueError('Expected preserved source images')
    for ref in refs:
        checked_files(root, {ref['path']: ref['sha256']})
        protected.add(ref['path'])
    for key in ('source_blend', 'original_copy', 'baseline_image'):
        name = config.get(key)
        if name:
            source = within(root, name, must_exist=True)
            saved = config.get('provenance', {}).get(key)
            if saved and (saved['path'] != name or saved['sha256'] != digest(source)):
                raise ValueError(f'Preserved source changed: {name}')
            protected.add(name)
    for saved in config.get('provenance', {}).values():
        protected.add(saved['path'])
    handoff = config.get('hero_handoff')
    if handoff is not None:
        evidence = handoff.get('evidence')
        if not evidence or not all(handoff[key] in evidence for key in
                                   ('reference_manifest', 'active_state', 'crop')):
            raise ValueError('Legacy hero handoff: verify the original checkpoint with upgrade-hero first')
        for key in ('render', 'locked_metrics', 'working'):
            if handoff.get(key) and handoff[key] not in evidence:
                raise ValueError(f'Incomplete handoff: {key}')
        if (handoff['checkpoint_sha256'] != config['provenance']['source_blend']['sha256']
                or handoff['camera'] != handoff['checkpoint']['camera']):
            raise ValueError('Hero source or camera changed')
        checked_files(root, evidence)
        protected.update(evidence)
        if handoff.get('other_checkpoint'):
            protected.add(handoff['other_checkpoint'])
    keys = {path_key(within(root, p)) for p in protected}
    for name in config.get('hero_handoff', {}).get('evidence', {}):
        key = name.replace('\\', '/').casefold()
        if key.startswith('logs/render_') or key in (INSPECTION, INDEX, SCOPE, 'logs/prepare.json'):
            raise ValueError(f'Locked evidence conflicts with asset logs: {name}')

    def output(name, suffix):
        dest = within(root, name)
        key = path_key(dest)
        if (key in keys or dest.suffix.lower() != suffix or
                dest.relative_to(root).parts[0].lower() in ('delivery', 'logs', 'reviews', 'reference',
                                                           'analysis', 'qa') or
                (dest.exists() and (not dest.is_file() or dest.stat().st_nlink > 1))):
            raise ValueError(f'Unsafe, conflicting or duplicate {suffix} destination: {name}')
        keys.add(key)

    output(config['blend_file'], '.blend')
    jobs = config.get('render_jobs', [])
    if not isinstance(jobs, list):
        raise ValueError('render_jobs must be a list')
    for job in jobs:
        if not isinstance(job, dict) or job.get('kind') not in ('gray', 'beauty'):
            raise ValueError('render_jobs.kind must be gray or beauty')
        output(job['file'], '.png')
        for key in ('camera', 'scene'):
            if key in job and (not isinstance(job[key], str) or not job[key].strip()):
                raise ValueError(f'Expected nonempty {key} name, or omit it')
        if 'frame' in job and (type(job['frame']) is not int or not -1048574 <= job['frame'] <= 1048574):
            raise ValueError('Expected an integer frame in Blender range')
        for key in ('width', 'height'):
            if type(job.get(key)) is not int or not 16 <= job[key] <= 16384:
                raise ValueError(f'{key} must be an integer from 16 to 16384')
    return config


def png_size(path):
    """Validate Blender's non-interlaced 8-bit RGB(A) PNGs, including every scanline.

    All byte residuals are valid for these channels. Reject invalid filters,
    missing/extra scanlines, truncated deflate streams, CRC errors and trailing data.
    Decode in bounded chunks even for large frames.
    """
    def invalid():
        raise ValueError(f'Invalid or incomplete Blender PNG: {path}')

    size = None
    decoder = zlib.decompressobj()
    count = 0
    closed = False
    started = False
    with path.open('rb') as f:
        if f.read(8) != b'\x89PNG\r\n\x1a\n':
            invalid()
        while True:
            header = f.read(8)
            if len(header) != 8:
                invalid()
            length, tag = struct.unpack('>I4s', header)
            if length > 0x7fffffff or not tag.isalpha() or not tag[2:3].isupper():
                invalid()
            if size is None and tag != b'IHDR':
                invalid()
            if tag == b'IHDR' and (size or length != 13):
                invalid()
            if tag == b'IDAT':
                if closed:
                    invalid()
                started = True
            elif started:
                closed = True
            if tag[0:1].isupper() and tag not in (b'IHDR', b'IDAT', b'IEND'):
                invalid()
            crc = zlib.crc32(tag)
            while length:
                data = f.read(min(length, 65536))
                if len(data) != min(length, 65536):
                    invalid()
                length -= len(data)
                crc = zlib.crc32(data, crc)
                if tag == b'IHDR':
                    width, height, depth, color, comp, filt, interlace = struct.unpack('>IIBBBBB', data)
                    if not (0 < width <= 16384 and 0 < height <= 16384 and depth == 8
                            and color in (2, 6) and comp == filt == interlace == 0):
                        invalid()
                    size = (width, height)
                    row = 1 + width * (3 if color == 2 else 4)
                elif tag == b'IDAT':
                    while data:
                        try:
                            decoded = decoder.decompress(data, 65536)
                        except zlib.error:
                            invalid()
                        if decoder.unused_data or any(b > 4 for b in decoded[-count % row::row]):
                            invalid()
                        count += len(decoded)
                        if count > row * height:
                            invalid()
                        data = decoder.unconsumed_tail
                elif tag == b'IEND':
                    invalid()
            if f.read(4) != struct.pack('>I', crc):
                invalid()
            if tag == b'IEND':
                if not decoder.eof or count != row * height or f.read(1):
                    invalid()
                return size
