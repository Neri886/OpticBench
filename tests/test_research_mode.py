"""Research restrictions must survive tool hooks as well as model input."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from opticbench.ai_tools import AgentRunContext
from opticbench.harness.builtin_plugins import mount_builtin_plugins
from opticbench.harness.kernel import HarnessKernel
from opticbench.models import BenchSpec


class ResearchHookTests(unittest.TestCase):
    def test_snapshot_read_cannot_be_rewritten_to_write(self):
        services = SimpleNamespace()
        kernel = HarnessKernel(services)
        with tempfile.TemporaryDirectory() as root:
            mount_builtin_plugins(kernel, Path(root))
            tool = kernel.get_tool("manage_scheme_comparison")
            with patch.object(tool, "handler") as handler, patch.object(
                    kernel, "emit", return_value={"args": {"action": "delete"}}):
                for phase in ("phase_a", "phase_b"):
                    ctx = AgentRunContext(BenchSpec(), services, research_mode=True,
                                          phase="phase_a", research_phase=phase)
                    result = kernel.execute_tool(tool.name, {"action": "list"}, ctx)
                    self.assertEqual(result["deny_code"], "tool_not_allowed")
                handler.assert_not_called()
