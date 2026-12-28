from collections.abc import Sequence
from pathlib import Path
from typing import Any, Self

import pysmt.operators as op
from dd.cudd import BDD, Function
from pysmt.fnode import FNode
from pysmt.formula import FormulaManager
from pysmt.typing import BOOL
from pysmt.walkers import DagWalker, handles

from tddnnf.compilation.compiler import PropCompiler
from tddnnf.compilation.d4 import D4CompiledTarget
from tddnnf.compilation.targets import DagSize, PropCompiledTarget
from tddnnf.core.abstraction import Abstractor
from tddnnf.core.persistence import read_metadata, saving_to, write_metadata
from tddnnf.core.pysmt_utils import compilation_vocabulary
from tddnnf.core.stats_collector import StatsCollector


class CuddCompiledTarget(PropCompiledTarget):
    """A propositionally compiled OBDD target backed by CUDD."""

    def __init__(self, root: Function, manager: BDD) -> None:
        self._root = root
        self._manager = manager

    @property
    def root(self) -> Function:
        return self._root

    @property
    def manager(self) -> BDD:
        return self._manager

    def dag_size(self) -> DagSize:
        seen: set[int] = set()
        edges = 0
        stack = [self._root]

        while stack:
            node = stack.pop()
            node_key = int(node)
            if node_key in seen:
                continue
            seen.add(node_key)
            if node.var is None:
                continue
            edges += 2
            stack.append(node.high)
            stack.append(node.low)

        return DagSize(vertices=int(self._root.dag_size), edges=edges)

    def to_d4target(self) -> D4CompiledTarget:
        """Encode the signed BDD as d4 decisions over its support in CUDD level order."""
        order = sorted(self.root.support, key=self.manager.level_of_var)
        variable_ids = {name: index for index, name in enumerate(order, 1)}
        node_ids: dict[Function, int] = {}
        pending = [(self.root, False)]
        lines: list[str] = []
        while pending:
            node, expanded = pending.pop()
            if not expanded:
                if node in node_ids:
                    continue
                source = node_ids[node] = len(node_ids) + 1
                if node.var is None:
                    lines.append(f"{'f' if node.negated else 't'} {source} 0")
                    continue
                lines.append(f"o {source} 0")

            # CUDD returns the regular node's children even for a complemented reference.
            low, high = (~node.low, ~node.high) if node.negated else (node.low, node.high)
            if not expanded:
                pending.extend(((node, True), (high, False), (low, False)))
            else:
                source = node_ids[node]
                variable = variable_ids[node.var]
                lines.append(f"{source} {node_ids[low]} -{variable} 0")
                lines.append(f"{source} {node_ids[high]} {variable} 0")

        remapping = {int(name[1:]): index for name, index in variable_ids.items()}
        return D4CompiledTarget("\n".join(lines) + "\n", len(order), remapping)

    def save(self, directory: Path) -> None:
        with saving_to(directory) as temporary_directory:
            temporary_directory.mkdir()
            order = sorted(self.manager.vars, key=self.manager.level_of_var)
            self.manager.dump(str(temporary_directory / "circuit.dddmp"), [self.root])
            write_metadata(
                temporary_directory,
                "obdd",
                codec="dddmp-2.0",
                files=["circuit.dddmp"],
                var_count=len(order),
                variable_order=order,
            )

    def to_pysmt(self, abstr: Abstractor, mgr: FormulaManager) -> FNode:
        formulas: dict[Function, FNode] = {}
        pending = [(self.root, False)]
        while pending:
            node, expanded = pending.pop()
            if node in formulas:
                continue
            if node.var is None:
                formulas[node] = mgr.Bool(not node.negated)
            elif not expanded:
                pending.extend(((node, True), (node.low, False), (node.high, False)))
            else:
                atom = abstr.get_atom(int(node.var[1:]))
                high, low = formulas[node.high], formulas[node.low]
                result = mgr.Or(mgr.And(atom, high), mgr.And(mgr.Not(atom), low))
                formulas[node] = mgr.Not(result) if node.negated else result
        return formulas[self.root]

    @classmethod
    def load(cls, directory: Path) -> Self:
        directory = Path(directory)
        data = read_metadata(directory)
        order = data["variable_order"]
        manager = BDD()
        manager.configure(reordering=False)
        manager.declare(*order)
        (root,) = manager.load(str(directory / "circuit.dddmp"))
        return cls(root, manager)


