from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import nexus_web_host_companion as companion  # noqa: E402


class CompanionProjectRootValidationTests(unittest.TestCase):
    def test_packaged_mode_accepts_runtime_marker_without_python_sources(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            marker = root / "server" / ".runtime-root"
            marker.parent.mkdir(parents=True)
            marker.write_text("NEXUS LAB packaged runtime\n", encoding="utf-8")
            with patch.object(companion, "is_packaged_runtime", return_value=True):
                companion.validate_project_root(root)
            self.assertFalse((root / "scripts" / "nexus_host_service.py").exists())

    def test_packaged_mode_rejects_missing_runtime_marker(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(companion, "is_packaged_runtime", return_value=True):
                with self.assertRaisesRegex(ValueError, "runtime marker is missing"):
                    companion.validate_project_root(Path(temporary))

    def test_source_mode_still_requires_host_service_source(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(companion, "is_packaged_runtime", return_value=False):
                with self.assertRaisesRegex(ValueError, "scripts/nexus_host_service.py"):
                    companion.validate_project_root(root)
                source = root / "scripts" / "nexus_host_service.py"
                source.parent.mkdir(parents=True)
                source.write_text("# source-mode fixture\n", encoding="utf-8")
                companion.validate_project_root(root)


if __name__ == "__main__":
    unittest.main()
