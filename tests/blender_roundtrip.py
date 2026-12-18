"""Opt-in Blender regression. Run with Python 3.11+, Pillow and BLENDER_EXE set."""
from pathlib import Path
import sys


def build_fixture(root):
    import bpy
    from mathutils import Vector

    scene = bpy.context.scene
    scene.render.engine = 'CYCLES'
    scene.cycles.samples = 2
    scene.cycles.device = 'CPU'
    scene.cycles.use_denoising = False
    scene.render.film_transparent = True
    scene.render.resolution_percentage = 100
    scene.render.resolution_x = scene.render.resolution_y = 96
    scene.unit_settings.scale_length = 1
    cube = bpy.data.objects['Cube']
    cube.scale = (0.5, 0.2, 0.7)
    source = bpy.data.collections.new('Editable')
    source.objects.link(cube)
    for collection in list(cube.users_collection):
        if collection != source:
            collection.objects.unlink(cube)
    assembly = bpy.data.collections.new('Assembly')
    scene.collection.children.link(assembly)
    # Blender may expose each text object again as its generated mesh.
    # Retain a real text object and both of its collection placements.
    legend = bpy.data.objects.new('Legend', bpy.data.curves.new('Label', 'FONT'))
    legend.data.body = 'ON'
    legend.scale = (.04,) * 3
    source.objects.link(legend)
    assembly.objects.link(legend)
    for i, x in enumerate((-0.8, 0.8)):
        empty = bpy.data.objects.new('Instance' + str(i), None)
        empty.instance_type = 'COLLECTION'
        empty.instance_collection = source
        empty.location.x = x
        assembly.objects.link(empty)
    material = bpy.data.materials.new("Texture")
    material.use_nodes = True
    tree = material.node_tree
    image = tree.nodes.new('ShaderNodeTexImage')
    image.image = bpy.data.images.load(str(root / 'textures/label.png'))
    tree.links.new(image.outputs['Color'], tree.nodes.get('Principled BSDF').inputs['Base Color'])
    cube.data.materials.clear()
    cube.data.materials.append(material)
    camera = scene.camera
    camera.name = "Front"
    other = camera.copy()
    other.data = camera.data.copy()
    other.name = "Side"
    scene.collection.objects.link(other)
    for obj, position in ((camera, (0, -6, 1)), (other, (6, 0, 1))):
        obj.location = position
        obj.rotation_euler = (-Vector(position)).to_track_quat('-Z', 'Y').to_euler()
        obj.data.type = 'ORTHO'
        obj.data.ortho_scale = 4
    scene.frame_set(2)
    scene.camera = camera
    scene.render.filepath = str(root / 'renders/winner.png')
    bpy.ops.render.render(write_still=True)
    for frame, cam in ((1, camera), (2, other)):
        scene.timeline_markers.new(f'cut_{frame}', frame=frame).camera = cam
    scene.frame_set(1, subframe=.125)
    scene.camera = camera
    # A second scene shares the assembly but has its own animated camera.
    # A render(scene=...) from the first scene can silently inherit 1 + .125.
    studio = bpy.data.scenes.new('Studio')
    studio.collection.children.link(assembly)
    studio.render.engine = 'CYCLES'
    studio.cycles.device = 'CPU'
    studio.cycles.samples = 2
    studio.cycles.use_denoising = False
    studio.render.film_transparent = True
    orbit = camera.copy()
    orbit.name = 'Orbit'
    studio.collection.objects.link(orbit)
    mount = bpy.data.objects.new('Camera mount', None)
    studio.collection.objects.link(mount)
    mount.location.x = 1
    orbit.parent = mount
    studio.camera = orbit
    for frame, position in enumerate(((0, -6, 1), (4, -4, 1), (6, 0, 1)), 1):
        orbit.location = Vector(position) - mount.location
        orbit.rotation_euler = (-Vector(position)).to_track_quat('-Z', 'Y').to_euler()
        for path in ('location', 'rotation_euler'):
            orbit.keyframe_insert(data_path=path, frame=frame)
    studio.frame_set(1)
    image.image.filepath = '//../textures/label.png'
    bpy.ops.wm.save_as_mainfile(filepath=str(root / 'scene/source.blend'), relative_remap=False)


