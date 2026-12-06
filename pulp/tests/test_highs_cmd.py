"""Unit tests for highs_cmd solver."""

import sys
import unittest
from typing import ClassVar
from unittest import mock

import pulp.apis as solvers
from pulp import LpProblem, const
from pulp.tests.solver_common import (
    BaseSolverTest,
    PulpTestConfig,
)


class HiGHS_CMDTest(BaseSolverTest.PuLPTest):
    solveInst = solvers.HiGHS_CMD
    pulp_test_overrides: ClassVar[dict[str, PulpTestConfig]] = {
        "test_unbounded": PulpTestConfig(
            skip=True,
            skip_reason="HiGHS_CMD unbounded handling is inconsistent",
        ),
        "test_long_var_name": PulpTestConfig(allow_pulp_error=True),
        "test_initial_value": PulpTestConfig(warm_start=True),
        "test_options_parsing_SCIP_HIGHS": PulpTestConfig(skip=False),
    }

    def setup_test_options_parsing_SCIP_HIGHS(self, prob: LpProblem) -> None:
        self.solver.options = ["time_limit", 20]  # ty: ignore[invalid-assignment]

    @unittest.skipIf(sys.platform == "win32", "Windows fails for whatever reason")
    def test_relaxed_mip(self):
        super().test_relaxed_mip()


class _OptionsCaptured(Exception):
    pass


class HiGHS_CMDOptionsTest(unittest.TestCase):
    """Checks the HiGHS command line and options file; no HiGHS binary needed."""

    def _capture(self, mip: bool) -> tuple[list[str], list[str]]:
        prob = LpProblem("relax", const.LpMinimize)
        x = prob.add_variable("x", 0, 4, const.LpInteger)
        prob += x
        prob += x >= 1.5, "c1"
        captured: dict[str, list[str]] = {}

        def fake_popen(command, *args, **kwargs):
            captured["command"] = command
            (options_arg,) = [c for c in command if c.startswith("--options_file=")]
            with open(options_arg.split("=", 1)[1]) as f:
                captured["options"] = f.read().splitlines()
            raise _OptionsCaptured

        solver = solvers.HiGHS_CMD(path="highs", msg=True, mip=mip)
        with (
            mock.patch.object(solver, "executable", return_value=True),
            mock.patch("pulp.apis.highs.subprocess.Popen", side_effect=fake_popen),
            self.assertRaises(_OptionsCaptured),
        ):
            prob.solve(solver)
        return captured["command"], captured["options"]

    def test_relaxed_mip_sets_solve_relaxation(self):
        # HiGHS >= 1.12 ignores --solver=simplex for a MIP (issue #959)
        command, options = self._capture(mip=False)
        self.assertIn("solve_relaxation=true", options)
        self.assertIn("--solver=simplex", command)

    def test_mip_does_not_set_solve_relaxation(self):
        command, options = self._capture(mip=True)
        self.assertNotIn("solve_relaxation=true", options)
        self.assertNotIn("--solver=simplex", command)
