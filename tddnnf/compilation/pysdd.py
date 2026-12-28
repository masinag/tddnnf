from __future__ import annotations

from array import array
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Any, Self

import pysmt.operators as op
from pysdd.sdd import SddManager, SddNode, Vtree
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


class PySddCompiledTarget(PropCompiledTarget):
    """A propositionally compiled SDD target backed by PySDD."""

    def __init__(self, root: SddNode, manager: SddManager, remapping: Mapping[int, int] | None = None) -> None:
        self._remapping = MappingProxyType(
            dict(remapping) if remapping else {i: i for i in range(1, manager.var_count() + 1)}
        )
        self._root = root
        self._manager = manager

    @property
    def remapping(self) -> Mapping[int, int]:
        return self._remapping

    @property
    def root(self) -> SddNode:
        return self._root

    @property
    def manager(self) -> SddManager:
        return self._manager

    def walk_nodes(self) -> Iterator[SddNode]:
        """Yield each node once, after its children."""
        seen: set[int] = set()
        stack = [(self.root, False)]
        while stack:
            node, expanded = stack.pop()
            if node.id in seen:
                continue
            if not expanded and node.is_decision():
                stack.append((node, True))
                for prime, sub in node.elements():
                    stack.extend(((sub, False), (prime, False)))
                continue
            seen.add(node.id)
            yield node

    def dag_size(self) -> DagSize:
        vertices = edges = 0
        for node in self.walk_nodes():
            vertices += 1
            if node.is_decision():
                edges += 2 * node.node_size()
        return DagSize(vertices, edges)

    def to_d4target(self) -> D4CompiledTarget:
        """Emit each SDD decision as a disjunction of decomposable prime/sub conjunctions."""
        declarations: list[str] = []
        edges: list[str] = []
        terms: dict[int, list[tuple[int, int, int]]] = {}
        node_ids: dict[int, int] = {}
        pending: list[SddNode] = []
        variable_ids: dict[int, int] = {}
        atoms = {native: atom for atom, native in self.remapping.items()}

        def declare(kind: str) -> int:
            index = len(declarations) + 1
            declarations.append(f"{kind} {index} 0")
            return index

        def visit(node: SddNode) -> int:
            if node.id not in node_ids:
                kind = "t" if node.is_true() else "f" if node.is_false() else "o"
                node_ids[node.id] = declare(kind)
                pending.append(node)
            return node_ids[node.id]

        visit(self.root)
        while pending:
            node = pending.pop()
            source = node_ids[node.id]
            if node.is_literal():
                literal = node.literal
                atom = atoms[abs(literal)]
                variable = variable_ids.setdefault(atom, len(variable_ids) + 1)
                # literals are represented by an OR node with a single TRUE child and the literal propagated.
                edges.append(f"{source} {visit(self.manager.true())} {variable if literal > 0 else -variable} 0")
            elif node.is_decision():
                terms[source] = [(declare("a"), visit(prime), visit(sub)) for prime, sub in node.elements()]

        # Keep discovery order for variable IDs, then emit each decision after its children.
        stack = [(1, False)]
        while stack:
            source, expanded = stack.pop()
            if source not in terms:
                continue
            if not expanded:
                stack.append((source, True))
                for _, prime_id, sub_id in terms[source]:
                    stack.extend(((prime_id, False), (sub_id, False)))
                continue
            for term, prime_id, sub_id in terms.pop(source):
                edges.append(f"{term} {prime_id} 0")
                edges.append(f"{term} {sub_id} 0")
                edges.append(f"{source} {term} 0")

        return D4CompiledTarget("\n".join([*declarations, *edges, ""]), len(variable_ids), variable_ids)

    def to_pysmt(self, abstr: Abstractor, mgr: FormulaManager) -> FNode:
        formulas: dict[int, FNode] = {}
        inverse = {native: abstraction for abstraction, native in self.remapping.items()}
        for node in self.walk_nodes():
            if node.is_true():
                result = mgr.TRUE()
            elif node.is_false():
                result = mgr.FALSE()
            elif node.is_literal():
                lit = node.literal
                atom = abstr.get_atom(inverse[abs(lit)])
                result = atom if lit > 0 else mgr.Not(atom)
            else:
                result = mgr.Or(mgr.And(formulas[prime.id], formulas[sub.id]) for prime, sub in node.elements())
            formulas[node.id] = result
        return formulas[self.root.id]

    def save(self, directory: Path) -> None:
        with saving_to(directory) as temporary_directory:
            temporary_directory.mkdir()
            self.manager.save(str(temporary_directory / "circuit.sdd").encode(), self.root)
            self.manager.vtree().save(str(temporary_directory / "circuit.vtree").encode())
            write_metadata(
                temporary_directory,
                "sdd",
                codec="pysdd",
                files=["circuit.sdd", "circuit.vtree"],
                var_count=self.manager.var_count(),
                remapping={str(k): v for k, v in self.remapping.items()},
            )

    @classmethod
    def load(cls, directory: Path) -> Self:
        directory = Path(directory)
        data = read_metadata(directory)
        remapping = {int(k): v for k, v in data["remapping"].items()}
        vtree_path = directory / "circuit.vtree"
        if not vtree_path.is_file():
            raise FileNotFoundError(vtree_path)
        tree = Vtree.from_file(str(vtree_path).encode())
        manager = SddManager.from_vtree(tree)
        manager.auto_gc_and_minimize_off()
        root = manager.read_sdd_file(str(directory / "circuit.sdd").encode())
        return cls(root, manager, remapping)


