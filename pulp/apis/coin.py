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
from __future__ import annotations

import contextlib
import math
import os
import sys
from collections.abc import Iterable, Iterator
from typing import IO, TYPE_CHECKING, Any

from .. import _rustcore, constants
from .core import (
    LpSolver,
    LpSolver_API,
    LpSolver_CMD,
    PulpSolverError,
    _RebuildNeeded,
    clock,
    clocks,
    devnull,
    import_optional,
    log,
    operating_system,
    requires,
    requires_solver_model,
    subprocess,
)

if TYPE_CHECKING:
    from .. import LpProblem
    from ..core.lp_stats import LpSolveStats

import ctypes
import tempfile
import warnings

cbc_path = "cbc"

coinMP_path = ["libCoinMP.so"]


def _default_cbc_executable() -> str:
    """CBC binary from the optional ``cbcbox`` wheel, else ``cbc`` / ``cbc.exe`` on PATH."""
    try:
        import cbcbox  # type: ignore[import-not-found]
    except ImportError:
        return LpSolver_CMD.executableExtension(cbc_path)
    try:
        candidate = cbcbox.cbc_bin_path()
    except Exception:
        return LpSolver_CMD.executableExtension(cbc_path)
    if os.path.isfile(candidate):
        return candidate
    return LpSolver_CMD.executableExtension(cbc_path)