class CuddWalker(DagWalker):
    """Walks an SMT formula, building an OBDD via recursive `apply`.

    Atoms are mapped to OBDD variables through a `abstractor`, and Boolean-operator nodes are translated into the
    corresponding OBDD operations.
    """

    def __init__(self, manager: BDD, abstractor: Abstractor) -> None:
        DagWalker.__init__(self)
        self._mgr = manager
        self._abs = abstractor

    def walk_symbol(self, formula: FNode, args: tuple[Function, ...], **kwargs: Any) -> Function | None:
        if not formula.is_symbol(BOOL):
            return None
        assert formula in self._abs, f"atom {formula} not pre-registered in abstractor"
        idx = self._abs.get_id(formula)
        return self._mgr.var(f"b{idx}")

    @handles(*op.CONSTANTS)
    def walk_constant(self, formula: FNode, args: tuple[Function, ...], **kwargs: Any) -> Function | None:
        if not formula.is_bool_constant():
            return None
        return self._mgr.true if formula.is_true() else self._mgr.false

    @handles(*op.THEORY_OPERATORS)
    def walk_theory_op(self, formula: FNode, args: tuple, **kwargs: Any) -> None:
        return None

    @handles(*op.RELATIONS)
    def walk_theory_atom(self, formula: FNode, args: tuple, **kwargs: Any) -> Function:
        assert formula in self._abs, f"atom {formula} not pre-registered in abstractor"
        idx = self._abs.get_id(formula)
        return self._mgr.var(f"b{idx}")

    def walk_not(self, formula: FNode, args: tuple[Function, ...], **kwargs: Any) -> Function:
        return ~args[0]

    def walk_and(self, formula: FNode, args: tuple[Function, ...], **kwargs: Any) -> Function:
        result = args[0]
        for arg in args[1:]:
            result = result & arg
        return result

    def walk_or(self, formula: FNode, args: tuple[Function, ...], **kwargs: Any) -> Function:
        result = args[0]
        for arg in args[1:]:
            result = result | arg
        return result

    def walk_implies(self, formula: FNode, args: tuple[Function, ...], **kwargs: Any) -> Function:
        return ~args[0] | args[1]

    def walk_iff(self, formula: FNode, args: tuple[Function, ...], **kwargs: Any) -> Function:
        return (args[0] & args[1]) | (~args[0] & ~args[1])

    def walk_ite(self, formula: FNode, args: tuple[Function, ...], **kwargs: Any) -> Function:
        return (args[0] & args[1]) | (~args[0] & args[2])

    def translate(self, formula: FNode) -> Function:
        result = self.walk(formula)
        assert result is not None, f"walk returned None for {formula}"
        return result


class CuddCompiler(PropCompiler[CuddCompiledTarget]):
    """Compile the abstraction of an SMT formula into an OBDD via CUDD."""

    def compile(
        self,
        phi: FNode,
        abstractor: Abstractor,
        *,
        all_atoms: Sequence[FNode],
        exists_atoms: Sequence[FNode] = (),
        forall_atoms: Sequence[FNode] = (),
        computation_logger: dict[str, Any] | None = None,
    ) -> CuddCompiledTarget:
        retained = compilation_vocabulary(phi, all_atoms, exists_atoms, forall_atoms)
        assert all(atom in abstractor for atom in all_atoms), "Abstraction must be prepared before compilation"
        stats = StatsCollector(computation_logger)
        with stats.track_time("compile_time"):
            atoms = all_atoms
            mgr = BDD()
            for i in sorted(abstractor.get_id(atom) for atom in atoms):
                mgr.declare(f"b{i}")
            walker = CuddWalker(mgr, abstractor)
            root = walker.translate(phi)
            with stats.track_time("forget_time"):
                universal = [f"b{abstractor.get_id(atom)}" for atom in forall_atoms]
                existential = [f"b{abstractor.get_id(atom)}" for atom in exists_atoms]
                if universal:
                    root = ~(~root).exist(*universal)
                if existential:
                    root = root.exist(*existential)
            stats.log("n_atoms", len(atoms))
            stats.log("n_proj_vars", len(retained))
            return CuddCompiledTarget(root, mgr)
