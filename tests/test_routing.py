from contextlib import redirect_stdout, redirect_stderr
import hashlib
import importlib.util
import io
from unittest.mock import patch
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


SCRIPTS = Path(__file__).resolve().parents[1] / "skill/scripts"


SPEC = importlib.util.spec_from_file_location("project_workflow", SCRIPTS / "project_workflow.py")
workflow = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(workflow)


def cli(script, *args, stdin="", env=None):
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(SCRIPTS / script), *args],
        input=stdin, capture_output=True, encoding="utf-8", env=env,
    )


class RouteTests(unittest.TestCase):
    def test_goals(self):
        cases = [
            ({}, "hero"), ({"views": 3}, "asset"), ({"goal": "hero", "views": 3}, "hero"),
            ({"goal": "asset"}, "asset"), ({"goal": "both"}, "hero_then_asset"),
        ]
        for flag in ("orbit", "animation", "reusable", "full_editable"):
            cases.extend([({flag: True}, "asset"), ({"goal": "hero", flag: True}, "hero_then_asset")])
        for request, expected in cases:
            with self.subTest(request=request):
                result = cli("route_blender.py", stdin=json.dumps(request))
                self.assertEqual(result.returncode, 0, result.stderr)
                output = json.loads(result.stdout)
                self.assertEqual(output["route"], expected)
                self.assertTrue(output["reason"])

    def test_missing_companion_and_explicit_local_execution(self):
        with TemporaryDirectory() as tmp:
            env = {**os.environ, "CODEX_HOME": tmp, "HOME": tmp, "USERPROFILE": tmp}
            for options in (["--skills-dir", tmp], ["--local-only"]):
                result = cli("route_blender.py", *options, stdin='{"goal":"both"}', env=env)
                output = json.loads(result.stdout)
                self.assertEqual(output["route"], "hero_then_asset")
                self.assertEqual(output["steps"], [{"phase": phase, "skill": "photo-to-blender"}
                                                    for phase in ("hero", "asset")])
            peer = Path(tmp) / "skills/blender-reference-rebuild/SKILL.md"
            peer.parent.mkdir(parents=True)
            peer.write_text("---\nname: blender-reference-rebuild\n---\n", encoding="utf-8")
            for bad in ("", "   ", peer.read_text(), "---\nname: other\ndescription: bad\n---\nBody"):
                peer.write_text(bad, encoding="utf-8")
                invalid = cli("route_blender.py", "--skills-dir", tmp + "/skills", stdin='{"goal":"both"}', env=env)
                self.assertEqual(json.loads(invalid.stdout)["steps"][0]["skill"], "photo-to-blender")
            peer.write_text("---\nname: blender-reference-rebuild\ndescription: match a view\n---\n# Hero\n")
            paired = cli("route_blender.py", stdin='{"goal":"both"}', env=env)
            self.assertEqual(json.loads(paired.stdout)["steps"][0]["skill"], "blender-reference-rebuild")
            self.assertEqual(Path(json.loads(paired.stdout)["hero_entry"]), peer)
            local = cli("route_blender.py", "--local-only", stdin='{"goal":"both"}', env=env)
            self.assertEqual(json.loads(local.stdout)["steps"][0]["skill"], "photo-to-blender")

    def test_invalid_requests(self):
        for raw in ("", "null", "[]", '{"views":0}', '{"views":true}', '{"orbit":"false"}',
                    '{"goals":"asset"}', '{"goal":"other"}', "{bad json"):
            with self.subTest(raw=raw):
                result = cli("route_blender.py", stdin=raw)
                self.assertEqual(result.returncode, 2)
                self.assertTrue(json.loads(result.stderr)["error"])
                self.assertFalse(result.stdout)


class HandoffTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("reference", "analysis", "scene"):
            (self.root / name).mkdir()
        (self.root / "reference/original.png").write_bytes(b"ref")
        digest = hashlib.sha256(b"ref").hexdigest()
        manifest = {"source": {"copiedPath": "reference/original.png", "sha256": digest},
                    "target": {"primaryCrop": "reference/original.png", "sha256": digest}}
        (self.root / "analysis/reference-manifest.json").write_text(json.dumps(manifest))
        (self.root / "analysis/active-state.json").write_text('{"topMismatches":["edge"]}')
        (self.root / "scene/accepted.blend").write_bytes(b"source fixture")

    def adopt(self, source="scene/accepted.blend", reason="Verified legacy preview"):
        args = ["adopt-hero", "--project", str(self.root), "--blend-source", source,
                "--camera", "Locked", "--scene", "Scene", "--subject-collection", "PARTS",
                "--unit-scale-length", "1", "--selection-reason", reason]
        # Metadata-only unit test. The independent Blender test uses real checkpoints.
        out, err = io.StringIO(), io.StringIO()
        probe = {"checkpoint": {"camera": "Locked"}, "dependencies": {}}
        with patch.object(workflow, "blender_probe", return_value=probe), redirect_stdout(out), redirect_stderr(err):
            code = workflow.main(args)
        return subprocess.CompletedProcess(args, code, out.getvalue(), err.getvalue())

    def test_unlocked_checkpoint_needs_a_recorded_reason(self):
        self.assertEqual(self.adopt(reason="").returncode, 2)
        self.assertFalse((self.root / "project.json").exists())
        self.assertEqual(self.adopt().returncode, 0)
        handoff = json.loads((self.root / "project.json").read_bytes())["hero_handoff"]
        self.assertEqual(handoff["status"], "unverified")
        self.assertIn("preview", handoff["selection_reason"])

    def test_partial_or_changed_seal_never_downgrades_to_legacy(self):
        state = self.root / "analysis/active-state.json"
        for item in ({"heroHashes": {}}, {"heroEvidence": []},
                     {"heroStatus": "passed", "heroHashes": {"scene/accepted.blend": "0" * 64},
                      "heroEvidence": ["scene/accepted.blend"], "lockedCandidate": "scene/accepted.blend",
                      "bestRender": "a.png", "heroReport": "report.md", "lockedMetrics": "metrics.json"}):
            state.write_text(json.dumps(item))
            self.assertEqual(self.adopt().returncode, 2)
            self.assertFalse((self.root / "project.json").exists())

    def test_invalid_reference_hash_cannot_be_adopted(self):
        manifest = self.root / "analysis/reference-manifest.json"
        data = json.loads(manifest.read_bytes())
        data["target"]["sha256"] = None
        manifest.write_text(json.dumps(data))
        self.assertEqual(self.adopt().returncode, 2)
        self.assertFalse((self.root / "project.json").exists())

    def test_handoff_preserves_notes_and_baseline(self):
        (self.root / "reviews").mkdir()
        review = self.root / "reviews/review.json"
        review.write_text('{"status":"pending","notes":["curated"]}')
        result = self.adopt()
        self.assertEqual(result.returncode, 0, result.stderr)
        config_path = self.root / "project.json"
        config = json.loads(config_path.read_bytes())
        self.assertEqual(config["hero_handoff"]["camera"], "Locked")
        self.assertEqual(config["source_blend"], "scene/accepted.blend")
        self.assertFalse((self.root / config["blend_file"]).exists())
        self.assertEqual(json.loads(review.read_bytes())["notes"], ["curated"])
        self.assertEqual(json.loads((self.root / "brief.json").read_bytes())["priorities"], ["edge"])
        prior = config_path.read_bytes()
        self.assertNotEqual(self.adopt().returncode, 0)
        self.assertEqual(config_path.read_bytes(), prior)

    def test_handoff_rejects_exterior_path_and_changed_source(self):
        self.assertNotEqual(self.adopt("../outside.blend").returncode, 0)
        (self.root / "reference/original.png").write_bytes(b"changed")
        self.assertNotEqual(self.adopt().returncode, 0)
        self.assertFalse((self.root / "project.json").exists())
        self.assertFalse((self.root / "brief.json").exists())

    def test_windows_reference_and_missing_optional_metrics(self):
        manifest = self.root / "analysis/reference-manifest.json"
        data = json.loads(manifest.read_bytes())
        data["source"]["copiedPath"] = "reference\\original.png"
        manifest.write_text(json.dumps(data))
        (self.root / "analysis/active-state.json").write_text('{"lockedMetrics":"qa/missing.json"}')
        result = self.adopt()
        self.assertEqual(result.returncode, 0, result.stderr)
        config = json.loads((self.root / "project.json").read_bytes())
        self.assertEqual(config["reference_images"][0]["path"], "reference/original.png")
        self.assertNotIn("locked_metrics", config["hero_handoff"])
        self.assertEqual(json.loads((self.root / "reviews/review.json").read_bytes())["status"], "pending")