class COIN_CMD(LpSolver_CMD):
    """COIN-OR CBC invoked as a command-line executable.

    The default binary is resolved from the optional ``cbcbox`` package (install
    ``pulp[cbc]``) when present, otherwise from ``cbc`` / ``cbc.exe`` on ``PATH``.
    Pass ``path=`` to use a specific CBC binary.
    """

    name = "COIN_CMD"
    # logPath takes over the subprocess pipe, so nothing reaches the console
    logPathSilencesMsg = True

    def defaultPath(self):
        return _default_cbc_executable()

    def __init__(
        self,
        mip=True,
        msg=True,
        timeLimit=None,
        gapRel=None,
        gapAbs=None,
        presolve=None,
        cuts=None,
        strong=None,
        options=None,
        warmStart=False,
        keepFiles=False,
        path=None,
        threads=None,
        logPath=None,
        timeMode="elapsed",
        maxNodes=None,
        randomSeed=None,
    ):
        """
        :param bool mip: if False, assume LP even if integer variables
        :param bool msg: if False, no log is shown
        :param float timeLimit: maximum time for solver (in seconds)
        :param float gapRel: relative gap tolerance for the solver to stop (in fraction)
        :param float gapAbs: absolute gap tolerance for the solver to stop
        :param int threads: sets the maximum number of threads
        :param list options: list of additional options to pass to solver
        :param bool warmStart: if True, the solver will use the current value of variables as a start
        :param bool keepFiles: if True, files are saved in the current directory and not deleted after solving
        :param str path: path to the solver binary
        :param str logPath: path to the log file
        :param bool presolve: if True, adds presolve on, if False, adds presolve off
        :param bool cuts: if True, adds gomory on knapsack on probing on, if False adds cuts off
        :param int strong: number of variables to look at in strong branching (range is 0 to 2147483647)
        :param str timeMode: "elapsed": count wall-time to timeLimit; "cpu": count cpu-time
        :param int maxNodes: max number of nodes during branching. Stops the solving when reached.
        :param int randomSeed: random seed passed to CBC (``-randomSeed``) for reproducible results
        """
        if warmStart and not keepFiles and operating_system == "win":
            warnings.warn(
                "When using CBC on Windows, warmStart requires keepFiles=True."
            )

        LpSolver_CMD.__init__(
            self,
            gapRel=gapRel,
            mip=mip,
            msg=msg,
            timeLimit=timeLimit,
            presolve=presolve,
            cuts=cuts,
            strong=strong,
            options=options,
            warmStart=warmStart,
            path=path,
            keepFiles=keepFiles,
            threads=threads,
            gapAbs=gapAbs,
            logPath=logPath,
            timeMode=timeMode,
            maxNodes=maxNodes,
            randomSeed=randomSeed,
        )

    def copy(self):
        """Make a copy of self"""
        aCopy = LpSolver_CMD.copy(self)
        aCopy.optionsDict = self.optionsDict
        return aCopy

    def actualSolve(self, lp: LpProblem, **kwargs: Any) -> LpSolveStats:
        """Solve a well formulated lp problem."""
        start = clocks()
        status, has_solution = self.solve_CBC(lp, **kwargs)
        stats = self.buildStats(lp, status, has_solution, start=start)
        # the MPS file is written without OBJSENSE, so a maximize problem reaches
        # CBC with its objective negated instead (no -max on the command line
        # either); CBC's log and best bound then come back in minimize sense and
        # need flipping back. An LP file (use_mps=False) keeps "Maximize" as-is.
        if kwargs.get("use_mps", True) and lp.sense == constants.LpMaximize:
            self.flipStatsSense(stats)
        return stats

    def available(self):
        """True if the solver is available"""
        return self.executable(self.path)

    def solve_CBC(
        self, lp: LpProblem, use_mps=True
    ) -> tuple[constants.LpSolveStatus, bool]:
        """Solve a MIP problem using CBC; returns why it stopped and whether it
        has a solution."""
        if not self.executable(self.path):
            raise PulpSolverError(
                f"Pulp: cannot execute {self.path} cwd: {os.getcwd()}"
            )
        tmpLp, tmpMps, tmpSol, tmpMst = self.create_tmp_files(
            lp.name, "lp", "mps", "sol", "mst"
        )
        if use_mps:
            (
                var_names_list,
                constr_names_list,
                objectiveName,
                pulp_names_in_column_order,
            ) = lp.writeMPS(tmpMps, rename=True)
            args = [self.path, tmpMps]
        else:
            written_vars = lp.writeLP(tmpLp)
            var_names_list = [v.name for v in written_vars]
            constr_names_list = [c.name for c in lp.constraints()]
            pulp_names_in_column_order = None
            args = [self.path, tmpLp]
        if self.optionsDict.get("warmStart", False):
            self.writesol(tmpMst, lp, var_names_list, constr_names_list)
            args.extend(["-mips", tmpMst])
        if self.timeLimit is not None:
            args.extend(["-sec", f"{self.timeLimit}"])
        if self.optionsDict.get("presolve") is not None:
            if self.optionsDict["presolve"]:
                # presolve is True: add 'presolve on'
                args.extend(["-presolve", "on"])
            else:
                # presolve is False: add 'presolve off'
                args.extend(["-presolve", "off"])
        if self.optionsDict.get("cuts") is not None:
            if self.optionsDict["cuts"]:
                # activate gomory, knapsack, and probing cuts
                args.extend(["-gomory", "on", "knapsack", "on", "probing", "on"])
            else:
                # turn off all cuts
                args.extend(["-cuts", "off"])
        options = self.options + self.getOptions()
        for option in options:
            # Option fragments (the user-supplied `options` and the
            # getOptions() output, e.g. "threads 4") are tokenised on
            # whitespace, as they were when the whole command was one
            # string: the solver expects them as separate tokens. The file
            # paths pulp generates (model, warm-start and solution files)
            # are added to `args` directly and always reach the solver as
            # single arguments.
            args.extend(("-" + option).split())
        if self.mip:
            args.append("-solve")
        else:
            args.append("-initialSolve")
        args.extend(["-printingOptions", "all"])
        args.extend(["-solution", tmpSol])
        logPath = self.optionsDict.get("logPath")
        if logPath:
            if self.msg:
                warnings.warn(
                    "`logPath` argument replaces `msg=1`. The output will be redirected to the log file."
                )
            pipe = open(self.optionsDict["logPath"], "w")
        else:
            pipe = self.get_pipe()
        log.debug(" ".join(args))
        if not self.msg and operating_system == "win":
            # Prevent flashing windows if used from a GUI application
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            cbc = subprocess.Popen(
                args, stdout=pipe, stderr=pipe, stdin=devnull, startupinfo=startupinfo
            )
        else:
            cbc = subprocess.Popen(args, stdout=pipe, stderr=pipe, stdin=devnull)
        if cbc.wait() != 0:
            if pipe:
                pipe.close()
            raise PulpSolverError(
                "Pulp: Error while trying to execute, use msg=True for more details"
                + self.path
            )
        try:
            pipe.close()
        except Exception:
            pass

        if not os.path.exists(tmpSol):
            raise PulpSolverError("Pulp: Error while executing " + self.path)
        (
            status,
            values,
            reducedCosts,
            shadowPrices,
            slacks,
            has_solution,
        ) = self.readsol_MPS(
            tmpSol,
            lp,
            var_names_list,
            constr_names_list,
            pulp_names_in_column_order=pulp_names_in_column_order,
        )
        lp.assignVarsVals(values)
        lp.assignVarsDj(reducedCosts)
        lp.assignConsPi(shadowPrices)
        lp.assignConsSlack(slacks, activity=True)
        self.delete_tmp_files(tmpMps, tmpLp, tmpSol, tmpMst)
        return status, has_solution

    def getOptions(self):
        params_eq = dict(
            gapRel="ratio {}",
            gapAbs="allow {}",
            threads="threads {}",
            strong="strong {}",
            timeMode="timeMode {}",
            maxNodes="maxNodes {}",
            randomSeed="randomSeed {}",
        )

        return [
            v.format(self.optionsDict[k])
            for k, v in params_eq.items()
            if self.optionsDict.get(k) is not None
        ]

    def readsol_MPS(
        self,
        filename: str,
        lp: LpProblem,
        variableNames: list[str],
        constraintNames: list[str],
        objectiveName: str | None = None,
        pulp_names_in_column_order: list[str] | None = None,
    ) -> tuple[
        constants.LpSolveStatus,
        dict[str, float],
        dict[str, float],
        dict[str, float],
        dict[str, float],
        bool,
    ]:
        """
        Read a CBC solution file generated from an mps or lp file (possible different names).

        ``variableNames`` are names as they appear in the solution file (column order).
        When ``rename=True`` on ``writeMPS``, pass ``pulp_names_in_column_order`` from
        ``writeMPS`` so file tokens map back to PuLP variable names.
        """
        if pulp_names_in_column_order is not None and len(
            pulp_names_in_column_order
        ) == len(variableNames):
            reverseVn = {
                variableNames[i]: pulp_names_in_column_order[i]
                for i in range(len(variableNames))
            }
        else:
            reverseVn = {
                variableNames[i]: variableNames[i] for i in range(len(variableNames))
            }
        values: dict[str, float] = {}
        reverseCn = {constraintNames[i]: c.name for i, c in enumerate(lp.constraints())}

        reducedCosts: dict[str, float] = {}
        shadowPrices: dict[str, float] = {}
        slacks: dict[str, float] = {}
        status, has_solution = self.get_status(filename)
        with open(filename) as f:
            for line in f:
                if len(line) <= 2:
                    break
                line = line.split()
                # incase the solution is infeasible
                if line[0] == "**":
                    line = line[1:]
                vn = line[1]
                val = line[2]
                dj = line[3]
                if vn in reverseVn:
                    values[reverseVn[vn]] = float(val)
                    reducedCosts[reverseVn[vn]] = float(dj)
                if vn in reverseCn:
                    slacks[reverseCn[vn]] = float(val)
                    shadowPrices[reverseCn[vn]] = float(dj)
        return status, values, reducedCosts, shadowPrices, slacks, has_solution

    def writesol(
        self,
        filename: str,
        lp: LpProblem,
        variableNames: list[str],
        constraintNames: list[str],
    ) -> bool:
        """
        Writes a CBC solution file generated from an mps / lp file (possible different names).

        ``variableNames`` must be in the same column order as the model file (exported columns).
        Returns True on success.
        """
        exported = lp.exported_variables()
        if len(variableNames) != len(exported):
            raise PulpSolverError(
                "COIN warm start: variableNames length does not match exported_variables()"
            )
        values = {v.name: v.value() if v.value() is not None else 0 for v in exported}
        value_lines = [
            (i, variableNames[i], values[exported[i].name], 0)
            for i in range(len(exported))
        ]
        lines = ["Stopped on time - objective value 0\n"]
        lines += ["{:>7} {} {:>15} {:>23}\n".format(*tup) for tup in value_lines]

        with open(filename, "w") as f:
            f.writelines(lines)

        return True

    def readsol_LP(
        self, filename: str, lp: LpProblem
    ) -> tuple[
        constants.LpSolveStatus,
        dict[str, float],
        dict[str, float],
        dict[str, float],
        dict[str, float],
        bool,
    ]:
        """
        Read a CBC solution file generated from an lp (good names).
        Returns status, values, reducedCosts, shadowPrices, slacks, has_solution.
        """
        exported = lp.exported_variables()
        variableNames = [v.name for v in exported]
        constraintNames = [c.name for c in lp.constraints()]
        return self.readsol_MPS(filename, lp, variableNames, constraintNames)

    def get_status(self, filename: str) -> tuple[constants.LpSolveStatus, bool]:
        """Read why CBC stopped, and whether it has a solution, off the first line
        of its solution file, e.g. ``Stopped on time - objective value 12``."""
        with open(filename) as f:
            line = f.readline()
        S = constants.LpSolveStatus
        if line.startswith("Optimal (within gap tolerance)"):
            return S.GapLimit, True
        if line.startswith("Optimal"):
            return S.Optimal, True
        if line.startswith(("Infeasible", "Integer infeasible")):
            return S.Infeasible, False
        if line.startswith("Unbounded"):
            return S.Unbounded, False
        if line.startswith("Stopped"):
            has_solution = "no integer solution" not in line
            # "iterations" also covers the node and solution limits, so it says
            # nothing more specific than "stopped"
            if line.startswith("Stopped on time"):
                return S.TimeLimit, has_solution
            if line.startswith(("Stopped on ctrl-c", "Stopped on difficulties")):
                return S.Interrupted, has_solution
            return S.Stopped, has_solution
        return S.Undefined, False


