import unittest

from pulp import LpProblem, LpSolver, apis
from pulp.apis import addSolver, getSolver, listSolvers
from pulp.apis.core import requires_solver_model


class SolverAvailable(LpSolver):
    name = "SOLVER_AVAILABLE"

    def available(self):
        return True


class SolverNotAvailable(LpSolver):
    name = "SOLVER_NOT_AVAILABLE"

    def available(self):
        return False


class SolverShadow(LpSolver):
    name = "COIN_CMD"

    def available(self):
        return True


class TestAddSolver(unittest.TestCase):
    def test_add_solver(self):
        _all_solvers = apis._all_solvers.copy()

        old = listSolvers()
        addSolver(SolverAvailable, SolverNotAvailable)
        new = listSolvers()

        self.assertEqual(len(old) + 2, len(new))

        apis._all_solvers = _all_solvers

    def test_add_solver_unavailable(self):
        _all_solvers = apis._all_solvers.copy()

        old = listSolvers(onlyAvailable=True)
        addSolver(SolverAvailable, SolverNotAvailable)
        new = listSolvers(onlyAvailable=True)

        self.assertEqual(len(old) + 1, len(new))

        apis._all_solvers = _all_solvers

    def test_add_solver_shadow(self):
        _all_solvers = apis._all_solvers.copy()

        old = getSolver(SolverShadow.name)
        addSolver(SolverShadow)
        new = getSolver(SolverShadow.name)

        self.assertIsNot(old, new)

        apis._all_solvers = _all_solvers


class StubApiSolver(apis.LpSolver_API):
    name = "STUB_API"

    def available(self):
        return True

    def buildSolverModel(self, lp):
        lp.solverModel = object()

    @requires_solver_model
    def callSolver(self, lp, *, changes=None, **kwargs):
        return "called"


class TestRequiresSolverModel(unittest.TestCase):
    def test_fails_clearly_before_the_model_is_built(self):
        prob = LpProblem("stub")
        with self.assertRaisesRegex(
            apis.PulpSolverError, r"STUB_API\.buildSolverModel\(lp\) first"
        ):
            StubApiSolver().callSolver(prob)

    def test_runs_once_the_model_is_built(self):
        prob = LpProblem("stub")
        solver = StubApiSolver()
        solver.buildSolverModel(prob)
        self.assertEqual(solver.callSolver(prob), "called")
