# PuLP : Python LP Modeler
# Version 1.4.2

# Copyright (c) 2002-2005, Jean-Sebastien Roy (js@jeannot.org)
# Modifications Copyright (c) 2007- Stuart Anthony Mitchell (s.mitchell@auckland.ac.nz)
# $Id:solvers.py 1791 2008-04-23 22:54:34Z smit023 $

# Permission is hereby granted, free of charge, to any person obtaining a
# copy of this software and associated documentation files (the
# "Software"), to deal in the Software without restriction, including
# without limitation the rights to use, copy, modify, merge, publish,
# distribute, sublicense, and/or sell copies of the Software, and to
# permit persons to whom the Software is furnished to do so, subject to
# the following conditions:

# The above copyright notice and this permission notice shall be included
# in all copies or substantial portions of the Software.

# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS
# OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
# MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT.
# IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY
# CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT,
# TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE
# SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE."""

"""
This file contains the solver classes for PuLP
Note that the solvers that require a compiled extension may not work in
the current version
"""

from __future__ import annotations

import ctypes
import dataclasses
import functools
import importlib
import math
import os
import platform
import shutil
import sys
import tempfile
from time import time


def clock() -> float:
    """Wall-clock seconds (for solver timing)."""
    return time()


def cpu_clock() -> float:
    """CPU seconds burned by this process and the child processes it waited on.

    Command line solvers run in a subprocess, so their CPU time only shows up in the
    ``children_*`` fields, and only on platforms that report them (they stay at zero
    on Windows).
    """
    t = os.times()
    return t.user + t.system + t.children_user + t.children_system


def clocks() -> tuple[float, float]:
    """Wall-clock and CPU seconds now, to time a solve with :meth:`LpSolver.buildStats`."""
    return clock(), cpu_clock()


def get_operating_system() -> str:
    if sys.platform in ["win32", "cli"]:
        return "win"
    if sys.platform in ["darwin"]:
        return "osx"
    return "linux"


def get_arch() -> str:
    is_64bits = sys.maxsize > 2**32
    if is_64bits:
        if platform.machine().lower() in ["aarch64", "arm64"]:
            return "arm64"
        return "i64"
    return "i32"


operating_system = get_operating_system()
arch = get_arch()

import contextlib
import json
import logging
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any

from .. import _rustcore, sparse
from .. import constants as const

if TYPE_CHECKING:
    from ..core.lp_stats import LpSolveStats
    from ..pulp import LpProblem

log = logging.getLogger(__name__)

import subprocess

devnull = subprocess.DEVNULL


def to_string(_obj: Any) -> bytes:
    """Return UTF-8 bytes for ``str(_obj)`` (used for C API string arguments)."""
    return str(_obj).encode()


from uuid import uuid4


class PulpSolverError(const.PulpError):
    """
    Pulp Solver-related exceptions
    """

    pass


# errors raised while importing optional solver libraries, by module name
_OPTIONAL_IMPORT_ERRORS: dict[str, BaseException] = {}


def import_optional(module_name: str) -> Any:
    """
    Import an optional solver library.

    :param module_name: name of the module to import (e.g. ``"gurobipy"``)
    :return: the module, or None if it could not be imported. In that case
        the error is kept so :func:`requires` can report it.
    """
    try:
        return importlib.import_module(module_name)
    except Exception as exc:  # some libraries (e.g. gurobipy) raise their own errors
        _OPTIONAL_IMPORT_ERRORS[module_name] = exc
        return None