COIN = COIN_CMD


def COINMP_DLL_load_dll(path: list[str]):
    """
    function that loads the DLL useful for debugging installation problems
    path is a list of paths actually
    """
    if os.name == "nt":
        lib = ctypes.windll.LoadLibrary(str(path[-1]))
    else:
        # linux hack to get working
        mode = ctypes.RTLD_GLOBAL
        for libpath in path[:-1]:
            # RTLD_LAZY = 0x00001
            ctypes.CDLL(libpath, mode=mode)
        lib = ctypes.CDLL(path[-1], mode=mode)
    return lib


class COINMP_DLL(LpSolver):
    """
    The COIN_MP LP MIP solver (via a DLL or linux so)

    :param timeLimit: The number of seconds before forcing the solver to exit
    :param epgap: The fractional mip tolerance
    """

    name = "COINMP_DLL"
    COIN_INT_LOGLEVEL = 7
    COIN_REAL_MAXSECONDS = 16
    COIN_REAL_MIPMAXSEC = 19
    COIN_REAL_MIPFRACGAP = 34
    lib: Any = None
    try:
        lib = COINMP_DLL_load_dll(coinMP_path)
    except (ImportError, OSError):

        @classmethod
        def available(cls):
            """True if the solver is available"""
            return False

        def actualSolve(self, lp: LpProblem, **kwargs: Any) -> LpSolveStats:
            """Solve a well formulated lp problem."""
            raise PulpSolverError("COINMP_DLL: Not Available")

    else:
        lib.CoinGetInfinity.restype = ctypes.c_double
        lib.CoinGetVersionStr.restype = ctypes.c_char_p
        lib.CoinGetSolutionText.restype = ctypes.c_char_p
        lib.CoinGetObjectValue.restype = ctypes.c_double
        lib.CoinGetMipBestBound.restype = ctypes.c_double

        def __init__(
            self,
            cuts=1,
            presolve=1,
            dual=1,
            crash=0,
            scale=1,
            rounding=1,
            integerPresolve=1,
            strong=5,
            *args,
            **kwargs,
        ):
            LpSolver.__init__(self, *args, **kwargs)
            self.fracGap = None
            gapRel = self.optionsDict.get("gapRel")
            if gapRel is not None:
                self.fracGap = float(gapRel)
            if self.timeLimit is not None:
                self.timeLimit = float(self.timeLimit)
            # Todo: these options are not yet implemented
            self.cuts = cuts
            self.presolve = presolve
            self.dual = dual
            self.crash = crash
            self.scale = scale
            self.rounding = rounding
            self.integerPresolve = integerPresolve
            self.strong = strong

        def copy(self):
            """Make a copy of self"""
            aCopy = self.__class__(
                cuts=self.cuts,
                presolve=self.presolve,
                dual=self.dual,
                crash=self.crash,
                scale=self.scale,
                rounding=self.rounding,
                integerPresolve=self.integerPresolve,
                strong=self.strong,
                mip=self.mip,
                msg=self.msg,
                options=self.options,
                timeLimit=self.timeLimit,
                **self.optionsDict,
            )
            aCopy.fracGap = self.fracGap
            return aCopy

        @classmethod
        def available(cls):
            """True if the solver is available"""
            return True

        def getSolverVersion(self):
            """
            returns a solver version string

            example:
            >>> COINMP_DLL().getSolverVersion() # doctest: +ELLIPSIS
            '...'
            """
            return self.lib.CoinGetVersionStr()

        def actualSolve(self, lp: LpProblem, **kwargs: Any) -> LpSolveStats:
            """Solve a well formulated lp problem."""
            start = clocks()
            # TODO alter so that msg parameter is handled correctly
            self.debug = 0
            # initialise solver
            self.lib.CoinInitSolver("")
            # create problem
            self.hProb = hProb = self.lib.CoinCreateProblem(lp.name)
            # set problem options
            self.lib.CoinSetIntOption(
                hProb, self.COIN_INT_LOGLEVEL, ctypes.c_int(self.msg)
            )

            if self.timeLimit:
                if self.mip:
                    self.lib.CoinSetRealOption(
                        hProb, self.COIN_REAL_MIPMAXSEC, ctypes.c_double(self.timeLimit)
                    )
                else:
                    self.lib.CoinSetRealOption(
                        hProb,
                        self.COIN_REAL_MAXSECONDS,
                        ctypes.c_double(self.timeLimit),
                    )
            if self.fracGap:
                # Hopefully this is the bound gap tolerance
                self.lib.CoinSetRealOption(
                    hProb, self.COIN_REAL_MIPFRACGAP, ctypes.c_double(self.fracGap)
                )
            # CoinGetInfinity is needed for varibles with no bounds
            self.lib.CoinGetInfinity()
            if self.debug:
                print("Before getCoinMPArrays")
            (
                numVars,
                numRows,
                numels,
                rangeCount,
                objectSense,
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
                n2v,
                n2c,
            ) = self.getCplexStyleArrays(lp)
            self.lib.CoinLoadProblem(
                hProb,
                numVars,
                numRows,
                numels,
                rangeCount,
                objectSense,
                objectConst,
                objectCoeffs,
                lowerBounds,
                upperBounds,
                rowType,
                rhsValues,
                rangeValues,
                startsBase,
                lenBase,
                indBase,
                elemBase,
                colNames,
                rowNames,
                "Objective",
            )
            if lp.isMIP() and self.mip:
                self.lib.CoinLoadInteger(hProb, columnType)

            if not self.msg:
                self.lib.CoinRegisterMsgLogCallback(
                    hProb, ctypes.c_char_p(b""), ctypes.POINTER(ctypes.c_int)()
                )
            self.coinTime = -clock()
            self.lib.CoinOptimizeProblem(hProb, 0)
            self.coinTime += clock()

            S = constants.LpSolveStatus
            CoinLpStatus = {
                0: S.Optimal,
                1: S.Infeasible,
                2: S.Infeasible,
                3: S.Stopped,  # stopped on iterations or time
                4: S.Undefined,  # stopped on errors
                5: S.Interrupted,  # stopped by the user
                -1: S.Undefined,
            }
            self.lib.CoinGetSolutionStatus(hProb)
            self.lib.CoinGetSolutionText(hProb)
            self.lib.CoinGetObjectValue(hProb)

            # get the solution values
            NumVarDoubleArray = ctypes.c_double * numVars
            NumRowsDoubleArray = ctypes.c_double * numRows
            cActivity = NumVarDoubleArray()
            cReducedCost = NumVarDoubleArray()
            cSlackValues = NumRowsDoubleArray()
            cShadowPrices = NumRowsDoubleArray()
            self.lib.CoinGetSolutionValues(
                hProb,
                ctypes.byref(cActivity),
                ctypes.byref(cReducedCost),
                ctypes.byref(cSlackValues),
                ctypes.byref(cShadowPrices),
            )

            variablevalues = {}
            variabledjvalues = {}
            constraintpivalues = {}
            constraintslackvalues = {}
            best_bound = None
            if lp.isMIP() and self.mip:
                best_bound = self.lib.CoinGetMipBestBound(hProb)
            for i in range(numVars):
                variablevalues[self.n2v[i].name] = cActivity[i]
                variabledjvalues[self.n2v[i].name] = cReducedCost[i]
            lp.assignVarsVals(variablevalues)
            lp.assignVarsDj(variabledjvalues)
            # put pi and slack variables against the constraints
            for i in range(numRows):
                constraintpivalues[self.n2c[i]] = cShadowPrices[i]
                constraintslackvalues[self.n2c[i]] = cSlackValues[i]
            lp.assignConsPi(constraintpivalues)
            lp.assignConsSlack(constraintslackvalues)

            self.lib.CoinFreeSolver()
            status = CoinLpStatus[self.lib.CoinGetSolutionStatus(hProb)]
            return self.buildStats(
                lp,
                status,
                status == S.Optimal,
                start=start,
                best_bound=best_bound,
            )


