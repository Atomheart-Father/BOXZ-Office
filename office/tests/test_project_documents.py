"""A folder given as a project document is named as a folder, not as a missing file."""
import sys
import tempfile
import unittest
from pathlib import Path

OFFICE = Path(__file__).resolve().parents[1]
for place in (str(OFFICE), str(OFFICE / "lib")):
    if place not in sys.path:
        sys.path.insert(0, place)

from lib.project_documents import DocumentOperations


class Refused(Exception):
    def __init__(self, code, message, en=None, **detail):
        super().__init__(message)
        self.en = en


class Documents(DocumentOperations):
    CoreError = Refused

    def __init__(self, roots=()):
        self.roots = roots

    def _resource_workspaces(self, conn):
        return [("project", "workspace", root) for root in self.roots]


class DocumentFileTest(unittest.TestCase):
    def test_a_folder_is_named_as_a_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(Refused) as caught:
                Documents()._document_file(None, "project", folder)
            self.assertIn("is a folder", caught.exception.en)

    def test_a_missing_file_is_still_missing(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(Refused) as caught:
                Documents()._document_file(None, "project", str(Path(folder) / "gone.md"))
            self.assertIn("No file at", caught.exception.en)

    def test_a_file_in_another_folder_still_wins_over_a_folder(self):
        with tempfile.TemporaryDirectory() as one, tempfile.TemporaryDirectory() as other:
            (Path(one) / "guide").mkdir()
            guide = Path(other) / "guide"
            guide.write_text("rules", encoding="utf-8")
            found = Documents([Path(one), Path(other)])._document_file(None, "project", "guide")
            self.assertEqual(found, str(guide))


if __name__ == "__main__":
    unittest.main()