def requires(*module_names: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """
    Decorator for solver methods that need optional libraries.

    :param module_names: modules previously imported with :func:`import_optional`
    :raises PulpSolverError: if any of the modules could not be imported
    """

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(func)
        def wrapper(self: LpSolver, *args: Any, **kwargs: Any) -> Any:
            for module_name in module_names:
                error = _OPTIONAL_IMPORT_ERRORS.get(module_name)
                if error is not None:
                    raise PulpSolverError(f"{self.name}: Not Available:\n{error}")
            return func(self, *args, **kwargs)

        return wrapper

    return decorator


def requires_solver_model(func: Callable[..., Any]) -> Callable[..., Any]:
    """
    Decorator for solver methods ``(self, lp, ...)`` that work on ``lp.solverModel``.

    :raises PulpSolverError: if ``lp.solverModel`` has not been built yet
    """

    @functools.wraps(func)
    def wrapper(self: LpSolver, lp: LpProblem, *args: Any, **kwargs: Any) -> Any:
        if lp.solverModel is None:
            raise PulpSolverError(
                f"{self.name}: lp.solverModel is not built; call "
                f"{self.name}.buildSolverModel(lp) first"
            )
        return func(self, lp, *args, **kwargs)

    return wrapper


class LpSolver:
    """A generic LP Solver"""

    name = "LpSolver"

    #: True when handing the solver a ``logPath`` sends its output to the file
    #: *instead of* the console, so :meth:`capture_log` has to echo the log back
    #: afterwards to keep ``msg=True`` behaving as the caller expects.
    logPathSilencesMsg: bool = False

    def __init__(
        self,
        mip: bool = True,
        msg: bool = True,
        options: list[str] | None = None,
        timeLimit: float | None = None,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        """
        :param bool mip: if False, assume LP even if integer variables
        :param bool msg: if False, no log is shown
        :param list options:
        :param float timeLimit: maximum time for solver (in seconds)
        :param args:
        :param kwargs: optional named options to pass to each solver,
                        e.g. gapRel=0.1, gapAbs=10, logPath="",
        """
        if options is None:
            options = []
        self.mip = mip
        self.msg = msg
        self.options = options
        self.timeLimit = timeLimit

        # here we will store all other relevant information including:
        # gapRel, gapAbs, maxMemory, maxNodes, threads, logPath, timeMode
        self.optionsDict = {k: v for k, v in kwargs.items() if v is not None}

    def available(self) -> bool:
        """True if the solver is available"""
        raise NotImplementedError

    def actualSolve(self, lp: LpProblem, **kwargs: Any) -> LpSolveStats:
        """Solve a well formulated lp problem.

        Implementations end with ``return self.buildStats(...)``.
        """
        raise NotImplementedError

    def copy(self) -> LpSolver:
        """Make a copy of self"""

        aCopy = self.__class__()
        aCopy.mip = self.mip
        aCopy.msg = self.msg
        aCopy.options = self.options
        return aCopy

    def solve(self, lp: LpProblem, **kwargs: Any) -> LpSolveStats:
        """Solve the problem lp and describe how it went."""
        # a full solve replaces lp.solverModel: whatever was tracking it is stale
        self._stop_tracking(lp)
        wasNone, dummyVar = lp.fixObjective()
        try:
            # the log only lives until the block ends; actualSolve reads it in
            # buildStats before returning
            with self.capture_log():
                return self.actualSolve(lp, **kwargs)
        finally:
            lp.restoreObjective(wasNone, dummyVar)

    def resolve(self, lp: LpProblem, **kwargs: Any) -> LpSolveStats:
        """Solve ``lp`` again, updating the model the solver already holds when
        it can (see :meth:`actualResolve`), and describe how it went."""
        wasNone, dummyVar = lp.fixObjective()
        try:
            with self.capture_log():
                return self.actualResolve(lp, **kwargs)
        finally:
            lp.restoreObjective(wasNone, dummyVar)

    def actualResolve(self, lp: LpProblem, **kwargs: Any) -> LpSolveStats:
        """Solve ``lp`` again. Solvers that can update ``lp.solverModel`` in
        place, keeping its basis for a hot start, override this using
        :meth:`_take_changes`; by default the model is built from scratch."""
        self._stop_tracking(lp)
        lp.solver = self
        return self.actualSolve(lp, **kwargs)

    def _start_tracking(self, lp: LpProblem) -> None:
        """Record edits to ``lp`` from now on: its whole model was just loaded
        into ``lp.solverModel``, which :meth:`actualResolve` may then update.
        ``lp.solver`` is set to this solver, which is how it is recognised."""
        lp.solver = self
        lp._model.track_changes()

    def _take_changes(self, lp: LpProblem) -> _rustcore.ModelChanges | None:
        """The edits to replay on ``lp.solverModel``, or None if it has to be
        rebuilt: this solver did not build it, or an edit cannot be replayed."""
        if lp.solver is not self or not lp._model.tracking_changes:
            self._stop_tracking(lp)
            return None
        changes = lp._model.take_changes()
        if changes.unsupported:
            self._stop_tracking(lp)
            return None
        return changes

    def _stop_tracking(self, lp: LpProblem) -> None:
        """``lp.solverModel`` can no longer be updated in place."""
        lp._model.stop_tracking()

    @staticmethod
    def _split_coefficients(
        lp: LpProblem, changes: _rustcore.ModelChanges, num_cols: int
    ) -> tuple[list[tuple[int, int, float]], dict[int, tuple[list[int], list[float]]]]:
        """Split the entries edited in existing rows (``changes.coeffs``) by
        column, with their current values.

        :param num_cols: the columns the solver holds; higher ids are new
        :return: ``[(row, column, value)]`` for existing columns (a 0 value
            removes the entry), and ``{column: (rows, values)}`` for each new
            column that has entries in existing rows (zeros left out)
        """
        old: list[tuple[int, int, float]] = []
        new: dict[int, tuple[list[int], list[float]]] = {}
        values = lp._model.coefficients_at(changes.coeffs)
        for (i, j), value in zip(changes.coeffs, values):
            if j < num_cols:
                old.append((i, j, value))
            elif value != 0:
                rows, row_values = new.setdefault(j, ([], []))
                rows.append(i)
                row_values.append(value)
        return old, new

    def buildStats(
        self,
        lp: LpProblem,
        status: int,
        has_solution: bool,
        *,
        start: tuple[float, float],
        best_bound: float | None = None,
    ) -> LpSolveStats:
        """Describe the solve that just finished, for ``actualSolve`` to return.

        :param lp: the problem that was solved
        :param status: why the solver stopped, a :class:`~pulp.constants.LpSolveStatus`
        :param has_solution: whether the solver handed back a feasible solution
        :param start: :func:`clocks` taken when the solve started
        :param best_bound: best bound the solver proved, if it reports one
        """
        # deferred: pulp.core imports pulp.apis, so this can't be a module-level import
        from ..core.lp_stats import (
            LpSolveStats,
            _stop_reason_from_log,
            dialect_for_solver,
            parse_logs,
        )

        try:
            status = const.LpSolveStatus(status)
        except ValueError:
            raise const.PulpError("Invalid status code: " + str(status)) from None
        if not isinstance(has_solution, bool):
            raise const.PulpError("has_solution must be a bool: " + str(has_solution))
        wall, cpu = clocks()
        logs = parse_logs(
            self.optionsDict.get("logPath"), dialect_for_solver(self.name)
        )
        # without a solution the variables hold leftovers (e.g. an infeasible
        # point), so their objective value would be misleading
        objective = None
        if has_solution and lp.objective is not None:
            objective = lp.objective.value()
        # the solver itself is the better source; the log only fills gaps
        if logs is not None:
            if status == const.LpSolveStatus.Stopped:
                status = _stop_reason_from_log(logs.get("status"), status)
            if has_solution and objective is None:
                objective = logs.get("best_solution")
            # an LP proves no bound apart from its objective; some logs (HiGHS)
            # still report one
            if best_bound is None and lp.isMIP():
                best_bound = logs.get("best_bound")
            if not logs.get("version"):
                logs["version"] = self.solverVersion(lp)
        return LpSolveStats(
            solver=self.name,
            status=status,
            has_solution=has_solution,
            time=wall - start[0],
            cpu_time=cpu - start[1],
            objective=objective,
            best_bound=best_bound,
            num_variables=lp.numVariables(),
            num_constraints=lp.numConstraints(),
            is_mip=bool(lp.isMIP()),
            solver_options=self.toDict(),
            logs=logs,
        )

    def solverVersion(self, lp: LpProblem) -> str | None:
        """Version of the solver that just solved ``lp``, for :meth:`buildStats`
        to use when the log does not state it; ``None`` if it can't be told.

        :param lp: the problem that was solved, whose ``solverModel`` a solver
            library can be asked
        """
        return None

    def flipStatsSense(self, stats: LpSolveStats) -> LpSolveStats:
        """Undo a solver-side objective negation in stats built by :meth:`buildStats`.

        Some solvers (e.g. COIN_CMD, which writes a maximize problem as an MPS
        file with no ``OBJSENSE`` and no ``-max``, negating the objective instead)
        are handed the problem with its objective negated. Everything that solver
        then *reports about the objective* -- its log, and any bound it proves --
        comes back with the opposite sign to the problem's own sense, and needs
        flipping back. Call this once, right after :meth:`buildStats`, only for a
        solve where that negation happened.

        ``stats.objective`` is left alone: it comes from ``lp.objective.value()``,
        computed from the variable values :meth:`buildStats` already assigned back
        onto the original (un-negated) problem, so it is already in the problem's
        sense.

        Mutates ``stats`` in place and returns it, for convenient chaining.
        """

        def negate(value: Any) -> Any:
            # leave anything that isn't a plain number alone: None, descriptive
            # text (e.g. "Cuts: 5"), and CBC's 1e50 "no incumbent yet" sentinel
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return value
            if value == 1e50:
                return value
            return -value

        if stats.best_bound is not None:
            stats.best_bound = negate(stats.best_bound)

        logs = stats.logs
        if logs is not None:
            logs = dict(logs)
            for key in ("best_bound", "best_solution", "first_relaxed"):
                if key in logs:
                    logs[key] = negate(logs[key])
            for key in ("first_solution", "cut_info"):
                nested = logs.get(key)
                if isinstance(nested, dict):
                    nested = dict(nested)
                    for subkey in (
                        "BestInteger",
                        "BestBound",
                        "best_bound",
                        "best_solution",
                    ):
                        if subkey in nested:
                            nested[subkey] = negate(nested[subkey])
                    logs[key] = nested
            progress = logs.get("progress")
            if progress:
                logs["progress"] = [
                    dataclasses.replace(
                        row,
                        BestInteger=negate(getattr(row, "BestInteger", None)),
                        BestBound=negate(getattr(row, "BestBound", None)),
                    )
                    for row in progress
                ]
            stats.logs = logs

        return stats

    def silent_remove(self, file: str | bytes | os.PathLike) -> None:
        try:
            os.remove(file)
        except (FileNotFoundError, PermissionError):
            pass

    def _echo_log(self, path: str) -> None:
        """Print a captured log, standing in for the console output ``logPath`` ate."""
        try:
            with open(path, errors="replace") as f:
                sys.stdout.write(f.read())
        except OSError:
            pass

    @contextlib.contextmanager
    def capture_log(self) -> Iterator[str | None]:
        """Ensure a parseable solver log exists for the duration of the block.

        Yields the path to the log file, or ``None`` when this solver cannot produce
        one that orloge understands. A log the caller asked for through ``logPath``
        is used as-is and left in place; a log this method arranges itself goes to a
        temporary file that is removed on the way out, so read it before the block
        ends.
        """
        # deferred: pulp.core imports pulp.apis, so this can't be a module-level import
        from ..core.lp_stats import dialect_for_solver

        if dialect_for_solver(self.name) is None:
            yield None
            return
        existing = self.optionsDict.get("logPath")
        if existing:
            yield existing
            return

        fd, path = tempfile.mkstemp(suffix="-pulp.log")
        os.close(fd)
        msg = self.msg
        self.optionsDict["logPath"] = path
        if self.logPathSilencesMsg:
            # otherwise the solver warns that logPath replaces msg=1, and we would
            # swallow output the caller explicitly asked to see
            self.msg = False
        try:
            yield path
        finally:
            self.optionsDict.pop("logPath", None)
            self.msg = msg
            if self.logPathSilencesMsg and msg:
                self._echo_log(path)
            self.silent_remove(path)

    # TODO: Not sure if this code should be here or in a child class
    def getCplexStyleArrays(
        self,
        lp: LpProblem,
        senseDict: dict[int, str] | None = None,
        LpVarCategories: dict[str, str] | None = None,
        LpObjSenses: dict[int, int] | None = None,
        infBound: float = 1e20,
    ) -> tuple[Any, ...]:
        """Return arrays suitable for a CDLL CPLEX-style API or similar solvers.

        Copyright (c) Stuart Mitchell 2007
        """
        if senseDict is None:
            senseDict = {
                const.LpConstraintEQ: "E",
                const.LpConstraintLE: "L",
                const.LpConstraintGE: "G",
            }
        if LpVarCategories is None:
            LpVarCategories = {const.LpContinuous: "C", const.LpInteger: "I"}
        if LpObjSenses is None:
            LpObjSenses = {const.LpMaximize: -1, const.LpMinimize: 1}

        import ctypes

        rangeCount = 0

        variables = list(lp.exported_variables())
        numVars = len(variables)
        # associate each variable with an ordinal (key by name; variables are not hashable)
        self.vname2n = {variables[i].name: i for i in range(numVars)}
        self.v2n = self.vname2n  # alias for code that uses v2n[v.name]
        self.n2v = {i: variables[i] for i in range(numVars)}
        # objective values
        objSense = LpObjSenses[lp.sense]
        NumVarDoubleArray = ctypes.c_double * numVars
        objectCoeffs = NumVarDoubleArray()
        if lp.objective is not None:
            for v, val in lp.objective.items():
                objectCoeffs[self.vname2n[v.name]] = val
        # values for variables
        objectConst = ctypes.c_double(0.0)
        NumVarStrArray = ctypes.c_char_p * numVars
        colNames = NumVarStrArray()
        lowerBounds = NumVarDoubleArray()
        upperBounds = NumVarDoubleArray()
        initValues = NumVarDoubleArray()
        for v in variables:
            i = self.vname2n[v.name]
            colNames[i] = to_string(v.name)
            initValues[i] = 0.0
            if math.isfinite(v.lowBound):
                lowerBounds[i] = v.lowBound
            else:
                lowerBounds[i] = -infBound
            if math.isfinite(v.upBound):
                upperBounds[i] = v.upBound
            else:
                upperBounds[i] = infBound
        # values for constraints
        numRows = len(lp.constraints())
        NumRowDoubleArray = ctypes.c_double * numRows
        NumRowStrArray = ctypes.c_char_p * numRows
        NumRowCharArray = ctypes.c_char * numRows
        rhsValues = NumRowDoubleArray()
        rangeValues = NumRowDoubleArray()
        rowNames = NumRowStrArray()
        rowType = NumRowCharArray()
        self.c2n = {}
        self.n2c = {}
        i = 0
        for c in lp.constraints():
            rhsValues[i] = -c.constant
            # for ranged constraints a<= constraint >=b
            rangeValues[i] = 0.0
            rowNames[i] = to_string(c.name)
            rowType[i] = to_string(senseDict[c.sense])
            self.c2n[c.name] = i
            self.n2c[i] = c.name
            i = i + 1
        # return the coefficient matrix as a series of vectors
        coeffs = lp.coefficients()
        sparseMatrix = sparse.Matrix(list(range(numRows)), list(range(numVars)))
        for var, row, coeff in coeffs:
            sparseMatrix.add(self.c2n[row], self.vname2n[var], coeff)
        (
            numels,
            mystartsBase,
            mylenBase,
            myindBase,
            myelemBase,
        ) = sparseMatrix.col_based_arrays()
        elemBase = ctypesArrayFill(myelemBase, ctypes.c_double)
        indBase = ctypesArrayFill(myindBase, ctypes.c_int)
        startsBase = ctypesArrayFill(mystartsBase, ctypes.c_int)
        lenBase = ctypesArrayFill(mylenBase, ctypes.c_int)
        # MIP Variables
        NumVarCharArray = ctypes.c_char * numVars
        columnType = NumVarCharArray()
        if lp.isMIP():
            for v in variables:
                columnType[self.vname2n[v.name]] = to_string(LpVarCategories[v.cat])
        self.addedVars = numVars
        self.addedRows = numRows
        return (
            numVars,
            numRows,
            numels,
            rangeCount,
            objSense,
            objectCoeffs,
            objectConst,
            rhsValues,
            rangeValues,
            rowType,
            startsBase,
            lenBase,
            indBase,
            elemBase,
            lowerBounds,
            upperBounds,
            initValues,
            colNames,
            rowNames,
            columnType,
            self.n2v,
            self.n2c,
        )

    def toDict(self) -> dict[str, Any]:
        data: dict[str, Any] = dict(solver=self.name)
        for k in ["mip", "msg", "keepFiles"]:
            try:
                data[k] = getattr(self, k)
            except AttributeError:
                pass
        for k in ["timeLimit", "options"]:
            # with these ones, we only export if it has some content:
            try:
                value = getattr(self, k)
                if value:
                    data[k] = value
            except AttributeError:
                pass
        data.update(self.optionsDict)
        return data

    to_dict = toDict

    def toJson(self, filename: str, *args: Any, **kwargs: Any) -> None:
        with open(filename, "w") as f:
            json.dump(self.toDict(), f, *args, **kwargs)

    to_json = toJson


class _RebuildNeeded(Exception):
    """Raised by :meth:`LpSolver_API.applyChanges`, before it touches the
    solver model, when an edit cannot be replayed: the model is built again."""


class LpSolver_API(LpSolver):
    """A generic LP Solver driven through its python interface.

    A solve goes through three steps, which can also be called one by one to
    reach the solver's own model in between::

        solver.buildSolverModel(lp)  # fills lp.solverModel
        result = solver.callSolver(lp)
        status, has_solution = solver.findSolutionValues(lp, result)

    A solver that can update ``lp.solverModel`` in place on a resolve also
    implements :meth:`applyChanges` and :meth:`canUpdate`.
    """

    name = "LpSolver_API"

    def buildSolverModel(self, lp: LpProblem) -> None:
        """Translate ``lp`` into the solver's model, stored in ``lp.solverModel``,
        and configure it (see :meth:`configureSolver`)."""
        raise NotImplementedError

    def configureSolver(self, lp: LpProblem) -> None:
        """Apply the solver options to ``lp.solverModel``, again on every
        resolve so that options changed in between take effect."""

    def callSolver(
        self,
        lp: LpProblem,
        *,
        changes: _rustcore.ModelChanges | None = None,
        **kwargs: Any,
    ) -> Any:
        """Solve ``lp.solverModel``.

        :param changes: the edits just replayed on the model by a resolve, None
            when it was built from scratch
        :param kwargs: the arguments given to ``solve``, e.g. ``callback``
        :return: whatever :meth:`findSolutionValues` needs besides the model
        """
        raise NotImplementedError

    def findSolutionValues(
        self, lp: LpProblem, result: Any = None
    ) -> tuple[const.LpSolveStatus, bool]:
        """Write the solution back into ``lp``.

        :param result: what :meth:`callSolver` returned
        :return: ``(status, has_solution)``
        """
        raise NotImplementedError

    def findBestBound(self, lp: LpProblem) -> float | None:
        """The best bound the solver proved, in the problem's sense, or None."""
        return None

    def canUpdate(self, lp: LpProblem) -> bool:
        """Whether :meth:`actualResolve` may update ``lp.solverModel`` in place
        with :meth:`applyChanges` instead of building it again."""
        return False

    def applyChanges(self, lp: LpProblem, changes: _rustcore.ModelChanges) -> None:
        """Update ``lp.solverModel`` with the edits made to ``lp`` since it was
        last solved (``changes``, from :meth:`_take_changes`), keeping its basis.

        Raises :class:`_RebuildNeeded` before touching the model if an edit
        cannot be replayed.
        """
        raise NotImplementedError

    def actualSolve(self, lp: LpProblem, **kwargs: Any) -> LpSolveStats:
        """Build the solver model, solve it and read the solution back."""
        start = clocks()
        self.buildSolverModel(lp)
        result = self.callSolver(lp, **kwargs)
        return self._finish(lp, result, start)

    def actualResolve(self, lp: LpProblem, **kwargs: Any) -> LpSolveStats:
        """Update ``lp.solverModel`` with the edits made since the last solve
        and solve it again from its current basis; build it from scratch if it
        cannot be updated (see :meth:`canUpdate` and :meth:`_take_changes`)."""
        if not self.canUpdate(lp):
            self._stop_tracking(lp)
        changes = self._take_changes(lp)
        if changes is None:
            return self.actualSolve(lp, **kwargs)
        start = clocks()
        try:
            self.applyChanges(lp, changes)
        except _RebuildNeeded:
            self._stop_tracking(lp)
            return self.actualSolve(lp, **kwargs)
        except Exception:
            # the solver model may be half updated: rebuild it next time
            self._stop_tracking(lp)
            raise
        self.configureSolver(lp)
        result = self.callSolver(lp, changes=changes, **kwargs)
        return self._finish(lp, result, start)

    def _finish(
        self, lp: LpProblem, result: Any, start: tuple[float, float]
    ) -> LpSolveStats:
        status, has_solution = self.findSolutionValues(lp, result)
        return self.buildStats(
            lp, status, has_solution, start=start, best_bound=self.findBestBound(lp)
        )


class LpSolver_CMD(LpSolver):
    """A generic command line LP Solver"""

    name = "LpSolver_CMD"

    def __init__(
        self,
        path: str | None = None,
        keepFiles: bool = False,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        """

        :param bool mip: if False, assume LP even if integer variables
        :param bool msg: if False, no log is shown
        :param list options: list of additional options to pass to solver (format depends on the solver)
        :param float timeLimit: maximum time for solver (in seconds)
        :param str path: a path to the solver binary
        :param bool keepFiles: if True, files are saved in the current directory and not deleted after solving
        :param args: parameters to pass to :py:class:`LpSolver`
        :param kwargs: parameters to pass to :py:class:`LpSolver`
        """
        LpSolver.__init__(self, *args, **kwargs)
        if path is None:
            self.path = self.defaultPath()
        else:
            self.path = path
        self.keepFiles = keepFiles
        self.setTmpDir()

    def copy(self) -> LpSolver_CMD:
        """Make a copy of self"""

        aCopy: LpSolver_CMD = self.__class__()
        aCopy.mip = self.mip
        aCopy.msg = self.msg
        aCopy.options = self.options
        aCopy.path = self.path
        aCopy.keepFiles = self.keepFiles
        aCopy.tmpDir = self.tmpDir
        return aCopy

    def setTmpDir(self) -> None:
        """Set the tmpDir attribute to a reasonnable location for a temporary
        directory"""
        if os.name != "nt":
            # On unix use /tmp by default
            self.tmpDir = os.environ.get("TMPDIR", "/tmp")
            self.tmpDir = os.environ.get("TMP", self.tmpDir)
        else:
            # On Windows use the current directory
            self.tmpDir = os.environ.get("TMPDIR", "")
            self.tmpDir = os.environ.get("TMP", self.tmpDir)
            self.tmpDir = os.environ.get("TEMP", self.tmpDir)
        if not os.path.isdir(self.tmpDir):
            self.tmpDir = ""
        elif not os.access(self.tmpDir, os.F_OK + os.W_OK):
            self.tmpDir = ""

    def create_tmp_files(self, name: str, *args: str) -> Iterator[str]:
        if self.keepFiles:
            prefix = name
        else:
            prefix = os.path.join(self.tmpDir, uuid4().hex)
        return (f"{prefix}-pulp.{n}" for n in args)

    def delete_tmp_files(self, *args: str) -> None:
        if self.keepFiles:
            return
        for file in args:
            self.silent_remove(file)

    def defaultPath(self) -> str:
        raise NotImplementedError

    @staticmethod
    def executableExtension(name: str) -> str:
        if os.name != "nt":
            return name
        else:
            return name + ".exe"

    @staticmethod
    def executable(command: str) -> str | None:
        """Checks that the solver command is executable,
        And returns the actual path to it."""
        return shutil.which(command)

    def get_pipe(self) -> Any:
        if self.msg:
            return None
        return open(os.devnull, "w")


def ctypesArrayFill(myList: list[Any], type: Any = ctypes.c_double) -> Any:
    """
    Creates a c array with ctypes from a python list
    type is the type of the c array
    """
    ctype = type * len(myList)
    cList = ctype()
    for i, elem in enumerate(myList):
        cList[i] = elem
    return cList


def _row_bounds(
    rconstr: _rustcore.Constraint, inf: float = math.inf
) -> tuple[float, float]:
    """``(lower, upper)`` bounds of a row of the Rust model."""
    rhs = rconstr.rhs
    if rconstr.sense == _rustcore.Sense.LessEqual:
        return -inf, rhs
    if rconstr.sense == _rustcore.Sense.GreaterEqual:
        return rhs, inf
    return rhs, rhs
