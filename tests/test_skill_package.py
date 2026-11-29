"""Tests for the skill package: SKILL.md rules, file references, and the zip."""

import importlib.util
import re
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "dashboard-standard"
SCRIPTS = ["profile_data.py", "compute_figures.py", "check_page.py", "suggest_layout.py"]
REFERENCES = ["brief-template.md", "chart-guide.md", "checklist.md",
              "dashboard-types.md", "rules.md"]


def split_skill():
    """Return (frontmatter dict, body text) from SKILL.md."""
    text = (SKILL / "SKILL.md").read_text()
    match = re.match(r"---\n(.*?)\n---\n(.*)", text, re.S)
    assert match, "SKILL.md must start with frontmatter"
    fields = {}
    for line in match.group(1).splitlines():
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    return fields, match.group(2)


def load_zip_module():
    spec = importlib.util.spec_from_file_location("make_skill_zip", ROOT / "make_skill_zip.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SkillMarkdownTests(unittest.TestCase):
    def test_frontmatter_has_only_name_and_description(self):
        fields, _ = split_skill()
        self.assertEqual(set(fields), {"name", "description"})

    def test_name_matches_folder_and_pattern(self):
        fields, _ = split_skill()
        self.assertEqual(fields["name"], SKILL.name)
        self.assertRegex(fields["name"], r"^[a-z0-9]+(-[a-z0-9]+)*$")
        self.assertNotIn("claude", fields["name"])
        self.assertNotIn("anthropic", fields["name"])

    def test_description_length(self):
        fields, _ = split_skill()
        self.assertTrue(0 < len(fields["description"]) <= 1024)

    def test_body_under_500_lines(self):
        _, body = split_skill()
        self.assertLess(len(body.splitlines()), 500)

    def test_referenced_files_exist(self):
        _, body = split_skill()
        paths = set(re.findall(r"\b(?:scripts|references|assets)/[\w.\-]+\.\w+", body))
        self.assertTrue(paths)
        for rel in paths:
            self.assertTrue((SKILL / rel).is_file(), rel)

    def test_body_names_every_script_and_reference(self):
        _, body = split_skill()
        for name in SCRIPTS:
            self.assertIn(name, body)
        for name in REFERENCES:
            self.assertIn(name, body)
        self.assertIn("dashboard-starter.html", body)

    def test_body_has_stop_instruction(self):
        _, body = split_skill()
        self.assertRegex(body, r"(?i)can't (read|run)")
        self.assertRegex(body, r"(?i)\bstop\b")

    def test_no_forbidden_mentions(self):
        private = re.compile(r"dashboard-design(?!-standard)\b")
        for path in SKILL.rglob("*"):
            if not path.is_file() or path.suffix == ".pyc":
                continue
            text = path.read_text(errors="ignore")
            self.assertNotIn("Qlik", text, path.name)
            self.assertNotIn("brand.md", text, path.name)
            self.assertIsNone(private.search(text), path.name)


class ZipTests(unittest.TestCase):
    def build(self, folder, name="out.zip"):
        module = load_zip_module()
        return module.build_zip(Path(folder) / name)

    def test_zip_contents(self):
        with tempfile.TemporaryDirectory() as folder:
            path, count = self.build(folder)
            with zipfile.ZipFile(path) as archive:
                names = archive.namelist()
            self.assertEqual(count, len(names))
            self.assertTrue(all(n.startswith("dashboard-standard/") for n in names))
            expected = ["dashboard-standard/SKILL.md",
                        "dashboard-standard/assets/dashboard-starter.html"]
            expected += [f"dashboard-standard/references/{n}" for n in REFERENCES]
            expected += [f"dashboard-standard/scripts/{n}" for n in SCRIPTS]
            for name in expected:
                self.assertIn(name, names)
            for name in names:
                self.assertNotIn("__pycache__", name)
                self.assertNotIn(".DS_Store", name)
                self.assertFalse(name.endswith(".pyc"))
                self.assertNotIn("/tests/", name)
                self.assertNotRegex(name.rsplit("/", 1)[-1], r"^test_")

    def test_two_builds_give_same_file_list(self):
        with tempfile.TemporaryDirectory() as folder:
            first, _ = self.build(folder, "a.zip")
            second, _ = self.build(folder, "b.zip")
            with zipfile.ZipFile(first) as a, zipfile.ZipFile(second) as b:
                self.assertEqual(a.namelist(), b.namelist())


if __name__ == "__main__":
    unittest.main()
