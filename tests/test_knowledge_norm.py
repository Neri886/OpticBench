"""Offline regression for repeated knowledge title matching with an active cursor."""
import tempfile
import unittest
from pathlib import Path
from opticbench.knowledge import KnowledgeStore


class KnowledgeNormTests(unittest.TestCase):
    def test_match_while_another_statement_is_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            kb = KnowledgeStore(Path(tmp).resolve() / "knowledge.sqlite")
            kb.archive(["First fact", "Second fact"])
            with kb.connect() as db:
                data = {"key": None, "category": "knowledge", "title": "FIRST  FACT"}
                self.assertIsNotNone(kb._match(db, data))
                rows = db.execute("SELECT title FROM kb_entries")
                self.assertIsNotNone(rows.fetchone())
                try:
                    self.assertIsNotNone(kb._match(db, data))
                finally:
                    rows.close()
            kb.archive(["First fact", "Second fact"])
            self.assertEqual(len(kb.search()), 2)


if __name__ == "__main__":
    unittest.main()
