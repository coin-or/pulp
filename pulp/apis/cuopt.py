from __future__ import annotations

import math

from ..constants import (
    LpBinary,
    LpConstraintEQ,
    LpConstraintGE,
    LpConstraintLE,
    LpInteger,
    LpMaximize,
    LpSolveStatus,
)
from .core import (
    LpSolver,
    LpSolver_API,
    PulpSolverError,
    import_optional,
    requires,
    requires_solver_model,
)

cuopt_mod = import_optional("cuopt")
numpy_mod = import_optional("numpy")

# Constraint Sense Converter
sense_conv = {
    LpConstraintLE: "L",
    LpConstraintGE: "G",
    LpConstraintEQ: "E",
}


class CUOPT(LpSolver_API):
    """
    The CUOPT Optimizer via its python interface
    """

    name = "CUOPT"

    def __init__(
        self,
        mip=True,
        msg=True,
        timeLimit=None,
        gapRel=None,
        warmStart=False,
        logPath=None,
        **solverParams,
    ):
        """
        :param bool mip: if False, assume LP even if integer variables
        :param bool msg: if False, no log is shown
        :param float timeLimit: maximum time for solver (in seconds)
        :param float gapRel: relative gap tolerance for the solver to stop (in fraction)
        :param bool warmStart: if True, the solver will use the current value of variables as a start
        :param str logPath: path to the log file
        :param solverParams: solver setting paramters for cuopt
        """

        LpSolver.__init__(
            self,
            mip=mip,
            msg=msg,
            timeLimit=timeLimit,
            gapRel=gapRel,
            logPath=logPath,
            warmStart=warmStart,
        )

        self.model = None
        if cuopt_mod is not None:
            from cuopt.linear_programming import (
                data_model,  # type: ignore[import-not-found, import-untyped]
            )

            self.model = data_model.DataModel()
        self.var_list = None
        self.solver_params = solverParams

    @requires_solver_model
    def findSolutionValues(self, lp, result=None):
        """:param result: the solution that :meth:`callSolver` returned"""
        solution = result
        solutionStatus = solution.get_termination_status()
        if self.msg:
            print("CUOPT status=", solution.get_termination_reason())

        S = LpSolveStatus
        CuoptStatus = {
            0: S.NotSolved,  # No Termination
            1: S.Optimal,  # Optimal
            2: S.Infeasible,  # Infeasible
            3: S.Unbounded,  # Unbounded
            4: S.IterationLimit,  # Iteration Limit
            5: S.TimeLimit,  # Timelimit
            6: S.NumericalError,  # Numerical Error
            7: S.Stopped,  # Primal Feasible
            8: S.Stopped,  # Feasible Found
            9: S.Stopped,  # Concurrent Limit
            10: S.TimeLimit,  # Work Limit
            # cuOpt returns UnboundedOrInfeasible when the presolver
            # detects one of the two but cannot disambiguate. PuLP has
            # no combined status, so map to Undefined (matches how
            # GLPK_CMD reports the same situation).
            11: S.Undefined,  # Unbounded or Infeasible
        }

        status = CuoptStatus.get(solutionStatus, S.Undefined)
        has_solution = solutionStatus in (1, 7, 8)

        values = solution.get_primal_solution()

        exported_vars = lp.exported_variables()
        for var, value in zip(exported_vars, values):
            var.varValue = value

        if not solution.get_problem_category():
            # TODO: Compute Slack

            redcosts = solution.get_reduced_cost()
            for var, value in zip(exported_vars, redcosts):
                var.dj = value

            duals = solution.get_dual_solution()
            for constr, value in zip(lp.constraints(), duals):
                constr.pi = value

        return status, has_solution

    def available(self):
        """True if the solver is available"""
        return cuopt_mod is not None and numpy_mod is not None

    @requires("cuopt", "numpy")
    @requires_solver_model
    def callSolver(self, lp, *, changes=None, **kwargs):
        """Solves the problem with CUOPT and returns its solution"""
        from cuopt.linear_programming import (  # type: ignore[import-not-found, import-untyped]
            solver,
            solver_settings,
        )

        # TODO: Add callback
        log_file = self.optionsDict.get("logPath") or ""

        settings = solver_settings.SolverSettings()
        settings.set_parameter("infeasibility_detection", True)
        settings.set_parameter("log_to_console", self.msg)
        if log_file:
            settings.set_parameter("log_file", log_file)
        if self.timeLimit:
            settings.set_parameter("time_limit", self.timeLimit)
        for key, value in self.solver_params.items():
            if key == "optimality_tolerance":
                settings.set_optimality_tolerance(value)
            else:
                settings.set_parameter(key, value)
        gapRel = self.optionsDict.get("gapRel")
        if gapRel:
            settings.set_parameter("relative_gap_tolerance", gapRel)
        return solver.Solve(lp.solverModel, settings)

    @requires("cuopt", "numpy")
    def buildSolverModel(self, lp):
        """
        Takes the pulp lp model and translates it into a COPT model
        """
        lp.solverModel = self.model

        if lp.sense == LpMaximize:
            lp.solverModel.set_maximize(True)

        var_lb, var_ub, var_type, var_name = [], [], [], []
        obj_coeff = []

        exported_vars = lp.exported_variables()
        id_to_col = {v.id: j for j, v in enumerate(exported_vars)}

        for var in exported_vars:
            obj_coeff.append(lp.objective.get(var, 0.0))
            lowBound = var.lowBound
            if not math.isfinite(lowBound):
                lowBound = -numpy_mod.inf
            upBound = var.upBound
            if not math.isfinite(upBound):
                upBound = numpy_mod.inf
            varType = "C"
            if var.cat == LpInteger and self.mip:
                varType = "I"
            if var.cat == LpBinary and self.mip:
                varType = "I"
                lowBound = 0
                upBound = 1
            var_lb.append(lowBound)
            var_ub.append(upBound)
            var_type.append(varType)
            var_name.append(var.name)
        lp.solverModel.set_variable_lower_bounds(numpy_mod.array(var_lb))
        lp.solverModel.set_variable_upper_bounds(numpy_mod.array(var_ub))
        lp.solverModel.set_variable_types(numpy_mod.array(var_type))
        lp.solverModel.set_variable_names(numpy_mod.array(var_name))

        rhs, sense = [], []
        matrix_data, matrix_indices, matrix_indptr = [], [], [0]

        for constraint in lp.constraints():
            matrix_data.extend(list(constraint.values()))
            matrix_indices.extend([id_to_col[v.id] for v in constraint.keys()])
            matrix_indptr.append(len(matrix_data))
            try:
                c_sense = sense_conv[constraint.sense]
            except Exception:
                raise PulpSolverError("Detected an invalid constraint type")
            rhs.append(-constraint.constant)
            sense.append(c_sense)
        lp.solverModel.set_csr_constraint_matrix(
            numpy_mod.array(matrix_data),
            numpy_mod.array(matrix_indices),
            numpy_mod.array(matrix_indptr),
        )
        lp.solverModel.set_constraint_bounds(numpy_mod.array(rhs))
        lp.solverModel.set_row_types(numpy_mod.array(sense))

        lp.solverModel.set_objective_coefficients(numpy_mod.array(obj_coeff))
        lp.solverModel.set_objective_offset(lp.objective.constant)