def run():
    import hashlib
    import json
    import os
    import subprocess
    from tempfile import TemporaryDirectory
    import zipfile
    from PIL import Image
    scripts = Path(__file__).resolve().parents[1] / 'skill/scripts'
    blender = [os.environ.get('BLENDER_EXE', 'blender'), '-b', '--factory-startup', '--disable-autoexec',
               '-noaudio', '-t', '2', '--python-exit-code', '1']

    def command(*args, expect=0):
        completed = subprocess.run(list(map(str, args)), capture_output=True, encoding='utf-8', errors='replace')
        if completed.returncode != expect:
            raise AssertionError(f'{args}: exit {completed.returncode}\n{completed.stdout}\n{completed.stderr}')
        return completed.stdout

    def inspect(folder, *options, expect=0):
        command(*blender, folder / 'model/asset_v001.blend', '--python', scripts / 'blender_workflow.py',
                '--', '--action', 'inspect', '--project', folder, *options, expect=expect)

    def render(folder, blend, *options, expect=0):
        command(*blender, folder / blend, '--python', scripts / 'blender_workflow.py',
                '--', '--action', 'render', '--project', folder, *options, expect=expect)

    def delivery(folder, *options, expect=0):
        return command(sys.executable, scripts / 'deliver_workflow.py', '--project', folder, *options, expect=expect)

    def sha(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def rgba(path):
        with Image.open(path) as im:
            return im.convert('RGBA').tobytes()

    with TemporaryDirectory(prefix='photo-blender-') as tmp:
        root = Path(tmp).resolve()
        for name in ['analysis', 'textures', 'reference', 'scene', 'qa', 'renders']:
            (root / name).mkdir()
        Image.new('RGB', (32, 32), '#53d2a6').save(root / 'textures/label.png')
        command(*blender, '--python', Path(__file__).resolve(), '--', root)
        locked = root / 'renders/winner.png'
        original = root / 'reference/photo.png'
        original.write_bytes(locked.read_bytes())
        manifest = {'source': {'copiedPath': 'reference/photo.png', 'sha256': sha(original)},
                    'target': {'primaryCrop': 'reference/photo.png', 'sha256': sha(original)}}
        state = {'cameraLocked': True, 'lockedCandidate': 'scene/source.blend', 'bestRender': 'renders/winner.png',
                 'camera': 'Front', 'subjectCollection': 'Assembly', 'scaleLength': 1}
        (root / 'analysis/reference-manifest.json').write_text(json.dumps(manifest))
        (root / 'analysis/active-state.json').write_text(json.dumps(state))
        (root / 'qa/report.md').write_text('final result: blocked\n')
        before = sha(root / 'scene/source.blend')
        args = [sys.executable, scripts / 'project_workflow.py', 'adopt-hero', '--project', root,
                '--blend-source', 'scene/source.blend', '--scene', 'Scene', '--unit-scale-length', '1',
                '--subject-collection', 'Assembly', '--camera']
        command(*args, 'Missing', '--selection-reason', 'Invalid camera test', expect=2)
        assert not (root / 'project.json').exists()
        command(*args, 'Front')
        config = json.loads((root / 'project.json').read_text())
        config['render_jobs'] = [dict(file=f'renders/{name}.png', width=96, height=96, frame=2,
                                      kind='beauty', **({'camera': name} if name != 'Auto' else {}))
                                 for name in ('Front', 'Side', 'Auto')]
        turns = [dict(file=f'renders/turn{i}.png', width=96, height=96, frame=i,
                      kind='beauty', scene='Studio', camera='Orbit') for i in (1, 2, 3)]
        config['render_jobs'].extend(turns)
        job = config['render_jobs'][0]
        job['file'] = 'renders/winner.png'
        (root / 'project.json').write_text(json.dumps(config))
        render(root, config['source_blend'], expect=1)
        assert sha(locked) == sha(original) and not (root / config['blend_file']).exists()
        job['file'] = 'renders/Front.png'
        (root / 'project.json').write_text(json.dumps(config))
        render(root, config['source_blend'])
        assert sha(root / 'scene/source.blend') == before
        assert rgba(locked) == rgba(root / job['file'])
        assert rgba(locked) != rgba(root / 'renders/Side.png') == rgba(root / 'renders/Auto.png')
        index = json.loads((root / 'logs/render_index.json').read_text())
        assert [index[j['file']]['camera_actual'] for j in config['render_jobs']] == [
            'Front', 'Side', 'Side', 'Orbit', 'Orbit', 'Orbit']
        assert len({rgba(root / j['file']) for j in turns}) == 3
        for j, x in zip(turns, (0, 4, 6)):
            record = index[j['file']]
            expected = dict(frame=j['frame'], subframe=0.0, scene='Studio', camera='Orbit')
            assert record['observed'] == [expected, expected]
            assert abs(record['camera_matrix_world'][0][3] - x) < 1e-5
            assert abs(record['camera_location'][0] - x) < 1e-5
        inspect(root)
        checked = json.loads((root / 'logs/blender_inspection.json').read_text())
        parts = checked['subject_parts']
        assert checked['subject_object_count'] == 5, [p['object'] for p in parts]
        assert {p['instance']['root'] for p in parts if p['object'] == 'Cube'} == {'Instance0', 'Instance1'}
        assert {p['instance']['root'] if p['instance'] else None for p in parts
                if p['object'] == 'Legend'} == {None, 'Instance0', 'Instance1'}
        assert abs(checked['bounds']['dimensions_mm'][0] - 2600) < .01
        assert checked['dependencies']['portable']
        delivery(root, '--record-review', expect=1)
        (root / 'reviews/review.json').write_text(json.dumps({'status': 'reviewed', 'evidence': ['qa/report.md'],
            'observations': ['Synthetic regression fixture. The historical view remains blocked.']}))
        delivery(root, '--record-review')
        result = json.loads(delivery(root))
        assert result['hero_status'] == 'blocked'
        out = root / 'recipient'
        with zipfile.ZipFile(result['archive']) as z:
            assert z.testzip() is None
            z.extractall(out)
        assert not (out / 'scene/source.blend').exists() and 'blocked' in (out / 'index.html').read_text()
        (root / 'textures/label.png').unlink()
        inspect(out)
        unchanged = (out / 'renders/Side.png').stat().st_mtime_ns
        render(out, config['blend_file'], '--only', job['file'], '--overwrite-derived')
        assert unchanged == (out / 'renders/Side.png').stat().st_mtime_ns
        assert rgba(locked) == rgba(out / job['file'])
        middle = turns[1]['file']
        rest = {j['file']: (sha(out / j['file']), (out / j['file']).stat().st_mtime_ns)
                for j in config['render_jobs'] if j['file'] != middle}
        (out / middle).unlink()
        render(out, config['blend_file'], '--only', middle, '--overwrite-derived')
        assert rgba(out / middle) == rgba(root / middle)
        rerendered = json.loads((out / 'logs/render_index.json').read_text())[middle]
        for field in ('camera_matrix_world', 'camera_location', 'camera_rotation_euler', 'observed'):
            assert rerendered[field] == index[middle][field]
        assert all((sha(out / name), (out / name).stat().st_mtime_ns) == snapshot
                   for name, snapshot in rest.items())
        inspect(out)
        delivery(out, expect=1)
        delivery(out, '--record-review')
        delivery(out)
        print('Verified Blender checkpoints, cuts, multi-scene animation, instances, packed texture, ZIP move and selected rerender.')


if __name__ == '__main__':
    if 'bpy' in sys.modules:
        build_fixture(Path(sys.argv[-1]))
    else:
        run()