if COINMP_DLL.available():
    COIN = COINMP_DLL  # type: ignore[assignment,misc]

yaposib_mod = import_optional("yaposib")


class YAPOSIB(LpSolver_API):
    """
    COIN OSI (via its python interface)

    Copyright Christophe-Marie Duquesne 2012

    The yaposib variables are available (after a solve) in var.solverVar
    The yaposib constraints are available in constraint.solverConstraint
    The Model is in prob.solverModel
    """

    name = "YAPOSIB"

    def __init__(
        self,
        mip=True,
        msg=True,
        timeLimit=None,
        epgap=None,
        solverName=None,
        **solverParams,
    ):
        """
        Initializes the yaposib solver.

        @param mip:          if False the solver will solve a MIP as
                             an LP
        @param msg:          displays information from the solver to
                             stdout
        @param timeLimit:    not supported
        @param epgap:        not supported
        @param solverParams: not supported
        """
        LpSolver.__init__(self, mip, msg)
        if solverName:
            self.solverName = solverName
        elif yaposib_mod is not None:
            self.solverName = yaposib_mod.available_solvers()[0]
        else:
            self.solverName = None

    @requires_solver_model
    def findSolutionValues(self, lp, result=None):
        model = lp.solverModel
        solutionStatus = model.status
        S = constants.LpSolveStatus
        yaposibLpStatus = {
            "optimal": S.Optimal,
            "undefined": S.Undefined,
            "abandoned": S.Interrupted,
            "infeasible": S.Infeasible,
            "limitreached": S.Stopped,
        }
        # populate pulp solution values
        for var in lp.exported_variables():
            var.varValue = var.solverVar.solution
            var.dj = var.solverVar.reducedcost
        # put pi and slack variables against the constraints
        for constr in lp.constraints():
            constr.pi = constr.solverConstraint.dual
            constr.slack = -constr.constant - constr.solverConstraint.activity
        if self.msg:
            print("yaposib status=", solutionStatus)
        status = yaposibLpStatus.get(solutionStatus, S.Undefined)
        return status, status == S.Optimal

    def available(self):
        """True if the solver is available"""
        return yaposib_mod is not None

    @requires_solver_model
    def callSolver(self, lp, *, changes=None, **kwargs):
        """Solves the problem with yaposib"""
        savestdout = None
        tmp = None
        if not self.msg:
            # close stdout to get rid of messages
            tmp = tempfile.NamedTemporaryFile(mode="w", delete=False)
            savestdout = os.dup(1)
            os.close(1)
            if os.dup(tmp.fileno()) != 1:
                raise PulpSolverError("couldn't redirect stdout - dup() error")
        lp.solverModel.solve(self.mip)
        if not self.msg and savestdout is not None:
            # reopen stdout
            os.close(1)
            os.dup(savestdout)
            os.close(savestdout)
            savestdout = None
        if not self.msg and tmp is not None:
            tmp.close()
            os.unlink(tmp.name)

    @requires("yaposib")
    def buildSolverModel(self, lp):
        """
        Takes the pulp lp model and translates it into a yaposib model
        """
        log.debug("create the yaposib model")
        lp.solverModel = yaposib_mod.Problem(self.solverName)
        prob = lp.solverModel
        prob.name = lp.name
        log.debug("set the sense of the problem")
        if lp.sense == constants.LpMaximize:
            prob.obj.maximize = True
        log.debug("add the variables to the problem")
        exported_vars = lp.exported_variables()
        for var in exported_vars:
            col = prob.cols.add(yaposib_mod.vec([]))
            col.name = var.name
            if math.isfinite(var.lowBound):
                col.lowerbound = var.lowBound
            if math.isfinite(var.upBound):
                col.upperbound = var.upBound
            if var.cat == constants.LpInteger:
                col.integer = True
            prob.obj[col.index] = lp.objective.get(var, 0.0)
            var.solverVar = col
        log.debug("add the Constraints to the problem")
        for constraint in lp.constraints():
            row = prob.rows.add(
                yaposib_mod.vec(
                    [(var.solverVar.index, value) for var, value in constraint.items()]
                )
            )
            if constraint.sense == constants.LpConstraintLE:
                row.upperbound = -constraint.constant
            elif constraint.sense == constants.LpConstraintGE:
                row.lowerbound = -constraint.constant
            elif constraint.sense == constants.LpConstraintEQ:
                row.upperbound = -constraint.constant
                row.lowerbound = -constraint.constant
            else:
                raise PulpSolverError("Detected an invalid constraint type")
            row.name = constraint.name
            constraint.solverConstraint = row


