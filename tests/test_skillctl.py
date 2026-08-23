from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import skillctl


SKILL_TEMPLATE = """---
name: {name}
description: Test skill {name}.
---

# {name}
"""


class SkillCtlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.source = self.root / "sources" / "demo"
        self.target = self.root / "agent-skills"
        self.manifest_path = self.root / "manifest.json"
        self.state_path = self.root / ".skillctl" / "state.json"
        self._create_skill("one")
        self._create_skill("two")
        self.manifest = {
            "schemaVersion": 1,
            "statePath": ".skillctl/state.json",
            "targets": {
                "test": {"path": str(self.target), "enabled": True}
            },
            "sources": {
                "demo": {
                    "path": "sources/demo",
                    "url": "https://example.invalid/demo.git",
                    "branch": "main",
                    "catalog": {"type": "scan", "roots": ["skills"]},
                }
            },
            "collections": [
                {
                    "id": "engineering/demo",
                    "source": "demo",
                    "include": "all",
                    "exclude": [],
                }
            ],
        }
        self._write_manifest()

    def tearDown(self) -> None:
        if self.manifest_path.exists() and self.state_path.exists():
            manifest = skillctl.load_manifest(self.manifest_path)
            try:
                skillctl.clean_links(manifest, self.manifest_path, "test", False)
            except skillctl.SkillCtlError:
                pass
        self.temporary.cleanup()

    def _create_skill(self, name: str) -> Path:
        directory = self.source / "skills" / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(
            SKILL_TEMPLATE.format(name=name), encoding="utf-8"
        )
        return directory

    def _write_manifest(self) -> None:
        self.manifest_path.write_text(
            json.dumps(self.manifest, indent=2) + "\n", encoding="utf-8"
        )

    def test_catalog_discovers_all_skills(self) -> None:
        loaded = skillctl.load_manifest(self.manifest_path)
        catalog = skillctl.build_catalog(loaded, self.manifest_path)
        self.assertEqual(["one", "two"], [item.name for item in catalog])

    def test_sync_removes_only_stale_managed_link(self) -> None:
        loaded = skillctl.load_manifest(self.manifest_path)
        self.assertEqual(0, skillctl.sync_links(loaded, self.manifest_path, "test"))
        self.assertTrue(skillctl.is_link(self.target / "one"))
        self.assertTrue(skillctl.is_link(self.target / "two"))

        loaded["collections"][0]["exclude"] = ["skills/two"]
        skillctl.write_json_atomic(self.manifest_path, loaded)
        loaded = skillctl.load_manifest(self.manifest_path)
        self.assertEqual(0, skillctl.sync_links(loaded, self.manifest_path, "test"))

        self.assertTrue(skillctl.is_link(self.target / "one"))
        self.assertFalse(skillctl.path_lexists(self.target / "two"))
        self.assertTrue((self.source / "skills" / "two" / "SKILL.md").is_file())

    def test_sync_refuses_real_destination_directory(self) -> None:
        conflict = self.target / "one"
        conflict.mkdir(parents=True)
        loaded = skillctl.load_manifest(self.manifest_path)
        with self.assertRaises(skillctl.SkillCtlError):
            skillctl.sync_links(loaded, self.manifest_path, "test")
        self.assertTrue(conflict.is_dir())
        self.assertFalse(skillctl.is_link(conflict))

    def test_disable_and_enable_are_persisted_in_manifest(self) -> None:
        loaded = skillctl.load_manifest(self.manifest_path)
        disabled = skillctl.set_skill_disabled(
            loaded, self.manifest_path, "two", True
        )
        self.assertEqual("two", disabled.name)
        updated = skillctl.load_manifest(self.manifest_path)
        self.assertEqual(["skills/two"], updated["collections"][0]["exclude"])

        enabled = skillctl.set_skill_disabled(
            updated, self.manifest_path, "two", False
        )
        self.assertEqual("two", enabled.name)
        updated = skillctl.load_manifest(self.manifest_path)
        self.assertEqual([], updated["collections"][0]["exclude"])

    def test_duplicate_enabled_names_fail_validation(self) -> None:
        duplicate = self.source / "other" / "duplicate"
        duplicate.mkdir(parents=True)
        (duplicate / "SKILL.md").write_text(
            SKILL_TEMPLATE.format(name="one"), encoding="utf-8"
        )
        self.manifest["collections"].append(
            {
                "id": "product/duplicate",
                "source": "demo",
                "include": ["other/duplicate"],
                "exclude": [],
            }
        )
        self._write_manifest()
        loaded = skillctl.load_manifest(self.manifest_path)
        with self.assertRaisesRegex(skillctl.SkillCtlError, "Duplicate enabled skill names"):
            skillctl.build_catalog(loaded, self.manifest_path)


if __name__ == "__main__":
    unittest.main()
