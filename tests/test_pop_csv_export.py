"""Regression for POP CSV export without a licensed optical engine."""
import json
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "Node.js is required")
class PopCsvExportTests(unittest.TestCase):
    def test_plane_ids_and_provenance(self):
        root = Path(__file__).resolve().parents[1]
        js = (root / "web/app.js").read_text(encoding="utf-8")
        start = js.index("function exportZemaxPopCsv()")
        end = js.index("\n}\n", start) + 2
        exporter = js[start:end]
        harness = """
let csv;
let clicks = 0;
const zemaxState = {popResult: {
  config: {data_type: "phase"},
  planes: [
    {index: 0, ok: true, working_distance_mm: 52},
    {index: 1, ok: false, working_distance_mm: 54},
    {plane_index: 4, index: 2, ok: true}
  ]
}};
const Blob = function(parts) { csv = parts.join(""); };
const URL = {createObjectURL() { return ""; }};
const document = {createElement() { return {click() { clicks++; }}; }};
""" + exporter + """
exportZemaxPopCsv();
console.log(JSON.stringify({csv, clicks}));
"""
        run = subprocess.run(
            ["node", "-"], input=harness, text=True, encoding="utf-8",
            capture_output=True, check=True, timeout=30,
        )
        result = json.loads(run.stdout)
        self.assertEqual(result["clicks"], 1)
        header, *rows = [line.split(",") for line in result["csv"].lstrip("\ufeff").splitlines()]
        self.assertEqual(header[0], "plane_index")
        self.assertEqual(header[-2:], ["working_distance_mm", "data_type"])
        self.assertEqual([row[0] for row in rows], ["0", "1", "4"])
        self.assertEqual([row[3] for row in rows], ["true", "false", "true"])
        self.assertEqual([row[-2:] for row in rows], [["52", "phase"], ["54", "phase"], ["", "phase"]])