cylp_mod = import_optional("cylp.cy")
np = import_optional("numpy")


class CYLP(LpSolver_API):
    """
    The CyLP solver: COIN-OR Clp (LP) and Cbc (MIP) through their cython bindings.

    The CyLP model is available (after a solve) in lp.solverModel: a ``CyCbcModel``
    when the problem was solved as a MIP, a ``CyClpSimplex`` otherwise.
    """

    # https://github.com/coin-or/CyLP
    name = "CyLP"
    # the log goes to the file instead of the console (see :meth:`_logging`)
    logPathSilencesMsg = True

    def __init__(
        self,
        mip=True,
        msg=True,
        gapAbs=None,
        gapRel=None,
        threads=None,
        timeLimit=None,
        maxNodes=None,
        maxSolutions=None,
        maxIterations=None,
        presolve=None,
        logPath=None,
        **solverParams,
    ):
        """
        :param bool mip: if False, assume LP even if integer variables
        :param bool msg: if False, no log is shown
        :param float gapRel: relative gap tolerance for the solver to stop (in fraction)
        :param float gapAbs: absolute gap tolerance for the solver to stop
        :param int threads: sets the maximum number of threads
        :param float timeLimit: maximum time for solver (in seconds), only used by
            Cbc: CyLP offers no time limit for Clp
        :param int maxNodes: max number of nodes during branching, only used by Cbc
        :param int maxSolutions: stop after finding this many solutions, only used by Cbc
        :param int maxIterations: max number of simplex iterations, only used by Clp
        :param bool presolve: if False, Clp solves without presolve, only used by Clp
        :param str logPath: path to the log file; the log goes there instead of
            the console
        :param dict solverParams: attributes of the Clp or Cbc model being
            solved, e.g. ``primalTolerance`` (Clp) or ``allowableGap`` (Cbc);
            ``resolveMethod`` (``"primal"`` or ``"dual"``) forces Clp's simplex
            on a resolve, chosen from the changes otherwise; ``perturbation`` is
            Clp's (``setPerturbation``, e.g. 50: always perturb), on every solve
        """
        super().__init__(
            mip=mip,
            msg=msg,
            timeLimit=timeLimit,
            maxNodes=maxNodes,
            maxSolutions=maxSolutions,
            maxIterations=maxIterations,
            presolve=presolve,
            logPath=logPath,
            **solverParams,
        )
        self.gapAbs = gapAbs
        self.gapRel = gapRel
        self.threads = threads

    def available(self):
        return cylp_mod is not None and np is not None

    @requires("cylp.cy")
    def canUpdate(self, lp: LpProblem) -> bool:
        """Only a Clp (LP) model is updated; Cbc (MIP) ones are built again."""
        return not self.isCbcModel(lp) and not (lp.isMIP() and self.mip)

    @staticmethod
    def isCbcModel(lp: LpProblem) -> bool:
        """Whether lp.solverModel is a Cbc (MIP) model rather than a Clp (LP) one"""
        return isinstance(lp.solverModel, cylp_mod.CyCbcModel)

    @requires("cylp.cy", "numpy")
    def buildSolverModel(self, lp: LpProblem) -> None:
        """
        Takes the pulp lp model and translates it into a CyLP model.

        Every variable is a column, used or not: column j is the variable with
        id j (as row i is the constraint with id i), so that a resolve only
        appends.
        """
        lp.checkDuplicateVars()
        variables = lp.variables()
        constraints = lp.constraints()
        # the rows first, empty: the columns are added with their entries in them
        columns: list[tuple[list[int], list[float]]] = [([], []) for _ in variables]
        for constraint in constraints:
            for var, coefficient in constraint.items():
                rows, values = columns[var.id]
                rows.append(constraint.id)
                values.append(coefficient)
        objective = np.zeros(len(variables))
        for var, coefficient in lp.objective.items():
            objective[var.id] = coefficient
        model = cylp_mod.CyClpSimplex()
        _add_rows(model, [c._constr for c in constraints], with_entries=False)
        _add_columns(
            model,
            [v.lowBound for v in variables],
            [v.upBound for v in variables],
            objective,
            columns,
        )
        if lp.sense == constants.LpMaximize:
            model.optimizationDirection = "max"
        if lp.isMIP() and self.mip:
            for var in variables:
                if var.cat == constants.LpInteger:
                    model.setInteger(var.id)
            model = model.getCbcModel()
        lp.solverModel = model
        self._start_tracking(lp)

    @requires("cylp.cy", "numpy")
    @requires_solver_model
    def applyChanges(self, lp: LpProblem, changes: _rustcore.ModelChanges) -> None:
        """Update the Clp model ``lp.solverModel`` with the edits made to ``lp``
        since it was last solved (``changes``, from :meth:`_take_changes`),
        keeping the basis.

        Clp cannot change an entry of the matrix: editing a coefficient of an
        existing variable in an existing constraint (``remove_variables``
        included) rebuilds it.
        """
        model: Any = lp.solverModel
        rmodel = lp._model
        old_entries, columns = self._split_coefficients(lp, changes, model.nVariables)
        if old_entries:
            raise _RebuildNeeded

        if changes.sense_changed:
            model.optimizationDirection = (
                "max" if lp.sense == constants.LpMaximize else "min"
            )

        if changes.new_cols:
            rvars = [rmodel.get_variable(j) for j in changes.new_cols]
            _add_columns(
                model,
                [v.lb for v in rvars],
                [v.ub for v in rvars],
                rmodel.objective_coefficients(changes.new_cols),
                [columns.get(j, ([], [])) for j in changes.new_cols],
            )

        if changes.new_rows:
            _add_rows(model, [rmodel.get_constraint(i) for i in changes.new_rows])

        for i in changes.row_bounds:
            lb, ub = _cylp_row_bounds(rmodel.get_constraint(i))
            model.setRowLower(i, lb)
            model.setRowUpper(i, ub)

        for j in changes.var_bounds:
            rvar = rmodel.get_variable(j)
            model.setColumnLower(j, rvar.lb)
            model.setColumnUpper(j, rvar.ub)

        if changes.objective_replaced:
            cols = list(range(model.nVariables))
        else:
            cols = changes.obj_coeffs
        for j, cost in zip(cols, rmodel.objective_coefficients(cols)):
            model.setObjectiveCoefficient(j, cost)

    @requires_solver_model
    def callSolver(
        self,
        lp: LpProblem,
        *,
        changes: _rustcore.ModelChanges | None = None,
        **kwargs: Any,
    ) -> None:
        """Solves the problem with Cbc if it is a MIP, with Clp otherwise"""
        model: Any = lp.solverModel
        if not self.isCbcModel(lp):
            # set on every solve: a resolve keeps the model, and its last limit
            model.maxNumIteration = self.optionsDict.get(
                "maxIterations", _CLP_MAX_ITERATIONS
            )
            if (perturbation := self.optionsDict.get("perturbation")) is not None:
                model.setPerturbation(perturbation)
        # the other options are attributes of the Clp or Cbc model, e.g.
        # primalTolerance or allowableGap; an unknown one raises AttributeError
        for key, value in self.optionsDict.items():
            if key not in _CYLP_OPTIONS:
                setattr(model, key, value)
        if changes is not None:
            # the dual simplex suits a basis made primal infeasible (new rows,
            # new bounds), the primal one a basis made dual infeasible (new
            # columns); ``resolveMethod`` ("primal" or "dual") forces one
            method = self.optionsDict.get("resolveMethod")
            if method is None:
                dual = changes.new_rows or changes.row_bounds or changes.var_bounds
                method = "dual" if dual else "primal"
            if method not in ("primal", "dual"):
                raise ValueError(f"unknown resolveMethod {method!r}")
            with self._logging(model):
                if method == "dual":
                    model.dual()
                else:
                    model.primal()
        elif self.isCbcModel(lp):
            if self.timeLimit is not None:
                model.maximumSeconds = self.timeLimit
            if self.gapRel is not None:
                model.allowableFractionGap = self.gapRel
            if self.gapAbs is not None:
                model.allowableGap = self.gapAbs
            if self.threads is not None:
                model.numberThreads = self.threads
            if (max_nodes := self.optionsDict.get("maxNodes")) is not None:
                model.maximumNodes = max_nodes
            if (max_solutions := self.optionsDict.get("maxSolutions")) is not None:
                model.maximumSolutions = max_solutions
            with self._logging(model):
                model.solve()
        else:
            presolve = self.optionsDict.get("presolve", True)
            with self._logging(model):
                model.initialSolve(presolve="on" if presolve else "off")

    @contextlib.contextmanager
    def _logging(self, model: Any) -> Iterator[None]:
        """Send the log of a solve inside the block where it is asked for.

        Clp and Cbc print to the process's standard output and the bindings
        offer no log file, so with ``logPath`` the file descriptor of standard
        output itself points to that file during the block. ``msg=False``
        without ``logPath`` silences them.
        """
        logPath = self.optionsDict.get("logPath")
        model.logLevel = 1 if self.msg or logPath else 0
        if not logPath:
            yield
            return
        if self.msg:
            warnings.warn(
                "`logPath` argument replaces `msg=1`. The output will be redirected to the log file."
            )
        with open(logPath, "w") as log_file, _redirect_c_stdout(log_file):
            yield

    @requires_solver_model
    def findSolutionValues(
        self, lp: LpProblem, result: Any = None
    ) -> tuple[constants.LpSolveStatus, bool]:
        S = constants.LpSolveStatus
        model = lp.solverModel
        is_mip = self.isCbcModel(lp)
        if is_mip:
            status = cylpCbcStatus.get(model.status, S.Undefined)
            if status == S.Undefined and model.status.startswith("stopped"):
                status = S.Stopped
            has_solution = model.solutionCount > 0 and status not in (
                S.Infeasible,
                S.Unbounded,
            )
        else:
            status = cylpClpStatus.get(model.getStatusCode(), S.Undefined)
            has_solution = status == S.Optimal
        # column j is the variable with id j, row i the constraint with id i
        values = model.primalVariableSolution
        lp._model.set_variable_values([(j, float(v)) for j, v in enumerate(values)])
        if not is_mip:
            reduced_costs = model.dualVariableSolution
            lp._model.set_variable_djs(
                [(j, float(v)) for j, v in enumerate(reduced_costs)]
            )
            duals = model.dualConstraintSolution
            activities = model.primalConstraintSolution
            for constr in lp.constraints():
                constr.pi = float(duals[constr.id])
                constr.slack = -constr.constant - float(activities[constr.id])
        return status, has_solution

    @requires_solver_model
    def findBestBound(self, lp: LpProblem) -> float | None:
        """The best bound Cbc proved on a MIP with a solution, in the problem's
        sense, or None."""
        if not self.isCbcModel(lp) or lp.solverModel.solutionCount == 0:
            return None
        bound = lp.solverModel.bestPossibleObjValue
        if not math.isfinite(bound) or abs(bound) >= 1e30:
            return None
        # the bound is in the problem's sense, without the objective's constant
        constant = lp.objective.constant if lp.objective is not None else 0
        return bound + constant


