"""Blender-only checkpoint probing and dependency handling. Never save over the source."""
import json
import math
from pathlib import Path
import sys

import bpy


def verify_scene(settings, *, require_active=False):
    scene = bpy.data.scenes.get(settings['scene'])
    if scene is None:
        raise ValueError(f"Missing scene: {settings['scene']}")
    name = settings['subject_collection']
    subject = scene.collection if scene.collection.name == name else bpy.data.collections.get(name)
    if not subject or (subject != scene.collection and subject not in list(scene.collection.children_recursive)):
        raise ValueError(f'Subject collection missing from selected scene: {name}')
    if not any(obj.type in {'MESH', 'CURVE', 'FONT', 'SURFACE', 'META'} or obj.is_instancer
               for obj in subject.all_objects):
        raise ValueError(f'No subject geometry or instances: {name}')
    unit = scene.unit_settings.scale_length
    if not math.isclose(unit, settings['unit_scale_length'], rel_tol=1e-6):
        raise ValueError(f'Scene unit scale mismatch: {unit}')
    camera = scene.objects.get(settings['camera'])
    if not camera or camera.type != 'CAMERA':
        raise ValueError(f"Hero camera missing from scene: {settings['camera']}")
    if require_active and scene.camera != camera:
        raise ValueError('Checkpoint active camera differs from requested hero camera')
    return {'scene': scene.name, 'camera': camera.name, 'subject_collection': subject.name,
            'unit_scale_length': unit, 'frame': scene.frame_current,
            'resolution': [scene.render.resolution_x, scene.render.resolution_y],
            'engine': scene.render.engine, 'blender': bpy.app.version_string}


def dependencies():
    external = sorted(set(bpy.utils.blend_paths(absolute=True, packed=False)) - {''})
    missing = [p for p in external if not Path(p).is_file()]
    # Explicit image checks also catch blank paths and unsaved/generated textures.
    unpacked = []
    for image in bpy.data.images:
        if image.type in {'RENDER_RESULT', 'COMPOSITING'} or image.packed_file:
            continue
        if image.source == 'GENERATED' and not image.is_dirty:
            continue
        unpacked.append({'name': image.name, 'source': image.source, 'path': image.filepath})
    return {'external': external, 'missing': missing, 'unpacked_images': unpacked,
            'portable': not (external or unpacked)}


def pack_images():
    """Resolve paths from the loaded source before save-as remaps relative paths."""
    packed = []
    for image in list(bpy.data.images):
        if image.packed_file or image.library or image.source != 'FILE':
            continue
        path = Path(bpy.path.abspath(image.filepath))
        if not path.is_file():
            raise ValueError(f'Missing material or image file: {image.name} ({path})')
        if not image.is_dirty:
            image.reload()
        if not image.size[0] or not image.size[1]:
            raise ValueError(f'Cannot decode image: {path}')
        image.pack()
        if not image.packed_file:
            raise ValueError(f'Packing failed for {path}')
        packed.append(image.name)
    return packed


def main():
    request = json.loads(sys.argv[sys.argv.index('--') + 1])
    if not bpy.data.filepath or Path(bpy.data.filepath).resolve() != Path(request['source']):
        raise ValueError('Blender did not load the requested checkpoint')
    result = {'dependencies': dependencies()}
    if 'settings' in request:
        result['checkpoint'] = verify_scene(request['settings'], require_active=True)
    elif not result['dependencies']['portable']:
        result['packed_images'] = pack_images()
        after = dependencies()
        if not after['portable']:
            raise ValueError(f'Collect or pack remaining dependencies before copying this source: {after}')
        target = Path(request['packed_target'])
        if target.exists() or 'FINISHED' not in bpy.ops.wm.save_as_mainfile(filepath=str(target), copy=True):
            raise ValueError('Could not create a separate packed working input')
    print('SOURCE_RESULT ' + json.dumps(result, ensure_ascii=True))


if __name__ == '__main__':
    main()
