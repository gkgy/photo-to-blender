"""Small, project-scoped Blender helpers for the photo-to-Blender workflow.

Inside Blender: run(project_dir, 'prepare'|'render'|'inspect', stage='all').
Background: blender --background source.blend --python-exit-code 1 --python blender_workflow.py --
    --project PROJECT --action prepare --overwrite-derived

No network calls and no model generation. Inspection is structural, not a claim
of visual similarity. All writes are confined to the selected project folder.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import runpy
import sys
from types import SimpleNamespace
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import bpy
from mathutils import Vector

SCRIPTS = Path(__file__).resolve().parent
contract = SimpleNamespace(**runpy.run_path(str(SCRIPTS / 'workflow_contract.py')))
scene_tools = SimpleNamespace(**runpy.run_path(str(SCRIPTS / 'blender_source.py')))
_path = contract.within
OWNER = 'photo_to_blender_workflow_v1'
CAMERAS = {
    'WF Hero': (1.35, -1.8, 1.0),
    'WF Front': (0, -1, 0),
    'WF Side': (1, 0, 0),
    'WF Top': (0, 0, 1),
}


def _now():
    return datetime.now(timezone.utc).isoformat()


def _write_json(project, relative, data):
    contract.write(_path(project, relative), data)


def _config(project):
    config = contract.load_project(project)
    scene = _scene(config)
    current = Path(bpy.data.filepath).resolve() if bpy.data.filepath else None
    original = config.get('source_blend')
    trusted_input = original and current == _path(project, original)
    handoff = config.get('hero_handoff')
    if not trusted_input and scene.get('wf_project_id') == config.get('project_id'):
        stored = scene.get('wf_hero_signature')
        if stored and stored != contract.fingerprint(handoff):
            raise ValueError('The loaded project and registered hero evidence differ')
    if handoff:
        legacy = handoff.get('legacy_derived')
        if not trusted_input and scene.get('wf_project_id') != config['project_id']:
            if not (legacy and current == _path(project, legacy['path'])
                    and contract.digest(current) == legacy['sha256']):
                raise ValueError('Load the adopted checkpoint or a derived version from this project')
        scene_tools.verify_scene({**config, 'camera': handoff['camera']})
    return config


def _scene(config, name=None):
    scene_name = name or config.get('scene') or bpy.context.scene.name
    scene = bpy.data.scenes.get(scene_name)
    if scene is None:
        raise ValueError(f'Scene does not exist: {scene_name}')
    return scene


def _subject(config, scene):
    collection = (scene.collection if scene.collection.name == config['subject_collection']
                  else bpy.data.collections.get(config['subject_collection']))
    if collection is None:
        raise ValueError(f'Subject collection does not exist: {config["subject_collection"]}')
    if collection != scene.collection and collection not in list(scene.collection.children_recursive):
        raise ValueError('Subject collection is outside the selected scene')
    roots = set(collection.all_objects)
    graph = scene.view_layers[0].depsgraph
    graph.update()
    objects = []
    source_shapes = set()
    generated_meshes = []
    for item in graph.object_instances:
        obj = item.object.original
        root = item.parent.original if item.is_instance and item.parent else obj
        if (root not in roots or obj.type not in {'MESH', 'CURVE', 'SURFACE', 'FONT', 'META'}
                or obj.get('wf_owner') == OWNER or root.hide_render or obj.hide_render):
            continue
        # Depsgraph instance records are ephemeral. Keep stable source IDs and copied transforms.
        instance = None
        if item.is_instance:
            instance = {'root': root.name, 'path': [i for i in item.persistent_id if i != 2147483647],
                        'source_collection': root.instance_collection.name if root.instance_collection else None}
        world = item.matrix_world.copy()
        part = (obj, world, instance)
        if obj.type in {'FONT', 'CURVE', 'SURFACE', 'META'}:
            # A source shape and its tessellated mesh can both appear in
            # object_instances. _bounds already converts that shape to a mesh.
            # Preserve real collection placements, even at identical transforms.
            key = (root, obj, tuple(tuple(row) for row in world))
            if item.is_instance and item.object.type == 'MESH':
                generated_meshes.append((key, part))
                continue
            source_shapes.add(key)
        objects.append(part)
    objects.extend(part for key, part in generated_meshes if key not in source_shapes)
    return objects


def _bounds(objects, scene):
    """Measure evaluated vertices, not transformed local bounding-box corners.

    Transforming a local AABB overestimates tilted circular or irregular parts.
    Temporary evaluated meshes include modifiers and are always released.
    """
    low_values, high_values = [math.inf] * 3, [-math.inf] * 3
    finite_count = 0
    depsgraph = scene.view_layers[0].depsgraph
    depsgraph.update()
    for obj, world, _ in objects:
        evaluated = obj.evaluated_get(depsgraph)
        try:
            mesh = evaluated.to_mesh(preserve_all_data_layers=False, depsgraph=depsgraph)
            if mesh is None:
                continue
            for vertex in mesh.vertices:
                point = world @ vertex.co
                if all(math.isfinite(value) for value in point):
                    finite_count += 1
                    for axis in range(3):
                        low_values[axis] = min(low_values[axis], point[axis])
                        high_values[axis] = max(high_values[axis], point[axis])
        finally:
            evaluated.to_mesh_clear()
    if not finite_count:
        raise ValueError('Subject has no finite geometry bounds in the selected scene')
    low, high = Vector(low_values), Vector(high_values)
    if max(high - low) <= 1e-9:
        raise ValueError('Subject bounds are degenerate')
    corners = [Vector((x, y, z)) for x in (low.x, high.x)
               for y in (low.y, high.y) for z in (low.z, high.z)]
    return low, high, corners


def _tag(block, role):
    block['wf_owner'] = OWNER
    block['wf_role'] = role
    return block


def _owned(blocks, role):
    return next((block for block in blocks
                 if block.get('wf_owner') == OWNER and block.get('wf_role') == role), None)


def _rig_collection(scene):
    role = 'rig:' + scene.name
    collection = _owned(bpy.data.collections, role)
    if collection is None:
        collection = _tag(bpy.data.collections.new('WF | Cameras and neutral lights'), role)
    if collection.name not in scene.collection.children:
        scene.collection.children.link(collection)
    return collection


def _gray_material():
    material = _owned(bpy.data.materials, 'gray_material')
    if material is None:
        material = _tag(bpy.data.materials.new('WF | Neutral gray'), 'gray_material')
    material.use_nodes = True
    bsdf = next(node for node in material.node_tree.nodes
                if node.type == 'BSDF_PRINCIPLED')
    bsdf.inputs['Base Color'].default_value = (0.38, 0.38, 0.38, 1)
    bsdf.inputs['Metallic'].default_value = 0
    bsdf.inputs['Roughness'].default_value = 0.72
    if 'Coat Weight' in bsdf.inputs:
        bsdf.inputs['Coat Weight'].default_value = 0
    material.diffuse_color = (0.38, 0.38, 0.38, 1)
    return material


def _camera(scene, rig, name, direction, center, diameter, corners, size):
    role = 'camera:' + scene.name + ':' + name
    obj = _owned(scene.objects, role)
    if obj is None:
        data = _tag(bpy.data.cameras.new(name), role)
        obj = _tag(bpy.data.objects.new(name, data), role)
        rig.objects.link(obj)
    obj.data.type = 'ORTHO'
    obj.location = center + Vector(direction).normalized() * diameter * 3
    obj.rotation_euler = (center - obj.location).to_track_quat('-Z', 'Y').to_euler()
    obj.data.clip_start = max(diameter * 0.001, 0.000001)
    obj.data.clip_end = max(diameter * 20, 1)
    old_resolution = (scene.render.resolution_x, scene.render.resolution_y,
                      scene.render.pixel_aspect_x, scene.render.pixel_aspect_y)
    try:
        scene.render.resolution_x, scene.render.resolution_y = size
        scene.render.pixel_aspect_x = scene.render.pixel_aspect_y = 1
        obj.data.ortho_scale = 1
        frame = obj.data.view_frame(scene=scene)
        frame_x = max(p.x for p in frame) - min(p.x for p in frame)
        frame_y = max(p.y for p in frame) - min(p.y for p in frame)
        inverse = obj.rotation_euler.to_quaternion().inverted()
        local = [inverse @ (point - center) for point in corners]
        span_x = max(p.x for p in local) - min(p.x for p in local)
        span_y = max(p.y for p in local) - min(p.y for p in local)
        obj.data.ortho_scale = max(span_x / frame_x, span_y / frame_y) * 1.16
    finally:
        (scene.render.resolution_x, scene.render.resolution_y,
         scene.render.pixel_aspect_x, scene.render.pixel_aspect_y) = old_resolution
    return obj


def _neutral_lights(scene, rig, center, diameter):
    specs = [('Key', (-1.5, -2.0, 2.5), 450, 1.3),
             ('Fill', (2.0, -1.0, 1.1), 100, 1.5),
             ('Rim', (0.8, 1.8, 2.0), 250, 1.0)]
    for label, direction, power, size in specs:
        role = 'light:' + scene.name + ':' + label
        obj = _owned(scene.objects, role)
        if obj is None:
            data = _tag(bpy.data.lights.new('WF ' + label, 'AREA'), role)
            obj = _tag(bpy.data.objects.new('WF ' + label, data), role)
            rig.objects.link(obj)
        obj.location = center + Vector(direction) * diameter
        obj.rotation_euler = (center - obj.location).to_track_quat('-Z', 'Y').to_euler()
        obj.data.color = (1, 1, 1)
        obj.data.energy = power * diameter ** 2
        obj.data.shape = 'DISK'
        obj.data.size = diameter * size
    role = 'world:' + scene.name
    world = _owned(bpy.data.worlds, role)
    if world is None:
        world = _tag(bpy.data.worlds.new('WF | Neutral world'), role)
    world.use_nodes = True
    background = next(node for node in world.node_tree.nodes if node.type == 'BACKGROUND')
    background.inputs['Color'].default_value = (0.8, 0.8, 0.8, 1)
    background.inputs['Strength'].default_value = 0.25
    if scene.world and scene.world != world:
        scene['wf_previous_world'] = scene.world.name
    scene.world = world


def _pack_references(project, config):
    result = []
    for reference in config.get('reference_images', []):
        source = _path(project, reference['path'], must_exist=True)
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        expected = reference.get('sha256')
        if expected and expected.lower() != digest:
            raise ValueError(f'Reference SHA-256 changed: {reference["path"]}')
        image = bpy.data.images.load(str(source), check_existing=True)
        image.use_fake_user = True
        image['wf_reference_sha256'] = digest
        image['wf_reference_original_name'] = reference.get('original_name', source.name)
        if not image.packed_file:
            image.pack()
        result.append({'path': reference['path'], 'image': image.name, 'sha256': digest,
                       'packed': bool(image.packed_file), 'fake_user': image.use_fake_user})
    return result


def _check_derived(project, config, overwrite):
    target = _path(project, config.get('blend_file', 'model/replica.blend'))
    if target.suffix.lower() != '.blend':
        raise ValueError('blend_file must end in .blend')
    if config.get('source_blend') and target == _path(project, config['source_blend']):
        raise ValueError('blend_file must differ from the preserved source_blend')
    current = Path(bpy.data.filepath).resolve() if bpy.data.filepath else None
    project_id = config.get('project_id')
    marked = any((project_id and sc.get('wf_project_id') == project_id) or
                 (not sc.get('wf_project_id') and sc.get('wf_project_dir') == str(project))
                 for sc in bpy.data.scenes)
    if target.exists() and (current != target or not marked):
        raise ValueError('Refusing to replace another file. Load the marked derived file or choose a new version')
    if target.exists() and not overwrite:
        raise FileExistsError('Derived blend already exists; explicitly pass overwrite_derived=True '
                              'or --overwrite-derived: ' + str(target))
    return target


def _save_derived(project, config, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    if not config.get('project_id'):
        if config.get('source_blend') and not config.get('provenance'):
            name = config['source_blend']
            config['provenance'] = {'source_blend': {'path': name, 'sha256': contract.digest(_path(project, name))}}
        config['project_id'] = uuid.uuid4().hex
        _write_json(project, 'project.json', config)
    for scene in bpy.data.scenes:
        if not scene.library:
            scene['wf_project_dir'] = str(project)
            scene['wf_project_id'] = config['project_id']
            scene['wf_hero_signature'] = contract.fingerprint(config.get('hero_handoff'))
    if 'FINISHED' not in bpy.ops.wm.save_as_mainfile(filepath=str(target)):
        raise RuntimeError('Failed to save derived blend')


def _resolve_camera(scene, name):
    if name in CAMERAS:
        obj = _owned(scene.objects, 'camera:' + scene.name + ':' + name)
        if obj:
            return obj
    obj = scene.objects.get(name) if name else scene.camera
    if obj is None or obj.type != 'CAMERA':
        raise ValueError(f'Camera does not exist in scene {scene.name}: {name}')
    return obj


def _file_output_nodes(scene):
    """File Output nodes are temporarily muted to confine render writes."""
    tree = getattr(scene, 'compositing_node_group', None) or getattr(scene, 'node_tree', None)
    pending, seen, nodes = [tree] if tree else [], set(), []
    while pending:
        current = pending.pop()
        if current.as_pointer() in seen:
            continue
        seen.add(current.as_pointer())
        for node in current.nodes:
            if node.type == 'OUTPUT_FILE':
                nodes.append(node)
            if node.type == 'GROUP' and node.node_tree:
                pending.append(node.node_tree)
    return nodes


def _observed_render(scene, requested, entry):
    """Timeline camera bindings normally override scene.camera during render initialization."""
    samples = []

    def record(current, *unused):
        samples.append({'scene': current.name, 'camera': current.camera.name if current.camera else None,
                        'frame': current.frame_current, 'subframe': current.frame_subframe})

    before, after = bpy.app.handlers.render_pre, bpy.app.handlers.render_post
    before.append(record)
    after.append(record)
    try:
        # render(scene=...) can copy the active scene's time into another scene.
        # Bind the target context without changing the user's window or timeline.
        layer = bpy.context.view_layer if bpy.context.scene == scene else scene.view_layers[0]
        with bpy.context.temp_override(scene=scene, view_layer=layer):
            # The original object can still hold a different keyframe's local
            # values on first evaluation of a non-active scene.
            graph = bpy.context.evaluated_depsgraph_get()
            camera = scene.camera.evaluated_get(graph)
            world = camera.matrix_world.copy()
            entry.update({'camera_type': camera.data.type,
                          'camera_transform_space': 'WORLD',
                          'camera_location': list(world.translation),
                          'camera_rotation_euler': list(world.to_euler('XYZ')),
                          'camera_matrix_world': [list(row) for row in world],
                          'camera_lens_mm': camera.data.lens,
                          'camera_shift': [camera.data.shift_x, camera.data.shift_y],
                          'camera_ortho_scale': camera.data.ortho_scale})
            result = bpy.ops.render.render(write_still=True)
        if 'FINISHED' not in result or len(samples) != 2 or any(s != requested for s in samples):
            raise RuntimeError(f'Render context changed, expected {requested}, observed {samples}')
        return samples
    finally:
        before.remove(record)
        after.remove(record)


def _selected(project, config, stage, only):
    jobs = [job for job in config.get('render_jobs', [])
            if stage == 'all' or job['kind'] == stage]
    if only is not None:
        if isinstance(only, str):
            only = [only]
        selected = set(only)
        missing = selected - {job['file'] for job in jobs}
        if missing:
            raise ValueError('No matching job in selected stage: ' + ', '.join(sorted(missing)))
        jobs = [job for job in jobs if job['file'] in selected]
    if not jobs:
        raise ValueError(f'No render_jobs match stage: {stage}')
    # Validate all selected destinations and cameras before a first render starts.
    resolved = [(job, _scene(config, job.get('scene')),
                 _path(project, job['file'])) for job in jobs]
    for job, scene, target in resolved:
        if job.get('camera') or not any(m.camera for m in scene.timeline_markers):
            _resolve_camera(scene, job.get('camera'))
        if 'frame' in job:
            limits = bpy.types.Scene.bl_rna.properties['frame_current']
            if not limits.hard_min <= job['frame'] <= limits.hard_max:
                raise ValueError('Frame exceeds this Blender version’s range')
    return resolved


def _render(project, config, stage, only, resolved, version):
    index_path = _path(project, contract.INDEX)
    index = contract.read(index_path) if index_path.exists() else {}
    log_file = (f'logs/render_{stage}.json' if only is None else
                f'logs/render_selected_{uuid.uuid4().hex}.json')
    report = {'schema_version': 1, 'created_at': _now(), 'stage': stage, 'log_file': log_file,
              'blender_version': bpy.app.version_string, 'jobs': []}
    report['blend_sha256'] = version
    gray = _gray_material() if any(job['kind'] == 'gray' for job, _, _ in resolved) else None
    for job, scene, target in resolved:
        target.parent.mkdir(parents=True, exist_ok=True)
        render = scene.render
        image_settings = render.image_settings
        saved = {'camera': scene.camera, 'frame': scene.frame_current, 'subframe': scene.frame_subframe,
                 'x': render.resolution_x,
                 'y': render.resolution_y, 'percentage': render.resolution_percentage,
                 'filepath': render.filepath, 'format': image_settings.file_format,
                 'color_mode': image_settings.color_mode, 'color_depth': image_settings.color_depth,
                 'aspect_x': render.pixel_aspect_x, 'aspect_y': render.pixel_aspect_y,
                 'extension': render.use_file_extension,
                 'use_compositing': render.use_compositing, 'use_sequencer': render.use_sequencer,
                 'file_output_nodes': [(node, node.mute) for node in _file_output_nodes(scene)],
                 'overrides': [(layer, layer.material_override) for layer in scene.view_layers]}
        entry = {'file': job['file'], 'scene': scene.name, 'camera': job.get('camera'),
                 'kind': job['kind'], 'width': job['width'], 'height': job['height'],
                 'engine': scene.render.engine, 'status': 'running', 'blend_sha256': version,
                 'job_sha256': contract.job_hash(config, job), 'started': _now()}
        bindings = [(m, m.camera) for m in scene.timeline_markers if m.camera] if job.get('camera') else []
        index[job['file']] = entry
        contract.write(index_path, index)
        started = time.monotonic()
        pending = None
        try:
            for marker, _ in bindings:
                marker.camera = None
            if 'frame' in job:
                scene.frame_set(job['frame'])
            scene.camera = _resolve_camera(scene, job.get('camera'))
            render.resolution_x, render.resolution_y = job['width'], job['height']
            render.resolution_percentage = 100
            render.pixel_aspect_x = render.pixel_aspect_y = 1
            with tempfile.NamedTemporaryFile(dir=target.parent, suffix='.png', delete=False) as output:
                pending = Path(output.name)
            render.filepath = str(pending)
            render.use_file_extension = True
            image_settings.file_format = 'PNG'
            image_settings.color_mode = 'RGBA' if render.film_transparent else 'RGB'
            image_settings.color_depth = '8'
            if job['kind'] == 'gray':
                render.use_compositing = False
                render.use_sequencer = False
                for layer in scene.view_layers:
                    layer.material_override = gray
            for node, muted in saved['file_output_nodes']:
                node.mute = True
            expected = {'scene': scene.name, 'camera': scene.camera.name, 'frame': scene.frame_current,
                        'subframe': scene.frame_subframe}
            if expected['frame'] != job.get('frame', saved['frame']):
                raise ValueError(f'Could not set requested frame: {job}')
            entry.update({'frame': scene.frame_current, 'subframe': scene.frame_subframe,
                          'color_management': {'view_transform': scene.view_settings.view_transform,
                                               'look': scene.view_settings.look,
                                               'exposure': scene.view_settings.exposure,
                                               'gamma': scene.view_settings.gamma},
                          'cycles_samples': scene.cycles.samples if render.engine == 'CYCLES' else None})
            entry['observed'] = _observed_render(scene, expected, entry)
            entry['camera_actual'] = entry['observed'][0]['camera']
            actual = contract.png_size(pending)
            entry['actual_dimensions'] = list(actual)
            if actual != (job['width'], job['height']):
                raise RuntimeError(f'Unexpected rendered dimensions: {actual}')
            entry['sha256'] = contract.digest(pending)
            pending.replace(target)
            entry['status'] = 'complete'
        except BaseException as exc:
            entry['status'] = 'failed'
            entry['error'] = f'{type(exc).__name__}: {exc}'
            raise
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)
            for layer, material in saved['overrides']:
                layer.material_override = material
            for marker, camera in bindings:
                marker.camera = camera
            if 'frame' in job:
                scene.frame_set(saved['frame'], subframe=saved['subframe'])
            scene.camera = saved['camera']
            render.resolution_x, render.resolution_y = saved['x'], saved['y']
            render.resolution_percentage = saved['percentage']
            render.filepath = saved['filepath']
            image_settings.file_format = saved['format']
            image_settings.color_mode = saved['color_mode']
            image_settings.color_depth = saved['color_depth']
            render.pixel_aspect_x, render.pixel_aspect_y = saved['aspect_x'], saved['aspect_y']
            render.use_file_extension = saved['extension']
            render.use_compositing = saved['use_compositing']
            render.use_sequencer = saved['use_sequencer']
            for node, muted in saved['file_output_nodes']:
                node.mute = muted
            entry['elapsed_seconds'] = round(time.monotonic() - started, 3)
            report['jobs'].append(entry)
            _write_json(project, log_file, report)
            contract.write(index_path, index)
    return report


def _inspect(project, config, fresh=False):
    dirty_at_entry = bpy.data.is_dirty
    loaded = Path(bpy.data.filepath) if bpy.data.filepath else None
    loaded_digest = contract.digest(loaded) if loaded and loaded.is_file() else None
    scene = _scene(config)
    subject = _subject(config, scene)
    issues = []
    bounds = None
    try:
        low, high, _ = _bounds(subject, scene)
        scale = scene.unit_settings.scale_length
        bounds = {'minimum_blender_units': list(low), 'maximum_blender_units': list(high),
                  'dimensions_blender_units': list(high - low),
                  'dimensions_mm': [v * scale * 1000 for v in high - low],
                  'scope': 'evaluated mesh vertices transformed to world space; subject_collection '
                           'in configured scene; includes evaluated mesh modifiers'}
    except ValueError as exc:
        issues.append(str(exc))
    nonfinite = []
    for obj in bpy.data.objects:
        if obj.type != 'MESH':
            continue
        count = sum(not all(math.isfinite(c) for c in vertex.co) for vertex in obj.data.vertices)
        if count:
            nonfinite.append({'object': obj.name, 'nonfinite_vertex_count': count})
    references = []
    for ref in config.get('reference_images', []):
        source = _path(project, ref['path'], must_exist=True)
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        matches = [image for image in bpy.data.images
                   if image.get('wf_reference_sha256') == digest and image.packed_file
                   and hashlib.sha256(image.packed_file.data).hexdigest() == digest]
        references.append({'path': ref['path'], 'sha256': digest,
                           'source_matches_manifest': not ref.get('sha256') or digest == ref['sha256'].lower(),
                           'packed_images': [{'name': im.name, 'packed': bool(im.packed_file),
                                              'fake_user': im.use_fake_user} for im in matches],
                           'packed_and_persistent': any(im.packed_file and im.use_fake_user for im in matches)})
    user_lights = [obj.name for obj in scene.objects
                   if obj.type == 'LIGHT' and obj.get('wf_owner') != OWNER and not obj.hide_render]
    if user_lights:
        issues.append('Existing user lights remain active; neutral rig does not replace or hide them')
    if nonfinite:
        issues.append('Non-finite mesh vertices found')
    if any(not ref['packed_and_persistent'] for ref in references):
        issues.append('Some reference images are not packed with fake-user persistence')
    subject_parts = [{'object': obj.name, 'instance': instance,
                      'world_matrix': [list(row) for row in world], 'data': obj.data.name,
                      'parent': obj.parent.name if obj.parent else None,
                      'modifiers': [modifier.name for modifier in obj.modifiers],
                      'materials': [slot.material.name for slot in obj.material_slots if slot.material]}
                     for obj, world, instance in subject]
    jobs = {}
    for job in config.get('render_jobs', []):
        sc = _scene(config, job.get('scene'))
        frame = job.get('frame', sc.frame_current)
        markers = [m for m in sc.timeline_markers if m.camera and m.frame <= frame]
        if not job.get('camera') and markers:
            camera = max(markers, key=lambda m: m.frame).camera
        else:
            camera = _resolve_camera(sc, job.get('camera'))
        jobs[job['file']] = {'scene': sc.name, 'camera': camera.name, 'frame': frame,
                             'subframe': 0.0 if 'frame' in job else sc.frame_subframe}
    deps = scene_tools.dependencies()
    if not deps['portable']:
        issues.append('Unpacked or missing dependencies. See dependencies for details.')
    report = {'schema_version': 1, 'created_at': _now(), 'blender_version': bpy.app.version_string,
              'render_index_sha256': (contract.digest(_path(project, contract.INDEX))
                                      if _path(project, contract.INDEX).is_file() else None),
              'dependencies': deps, 'jobs': jobs, 'project_sha256': contract.project_hash(config),
              'hero_camera': config.get('hero_handoff', {}).get('camera'),
              'hero_signature': scene.get('wf_hero_signature'), 'project_id': scene.get('wf_project_id'),
              'loaded_blend': bpy.data.filepath, 'loaded_blend_sha256': loaded_digest,
              'background_process': bpy.app.background,
              'fresh_background': bool(fresh and bpy.app.background and loaded and
                                       loaded.resolve() == _path(project, config['blend_file'])), 'in_memory_dirty': dirty_at_entry,
              'subject_collection': config['subject_collection'],
              'subject_object_count': len(subject), 'subject_parts': subject_parts,
              'scene_count': len(bpy.data.scenes),
              'scenes': [{'name': sc.name, 'object_count': len(sc.objects),
                          'camera': sc.camera.name if sc.camera else None,
                          'unit_system': sc.unit_settings.system,
                          'unit_scale_length': sc.unit_settings.scale_length} for sc in bpy.data.scenes],
              'configured_scene': scene.name, 'configured_unit_scale_length': config.get('unit_scale_length', 1),
              'actual_unit_scale_length': scene.unit_settings.scale_length,
              'unit_scale_matches_manifest': math.isclose(scene.unit_settings.scale_length,
                                                          config.get('unit_scale_length', 1), rel_tol=1e-6),
              'bounds': bounds, 'cameras': [{'name': obj.name, 'type': obj.data.type}
                                           for obj in bpy.data.objects if obj.type == 'CAMERA'],
              'nonfinite_meshes': nonfinite, 'references': references,
              'existing_active_user_lights': user_lights, 'issues': issues,
              'visual_similarity': 'not assessed; requires independent image comparison'}
    _write_json(project, 'logs/blender_inspection.json', report)
    return report


def run(project_dir, action, stage='all', overwrite_derived=False, only=None, *, _fresh_cli=False):
    """Run explicitly requested work; inspect never edits or saves the blend.

    prepare/render save only config.blend_file, never an unmarked loaded source.
    Existing derived files require explicit overwrite_derived=True on every run.
    render always restores material overrides and scene render settings, including
    when the renderer fails. It intentionally preserves existing beauty overrides.
    """
    project = Path(project_dir).expanduser().resolve()
    if not project.is_dir():
        raise FileNotFoundError(project)
    if action not in {'prepare', 'render', 'inspect'}:
        raise ValueError('action must be prepare, render or inspect')
    if stage not in {'gray', 'beauty', 'all'}:
        raise ValueError('stage must be gray, beauty or all')
    if only is not None and action != 'render':
        raise ValueError('only applies to render jobs')
    if action == 'inspect' and (project / 'project.json').is_file():
        # A failed attempt must not leave a previous success looking current.
        _write_json(project, contract.INSPECTION, {'status': 'incomplete', 'started': _now()})
    config = _config(project)
    if action == 'inspect':
        return _inspect(project, config, _fresh_cli)
    # Refuse accidental overwrites before changing anything in memory.
    target = _check_derived(project, config, overwrite_derived)
    if action == 'prepare':
        if config.get('hero_handoff'):
            raise ValueError('Preserve the matched hero rig. Skip prepare for a handoff.')
        scene_tools.pack_images()
        scene = _scene(config)
        subject = _subject(config, scene)
        low, high, corners = _bounds(subject, scene)
        center, diameter = (low + high) / 2, max(high - low)
        scene.unit_settings.system = 'METRIC'
        scene.unit_settings.scale_length = config.get('unit_scale_length', 1)
        rig = _rig_collection(scene)
        for name, direction in CAMERAS.items():
            matching_jobs = [job for job in config.get('render_jobs', [])
                             if job.get('camera') == name and job.get('scene', scene.name) == scene.name]
            sizes = [(job['width'], job['height']) for job in matching_jobs] or [(1200, 1200)]
            fit_scales = []
            for size in sizes:
                camera = _camera(scene, rig, name, direction, center, diameter, corners, size)
                fit_scales.append(camera.data.ortho_scale)
            camera.data.ortho_scale = max(fit_scales)
        _neutral_lights(scene, rig, center, diameter)
        _gray_material()
        references = _pack_references(project, config)
        scene.camera = _resolve_camera(scene, 'WF Hero')
        _save_derived(project, config, target)
        report = {'schema_version': 1, 'created_at': _now(), 'action': 'prepare',
                  'blend_file': str(target), 'references': references,
                  'note': 'Model transforms and user objects preserved; auto cameras are a starting point, '
                          'not an inferred match to the reference photograph.'}
        _write_json(project, 'logs/prepare.json', report)
        _inspect(project, config)
        return report
    resolved = _selected(project, config, stage, only)
    # Python edits need not set is_dirty. Only a pristine background invocation can
    # reuse saved bytes. In-process build scripts and MCP save before rendering.
    clean = (_fresh_cli and bpy.app.background and bpy.data.filepath and
             Path(bpy.data.filepath).resolve() == target and config.get('project_id') and
             _scene(config).get('wf_project_id') == config['project_id'] and
             scene_tools.dependencies()['portable'])
    if clean:
        references = config['reference_images']
    else:
        scene_tools.pack_images()
        references = _pack_references(project, config)
        _save_derived(project, config, target)
    version = contract.digest(target)
    report = _render(project, config, stage, only, resolved, version)
    if contract.digest(target) != version:
        raise RuntimeError('Derived blend changed during rendering')
    report['references'] = references
    _write_json(project, report['log_file'], report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', required=True)
    parser.add_argument('--action', required=True, choices=['prepare', 'render', 'inspect'])
    parser.add_argument('--stage', default='all', choices=['gray', 'beauty', 'all'])
    parser.add_argument('--overwrite-derived', action='store_true')
    parser.add_argument('--only', action='append', help='Render exactly this manifest file (repeatable).')
    arguments = sys.argv[sys.argv.index('--') + 1:] if '--' in sys.argv else []
    args = parser.parse_args(arguments)
    prefix = sys.argv[1:sys.argv.index('--')]
    # Explicit allowlist: no earlier Python, frame setters, render actions, or startup scripts.
    valid = {'-b', '--background', '--factory-startup', '--disable-autoexec', '-noaudio'}
    i = 0
    while i < len(prefix):
        arg = prefix[i]
        if arg in valid or (bpy.data.filepath and Path(arg).resolve() == Path(bpy.data.filepath).resolve()):
            i += 1
        elif arg in ('-t', '--threads') and i + 1 < len(prefix):
            i += 2
        elif arg == '--python-exit-code' and i + 1 < len(prefix) and prefix[i + 1] != '0':
            i += 2
        else:
            break
    fresh = (len(prefix) == i + 2 and prefix[i] in ('-P', '--python') and
             Path(prefix[i + 1]).resolve() == Path(__file__).resolve() and not bpy.data.is_dirty)
    result = run(args.project, args.action, args.stage, args.overwrite_derived, args.only,
                 _fresh_cli=fresh)
    if args.action == 'inspect' and not result['fresh_background']:
        raise ValueError('Run inspect alone in a fresh background process on project.blend_file')
    print('WORKFLOW_RESULT ' + json.dumps(result, ensure_ascii=False, allow_nan=False))


if __name__ == '__main__':
    try:
        main()
    except Exception:
        # Some Blender invocations otherwise report zero after a Python failure.
        if not bpy.app.background:
            raise
        import traceback
        traceback.print_exc()
        raise SystemExit(1)