def _flush_c_stdout() -> None:
    """Flush the C library's buffer of standard output, where Clp and Cbc print.

    ``CDLL(None)`` is the process's own C library on Linux and macOS, but it
    raises on Windows: there the C runtime is the Universal CRT (ucrtbase),
    which Python and the MSVC builds of Clp and Cbc share.
    """
    libc = ctypes.cdll.ucrtbase if sys.platform == "win32" else ctypes.CDLL(None)
    libc.fflush(None)


@contextlib.contextmanager
def _redirect_c_stdout(file: IO[str]) -> Iterator[None]:
    """Point the process's standard output (the file descriptor, where Clp and
    Cbc print) to ``file`` during the block."""
    sys.stdout.flush()
    _flush_c_stdout()
    saved = os.dup(1)
    try:
        os.dup2(file.fileno(), 1)
        yield
    finally:
        _flush_c_stdout()
        os.dup2(saved, 1)
        os.close(saved)


def _add_columns(
    model: Any,
    lower: Iterable[float],
    upper: Iterable[float],
    objective: Iterable[float],
    columns: list[tuple[list[int], list[float]]],
) -> None:
    """Append columns to a Clp model in one call; ``columns`` holds the
    ``(rows, values)`` entries of each one, in existing rows."""
    starts = [0]
    for rows, _ in columns:
        starts.append(starts[-1] + len(rows))
    model.addVariables(
        len(columns),
        np.array(list(lower), dtype=np.float64),
        np.array(list(upper), dtype=np.float64),
        np.array(list(objective), dtype=np.float64),
        np.array(starts, dtype=np.int32),
        np.array([i for rows, _ in columns for i in rows], dtype=np.int32),
        np.array([a for _, values in columns for a in values], dtype=np.float64),
    )


