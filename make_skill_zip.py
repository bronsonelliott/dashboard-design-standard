#!/usr/bin/env python3
"""Build dist/dashboard-standard.zip from skills/dashboard-standard/.

Usage:
    python3 make_skill_zip.py [output.zip]

The zip's top folder is "dashboard-standard". Caches and .DS_Store are left out,
and files go in sorted order so two builds list the same files.
Standard library only.
"""

import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SKILL = ROOT / "skills" / "dashboard-standard"
DEFAULT_ZIP = ROOT / "dist" / "dashboard-standard.zip"
LEFT_OUT_NAMES = {".DS_Store"}


def skill_files():
    """Return the files that belong in the zip, in sorted order."""
    return [path for path in sorted(SKILL.rglob("*"))
            if path.is_file()
            and path.name not in LEFT_OUT_NAMES
            and path.suffix != ".pyc"
            and "__pycache__" not in path.parts]


def build_zip(zip_path=DEFAULT_ZIP):
    """Write the zip and return (path, file count)."""
    zip_path = Path(zip_path)
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    files = skill_files()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            archive.write(path, Path(SKILL.name) / path.relative_to(SKILL))
    return zip_path, len(files)


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_ZIP
    path, count = build_zip(out)
    print(f"Built {path} ({count} files)")
