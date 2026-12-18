"""Portable adversarial fixtures for the delivery and evidence contract."""
import itertools
import json
from pathlib import Path
import runpy
import struct
import tempfile
import unittest
from unittest.mock import patch
import zipfile
import zlib

SCRIPTS = Path(__file__).resolve().parents[1] / "skill" / "scripts"
delivery = runpy.run_path(str(SCRIPTS / "deliver_workflow.py"))
contract = delivery["contract"]
deliver = delivery["deliver"]
route = runpy.run_path(str(SCRIPTS / "route_blender.py"))["select_route"]


def chunk(tag, data):
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))


def png(value=42, *, raw=None, stream=None):
    head = struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0)
    if raw is None:
        raw = (b"\x00" + bytes([value]) * 48) * 16
    if stream is None:
        stream = zlib.compress(raw)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(b"IDAT", stream) + chunk(b"IEND", b"")


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.name = "renders/hero.png"
        self.render = self.root / self.name
        self.render.parent.mkdir()
        self.render.write_bytes(png())
        self.job = dict(file=self.name, scene="Scene", camera="Cam", kind="beauty", frame=2, width=16, height=16)
        self.blend = self.root / "target.blend"
        self.blend.write_bytes(b"derived fixture")
        self.ref = self.root / "source.png"
        self.ref.write_bytes(png(1))
        reference = dict(path=self.ref.name, sha256=contract.digest(self.ref))
        self.config = dict(schema_version=1, title="Example", reference_images=[reference],
                           project_id="fixture", blend_file=self.blend.name, scene="Scene",
                           subject_collection="Product", unit_scale_length=1, render_jobs=[self.job])
        self.write("project.json", self.config)
        self.write("brief.json", {})
        self.review = dict(status="reviewed", observations=["Synthetic fixture"], evidence=["source.png"])
        self.write(contract.REVIEW, self.review)
        version = contract.digest(self.blend)
        context = dict(frame=2, subframe=0, scene="Scene", camera="Cam")
        self.checked = dict(loaded_blend_sha256=version, project_sha256=contract.project_hash(self.config),
                            project_id="fixture", hero_signature=contract.fingerprint(None),
                            fresh_background=True, in_memory_dirty=False, nonfinite_meshes=[],
                            unit_scale_matches_manifest=True, subject_object_count=1, bounds={"dimensions_mm": [20, 20, 20]},
                            dependencies={"portable": True}, jobs={self.name: context},
                            references=[dict(reference, source_matches_manifest=True, packed_and_persistent=True)])
        self.write(contract.INSPECTION, self.checked)
        self.record = dict(file=self.name, status="complete", job_sha256=contract.job_hash(self.config, self.job),
                           sha256=contract.digest(self.render), actual_dimensions=[16, 16], camera_actual="Cam",
                           scene="Scene", frame=2, observed=[context, context], blend_sha256=version)
        self.write(contract.INDEX, {self.name: self.record})
        self.checked['render_index_sha256'] = contract.digest(self.root / contract.INDEX)
        self.write(contract.INSPECTION, self.checked)
        deliver(self.root, record_review=True)

    def write(self, name, data):
        contract.write(self.root / name, data)

    def test_route_matrix(self):
        flags = ("orbit", "animation", "reusable", "full_editable")
        for goal, views, values in itertools.product(("auto", "asset", "hero", "both"), (1, 2, 4),
                                                     itertools.product((False, True), repeat=4)):
            request = dict(zip(flags, values), goal=goal, views=views)
            expected = {
                "hero": "hero_then_asset" if any(values) else "hero",
                "both": "hero_then_asset", "asset": "asset",
                "auto": "asset" if views > 1 or any(values) else "hero",
            }
            self.assertEqual(route(request)[0], expected[goal], request)

    def test_png_rejects_truncation_crc_zlib_wrong_rows_filters_and_extra_data(self):
        data = png()
        row = b"\x00" * 49
        compressed = zlib.compress(row * 16)
        for bad in (data[:24], data[:-1], data[:-1] + b"\x00", data + b"\x00", png(raw=row * 15),
                    png(raw=row * 17), png(raw=b"\x05" + row[1:] + row * 15), png(stream=b"bad"),
                    png(stream=compressed[:-1]), png(stream=compressed + compressed)):
            self.render.write_bytes(bad)
            with self.assertRaises(ValueError):
                contract.png_size(self.render)
            with self.assertRaises(ValueError):
                deliver(self.root, draft=True)

    def test_same_size_swap_cannot_be_reapproved(self):
        self.render.write_bytes(png(100))
        for bind in (True, False):
            with self.assertRaisesRegex(ValueError, "render evidence"):
                deliver(self.root, record_review=bind)

    def test_review_scope_and_manifest_changes(self):
        for field, value in (("camera", "bad"), ("frame", 333), ("scene", "B"), ("kind", "gray")):
            self.write("project.json", dict(self.config, render_jobs=[dict(self.job, **{field: value})]))
            with self.assertRaises(ValueError):
                deliver(self.root)
        for field, value in (("scene", "B"), ("unit_scale_length", .0001), ("subject_collection", "wrong")):
            self.write("project.json", dict(self.config, **{field: value}))
            with self.assertRaises(ValueError):
                deliver(self.root)
        self.write("project.json", self.config)
        for changes in (dict(status="pending"), dict(blockers=["bad"]), dict(evidence=["missing"]),
                        dict(remaining_differences=["additional change"])):
            self.write(contract.REVIEW, dict(self.review, **changes))
            with self.assertRaises(ValueError):
                deliver(self.root)

    def test_aliases_invalid_dimensions_and_baseline(self):
        baseline = self.root / "base.png"
        baseline.write_bytes(png())
        for name in ("BASE.PNG", "renders/../base.png", "C:\\source.png", "/base.png", "renders\\hero.png"):
            cfg = dict(self.config, baseline_image="base.png", render_jobs=[self.job, dict(self.job, file=name)])
            self.write("project.json", cfg)
            with self.assertRaises(ValueError):
                contract.load_project(self.root)
        for bad in (dict(width=True), dict(frame=1.2), dict(height=0), dict(kind="final"), dict(camera=1)):
            self.write("project.json", dict(self.config, render_jobs=[dict(self.job, **bad)]))
            with self.assertRaises(ValueError):
                contract.load_project(self.root)

    def test_cross_version_requires_individual_review_with_evidence(self):
        self.blend.write_bytes(b"changed material")
        self.checked["loaded_blend_sha256"] = contract.digest(self.blend)
        self.write(contract.INSPECTION, self.checked)
        for reuse, reason in (([], ""), ([self.name], ""), (["unknown"], "irrelevant")):
            with self.assertRaises(ValueError):
                deliver(self.root, record_review=True, reuse=reuse, reason=reason)
        deliver(self.root, record_review=True, reuse=[self.name], reason="Unused material only")
        result = deliver(self.root)
        with zipfile.ZipFile(result["archive"]) as archive:
            self.assertIsNone(archive.testzip())
            self.assertIn(self.name, json.loads(archive.read(contract.SCOPE))["reused"])

    def test_failed_job_observed_mismatch_and_missing_dependencies(self):
        for changes in (dict(status="failed"), dict(observed=[]), dict(camera_actual="wrong")):
            self.write(contract.INDEX, {self.name: dict(self.record, **changes)})
            self.write(contract.INSPECTION, dict(self.checked, render_index_sha256=contract.digest(self.root / contract.INDEX)))
            with self.assertRaises(ValueError):
                deliver(self.root, record_review=True)
        self.write(contract.INDEX, {self.name: self.record})
        for changes in (dict(fresh_background=False), dict(dependencies={"portable": False})):
            self.write(contract.INSPECTION, dict(self.checked, **changes))
            with self.assertRaises(ValueError):
                deliver(self.root)

    def test_old_python_fails_before_writes(self):
        with patch("sys.version_info", (3, 9)):
            with self.assertRaisesRegex(ValueError, "3.11"):
                deliver(self.root)
        self.assertFalse((self.root / "delivery").exists())