def _add_rows(
    model: Any, rconstrs: list[_rustcore.Constraint], with_entries: bool = True
) -> None:
    """Append constraints of the Rust model to a Clp model in one call.

    :param with_entries: also add their entries, in existing columns
    """
    bounds = [_cylp_row_bounds(c) for c in rconstrs]
    starts = [0]
    columns: list[int] = []
    values: list[float] = []
    for rconstr in rconstrs:
        if with_entries:
            for rvar, coefficient in rconstr.items():
                columns.append(rvar.id())
                values.append(coefficient)
        starts.append(len(columns))
    model.addConstraints(
        len(rconstrs),
        np.array([lb for lb, _ in bounds], dtype=np.float64),
        np.array([ub for _, ub in bounds], dtype=np.float64),
        np.array(starts, dtype=np.int32),
        np.array(columns, dtype=np.int32),
        np.array(values, dtype=np.float64),
    )


def _cylp_row_bounds(rconstr: _rustcore.Constraint) -> tuple[float, float]:
    """``(lower, upper)`` bounds of a row of the Rust model."""
    rhs = rconstr.rhs
    if rconstr.sense == _rustcore.Sense.LessEqual:
        return -math.inf, rhs
    if rconstr.sense == _rustcore.Sense.GreaterEqual:
        return rhs, math.inf
    return rhs, rhs