class PySddWalker(DagWalker):
    """Walks an SMT formula, building an SDD via recursive `apply`.

    Atoms are mapped to SDD variables through a `abstractor`, and Boolean-operator nodes are translated into the
    corresponding SDD operations.
    """

    def __init__(self, manager: SddManager, abstractor: Abstractor, remapping: Mapping[int, int]) -> None:
        DagWalker.__init__(self)
        self._mgr = manager
        self._abs = abstractor
        self._remapping = remapping

    def walk_symbol(self, formula: FNode, args: tuple[SddNode, ...], **kwargs: Any) -> SddNode | None:
        if not formula.is_symbol(BOOL):
            return None
        assert formula in self._abs, f"atom {formula} not pre-registered in abstractor"
        idx = self._abs.get_id(formula)
        return self._mgr.literal(self._remapping[idx])

    @handles(*op.CONSTANTS)
    def walk_constant(self, formula: FNode, args: tuple[SddNode, ...], **kwargs: Any) -> SddNode | None:
        if not formula.is_bool_constant():
            return None
        return self._mgr.true() if formula.is_true() else self._mgr.false()

    @handles(*op.THEORY_OPERATORS)
    def walk_theory_op(self, formula: FNode, args: tuple[SddNode, ...], **kwargs: Any) -> SddNode | None:
        return None

    @handles(*op.RELATIONS)
    def walk_theory_atom(self, formula: FNode, args: tuple[SddNode, ...], **kwargs: Any) -> SddNode:
        assert formula in self._abs, f"atom {formula} not pre-registered in abstractor"
        idx = self._abs.get_id(formula)
        return self._mgr.literal(self._remapping[idx])

    def walk_not(self, formula: FNode, args: tuple[SddNode, ...], **kwargs: Any) -> SddNode:
        return ~args[0]

    def walk_and(self, formula: FNode, args: tuple[SddNode, ...], **kwargs: Any) -> SddNode:
        result = args[0]
        for arg in args[1:]:
            result = result & arg
        return result

    def walk_or(self, formula: FNode, args: tuple[SddNode, ...], **kwargs: Any) -> SddNode:
        result = args[0]
        for arg in args[1:]:
            result = result | arg
        return result

    def walk_implies(self, formula: FNode, args: tuple[SddNode, ...], **kwargs: Any) -> SddNode:
        return ~args[0] | args[1]

    def walk_iff(self, formula: FNode, args: tuple[SddNode, ...], **kwargs: Any) -> SddNode:
        return (args[0] & args[1]) | (~args[0] & ~args[1])

    def walk_ite(self, formula: FNode, args: tuple[SddNode, ...], **kwargs: Any) -> SddNode:
        return (args[0] & args[1]) | (~args[0] & args[2])

    def translate(self, formula: FNode) -> SddNode:
        result = self.walk(formula)
        assert result is not None, f"walk returned None for {formula}"
        return result


class PySddCompiler(PropCompiler[PySddCompiledTarget]):
    """PropCompiler that compiles an SMT formula into an SDD via PySDD"""

    def __init__(self, vtree_type: str = "balanced", auto_gc_and_minimize: bool = True) -> None:
        """Configure the native vtree and joint automatic GC/minimization setting.

        Args:
            vtree_type: One of "right", "left", "vertical", "balanced", "random".
            auto_gc_and_minimize: Boolean enabling both native automatic garbage collection and minimization
                (default True).

        Raises:
            ValueError: If the vtree name is unsupported by the native library.
        """
        if vtree_type not in ("right", "left", "vertical", "balanced", "random"):
            raise ValueError(f"Unsupported vtree_type: {vtree_type!r}")
        self._vtree_type = vtree_type
        self._auto_gc_and_minimize = auto_gc_and_minimize

    def compile(
        self,
        phi: FNode,
        abstractor: Abstractor,
        *,
        all_atoms: Sequence[FNode],
        exists_atoms: Sequence[FNode] = (),
        forall_atoms: Sequence[FNode] = (),
        computation_logger: dict[str, Any] | None = None,
    ) -> PySddCompiledTarget:
        retained = compilation_vocabulary(phi, all_atoms, exists_atoms, forall_atoms)
        assert all(atom in abstractor for atom in all_atoms), "Abstraction must be prepared before compilation"
        stats = StatsCollector(computation_logger)
        with stats.track_time("compile_time"):
            atoms = all_atoms
            ids = sorted(abstractor.get_id(atom) for atom in atoms)
            remapping = {idx: native for native, idx in enumerate(ids, 1)}
            var_count = max(len(ids), 1)
            vtree = Vtree(var_count=var_count, vtree_type=self._vtree_type)
            mgr = SddManager.from_vtree(vtree)
            if self._auto_gc_and_minimize:
                mgr.auto_gc_and_minimize_on()
            else:
                mgr.auto_gc_and_minimize_off()
            walker = PySddWalker(mgr, abstractor, remapping)
            root = walker.translate(phi)
            with stats.track_time("forget_time"):
                quantified = forall_atoms or exists_atoms
                if quantified:
                    exists_map = array("i", [0]) * (mgr.var_count() + 1)
                    for atom in quantified:
                        exists_map[remapping[abstractor.get_id(atom)]] = 1
                    root = (
                        ~mgr.exists_multiple(exists_map, ~root)
                        if forall_atoms
                        else mgr.exists_multiple(exists_map, root)
                    )
            stats.log("n_atoms", len(atoms))
            stats.log("n_proj_vars", len(retained))
            return PySddCompiledTarget(root, mgr, remapping)