# the default of ClpSimplex::maximumIterations(), i.e. no limit
_CLP_MAX_ITERATIONS = 2147483647

# the options of CYLP that pulp reads itself, rather than model attributes
_CYLP_OPTIONS = (
    "maxNodes",
    "maxSolutions",
    "maxIterations",
    "presolve",
    "logPath",
    "warmStart",
    "resolveMethod",
    "perturbation",
)

cylpClpStatus = {
    # status codes of ClpSimplex::status()
    0: constants.LpSolveStatus.Optimal,
    1: constants.LpSolveStatus.Infeasible,
    2: constants.LpSolveStatus.Unbounded,
    # on iterations or time, and CyLP offers no time limit for Clp
    3: constants.LpSolveStatus.IterationLimit,
    5: constants.LpSolveStatus.Stopped,  # by event handler
}

cylpCbcStatus = {
    # status strings of CyCbcModel.status
    "solution": constants.LpSolveStatus.Optimal,
    "stopped on gap": constants.LpSolveStatus.Optimal,
    "relaxation infeasible": constants.LpSolveStatus.Infeasible,
    "problem proven infeasible": constants.LpSolveStatus.Infeasible,
    "linear relaxation unbounded": constants.LpSolveStatus.Unbounded,
    "relaxation abandoned": constants.LpSolveStatus.Stopped,
}
