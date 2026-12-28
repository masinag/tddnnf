from __future__ import annotations

import subprocess
import tempfile
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Literal, Self

import pysmt.operators as op
from pysmt.fnode import FNode
from pysmt.formula import FormulaManager
from pysmt.walkers import DagWalker, handles

from tddnnf.compilation.cnf import CNFConverter
from tddnnf.compilation.compiler import PropCompiler, retained_first
from tddnnf.compilation.targets import DagSize, PropCompiledTarget, validated_ids
from tddnnf.core.abstraction import Abstractor
from tddnnf.core.persistence import read_metadata, saving_to, write_metadata
from tddnnf.core.pysmt_utils import compilation_vocabulary
from tddnnf.core.stats_collector import StatsCollector

D4_BIN = Path(__file__).resolve().parent.parent / "bin" / "d4.bin"


def _clean_nnf(nnf_text: str, var_count: int) -> str:
    """Remove nonprojected edge literals that d4 can leave despite the declared projection.

    This ensures the compiled circuit only contains the projected variables. Projected variables occupy IDs
    1..var_count. No simplification is performed after removal.
    This operation should be safe, as leftover literals are just an artifact of compilation.
    """
    cleaned_lines = []
    for line in nnf_text.splitlines():
        parts = line.split()
        if parts and parts[0] not in ("t", "f", "o", "a"):
            literals = [lit for lit in parts[2:-1] if 1 <= abs(int(lit)) <= var_count]
            line = " ".join([*parts[:2], *literals, "0"])
        cleaned_lines.append(line)
    return "\n".join(cleaned_lines) + "\n"


@dataclass
class D4Node:
    """A D4 node of type AND (`a`), OR (`o`), true (`t`), or false (`f`).

    Each edge pairs a D4 child ID with signed abstraction IDs in file order.
    """

    node_type: str
    edges: list[tuple[int, list[int]]]

    def to_pysmt(
        self,
        formulas: Mapping[int, FNode],
        abstr: Abstractor,
        mgr: FormulaManager,
    ) -> FNode:
        children = []
        for target, literals in self.edges:
            child = formulas[target]
            if literals:
                atoms = [abstr.get_atom(abs(lit)) for lit in literals]
                child = mgr.And(child, *(atom if lit > 0 else mgr.Not(atom) for lit, atom in zip(literals, atoms)))
            children.append(child)
        if self.node_type in ("t", "f"):
            return mgr.Bool(self.node_type == "t")
        return mgr.Or(children) if self.node_type == "o" else mgr.And(children)


class D4CompiledTarget(PropCompiledTarget):
    """A compiled d-DNNF target backed by a d4 NNF file.

    Every edge follows both endpoint declarations and all outgoing edges of
    its child. All nodes must be reachable from root 1.
    """

    def __init__(self, nnf_text: str, atoms: Sequence[int]) -> None:
        self._nnf_text = nnf_text
        self._atoms = validated_ids(atoms)
        self.validate_literals(StringIO(nnf_text), len(self._atoms))

    @staticmethod
    def validate_literals(lines: Iterable[str], count: int) -> None:
        """Check native support without constructing the DAG."""
        root = False
        for number, line in enumerate(lines, 1):
            parts = line.split()
            if not parts or parts[0].startswith("c"):
                continue
            elif parts[0] in {"a", "o", "t", "f"}:
                if len(parts) not in (2, 3) or (len(parts) == 3 and parts[2] != "0") or int(parts[1]) <= 0:
                    raise ValueError(f"{number}: malformed serialized d4 record")
                root |= parts[1] == "1"
            elif len(parts) < 3 or parts[-1] != "0" or not parts[0].isdigit() or not parts[1].isdigit():
                raise ValueError(f"{number}: malformed serialized d4 record")
            else:
                for literal in parts[2:-1]:
                    if not 1 <= abs(int(literal)) <= count:
                        raise ValueError(f"{number}: literal outside retained variable range")
        if not root:
            raise ValueError("Missing declaration for d4 node 1")

    @property
    def nnf_text(self) -> str:
        return self._nnf_text

    @property
    def var_count(self) -> int:
        return len(self._atoms)

    @property
    def atoms(self) -> tuple[int, ...]:
        """Retained abstraction IDs in D4 numbering order."""
        return self._atoms

    def dag_size(self) -> DagSize:
        vertices = edges = 0
        for _, node in self.walk_nodes():
            vertices += 1
            edges += len(node.edges)
        return DagSize(vertices, edges)

    def to_pysmt(self, abstr: Abstractor, mgr: FormulaManager) -> FNode:
        formulas: dict[int, FNode] = {}
        for node_id, node in self.walk_nodes():
            formulas[node_id] = node.to_pysmt(formulas, abstr, mgr)
        return formulas[1]

    def walk_nodes(self) -> Iterator[tuple[int, D4Node]]:
        """Yield each `(node_id, D4Node)` once, after all its children.

        Node IDs keep their D4 numbering. Edge literals use signed abstraction IDs.
        Shared children precede every parent. The root (ID 1) comes last.
        Invalid records or ordering raise ValueError during iteration.
        """
        atoms = self.atoms
        pending: dict[int, D4Node] = {}
        emitted: set[int] = set()
        for line_number, line in enumerate(StringIO(self._nnf_text), 1):
            parts = line.split()
            if not parts or parts[0].startswith("c"):
                continue
            try:
                if parts[0] in {"a", "o", "t", "f"}:
                    if len(parts) not in (2, 3) or (len(parts) == 3 and parts[2] != "0"):
                        raise ValueError
                    node_id = int(parts[1])
                    if node_id <= 0 or node_id in pending or node_id in emitted:
                        raise ValueError
                    pending[node_id] = D4Node(parts[0], [])
                    continue

                source, child, *literals, end = map(int, parts)
                if source <= 0 or child <= 0 or end != 0 or 0 in literals or child in (1, source):
                    raise ValueError
            except ValueError as exc:
                raise ValueError(f"{line_number}: malformed serialized d4 record") from exc

            if source in emitted:
                raise ValueError(f"{line_number}: outgoing edge after first reference to d4 node {source}")
            try:
                parent = pending[source]
                if parent.node_type in ("t", "f"):
                    raise ValueError(f"{line_number}: terminal has outgoing edges")
                for i, lit in enumerate(literals):
                    literals[i] = atoms[lit - 1] if lit > 0 else -atoms[-lit - 1]
                parent.edges.append((child, literals))
                if child in emitted:
                    continue
                node = pending.pop(child)
            except KeyError as exc:
                raise ValueError(f"{line_number}: Missing declaration for d4 node {exc.args[0]}") from exc

            emitted.add(child)
            yield child, node

        if 1 not in pending:
            raise ValueError("Missing declaration for d4 node 1")
        if len(pending) != 1:
            raise ValueError("Disconnected d4 circuit")
        yield 1, pending[1]

    def save(self, directory: Path) -> None:
        with saving_to(directory) as temporary_directory:
            temporary_directory.mkdir()
            (temporary_directory / "circuit.nnf").write_text(self.nnf_text)
            write_metadata(temporary_directory, "ddnnf", codec="d4", files=["circuit.nnf"], atoms=self.atoms)

    @classmethod
    def load(cls, directory: Path) -> Self:
        directory = Path(directory)
        data = read_metadata(directory)
        return cls((directory / "circuit.nnf").read_text(), data["atoms"])


class BCS12Walker(DagWalker):
    """Generate the BC-S1.2 encoding of the Boolean abstraction of a PySMT formula."""

    def __init__(self, abstractor: Abstractor, remapping: Mapping[int, int]) -> None:
        DagWalker.__init__(self, invalidate_memoization=True)
        self._abs = abstractor
        self._remapping = remapping
        self._gate_counter = 0
        self._gate_lines: list[str] = []

    @property
    def gate_lines(self) -> list[str]:
        return self._gate_lines

    def _map(self, formula: FNode) -> str:
        assert formula in self._abs, "Abstraction must be prepared"
        return f"v{self._remapping[self._abs.get_id(formula)]}"

    @staticmethod
    def _remove_double_neg(s: str) -> str:
        return s.replace("--", "")

    def walk_symbol(self, formula: FNode, args: tuple, **kwargs: object) -> str | None:
        if not formula.symbol_type().is_bool_type():
            return None
        return self._map(formula)

    @handles(*op.CONSTANTS)
    def walk_constant(self, formula: FNode, args: tuple, **kwargs: object) -> str | None:
        if not formula.is_bool_constant():
            return None
        self._gate_counter += 1
        gate = f"g{self._gate_counter}"
        if formula.is_true():
            self._gate_lines.append(f"G {gate} := O v1 -v1")
        else:
            self._gate_lines.append(f"G {gate} := A v1 -v1")
        return gate

    @handles(*op.THEORY_OPERATORS)
    def walk_theory_op(self, formula: FNode, args: tuple, **kwargs: object) -> None:
        return None

    @handles(*op.RELATIONS)
    def walk_theory_atom(self, formula: FNode, args: tuple, **kwargs: object) -> str | None:
        return self._map(formula)

    def walk_and(self, formula: FNode, args: tuple, **kwargs: object) -> str:
        assert None not in args
        self._gate_counter += 1
        gate = f"g{self._gate_counter}"
        self._gate_lines.append(f"G {gate} := A " + " ".join(set(args)))
        return gate

    def walk_or(self, formula: FNode, args: tuple, **kwargs: object) -> str:
        assert None not in args
        self._gate_counter += 1
        gate = f"g{self._gate_counter}"
        self._gate_lines.append(f"G {gate} := O " + " ".join(set(args)))
        return gate

    def walk_not(self, formula: FNode, args: tuple, **kwargs: object) -> str:
        assert None not in args
        return self._remove_double_neg(f"-{args[0]}")

    def walk_implies(self, formula: FNode, args: tuple, **kwargs: object) -> str:
        assert None not in args
        self._gate_counter += 1
        gate = f"g{self._gate_counter}"
        line = f"G {gate} := O -{args[0]} {args[1]}"
        self._gate_lines.append(self._remove_double_neg(line))
        return gate

    def walk_iff(self, formula: FNode, args: tuple, **kwargs: object) -> str:
        assert None not in args
        g1 = f"g{self._gate_counter + 1}"
        g2 = f"g{self._gate_counter + 2}"
        g3 = f"g{self._gate_counter + 3}"
        self._gate_counter += 3
        self._gate_lines.append(f"G {g1} := A {args[0]} {args[1]}")
        line = f"G {g2} := A -{args[0]} -{args[1]}"
        self._gate_lines.append(self._remove_double_neg(line))
        self._gate_lines.append(f"G {g3} := O {g1} {g2}")
        return g3

    def walk_ite(self, formula: FNode, args: tuple, **kwargs: object) -> str:
        assert None not in args
        g1 = f"g{self._gate_counter + 1}"
        g2 = f"g{self._gate_counter + 2}"
        g3 = f"g{self._gate_counter + 3}"
        self._gate_counter += 3
        self._gate_lines.append(f"G {g1} := O -{args[0]} {args[1]}")
        self._gate_lines.append(f"G {g2} := O {args[0]} {args[2]}")
        self._gate_lines.append(f"G {g3} := A {g1} {g2}")
        return g3

    def translate(self, formula: FNode) -> str:
        self._gate_counter = 0
        self._gate_lines.clear()
        result = self.walk(formula)
        assert result is not None, f"walk returned None for {formula}"
        return result


class D4Compiler(PropCompiler[D4CompiledTarget]):
    """PropCompiler that compiles an SMT formula into a d-DNNF via d4v2."""

    def __init__(self, *, input_mode: Literal["circuit", "cnf"] = "circuit", options: Sequence[str] = ()) -> None:
        """Initialize the interface to the compiler.

        Args:
            input_mode: The input format fed to the compiler. d4v2 accepts either classic CNF input, or a non-CNF input
                in the BC-S1.2 circuit format.
            options: list of command line options to pass to the compiler.
        """
        if input_mode not in ("circuit", "cnf"):
            raise ValueError(f"Unsupported d4 input mode: {input_mode}")
        self.input_mode = input_mode
        self.options = tuple(options)

    @staticmethod
    def _write_cnf(
        formula: FNode,
        abstractor: Abstractor,
        remapping: Mapping[int, int],
        projected_ids: Sequence[int],
        path: Path,
    ) -> None:
        atom_ids = {abstractor.get_atom(abstractor_id): d4_id for abstractor_id, d4_id in remapping.items()}
        clauses, variable_count = CNFConverter().convert(formula, atom_ids)
        if clauses == [[]]:
            # This d4 fork ignores empty clauses; contradictory units preserve false.
            clauses = [[1], [-1]]
            variable_count = max(variable_count, 1)
        with path.open("w") as f:
            f.write("c p show" + "".join(f" {remapping[i]}" for i in projected_ids) + " 0\n")
            f.write(f"p cnf {variable_count} {len(clauses)}\n")
            for clause in clauses:
                f.write(" ".join(map(str, [*clause, 0])) + "\n")

    @staticmethod
    def _write_circuit(
        formula: FNode,
        abstractor: Abstractor,
        remapping: Mapping[int, int],
        projected_ids: Sequence[int],
        path: Path,
    ) -> None:
        walker = BCS12Walker(abstractor, remapping)
        root_gate = walker.translate(formula)

        with open(path, "w") as f:
            f.write("c BC-S1.2\n")
            for d4_id in remapping.values():
                f.write(f"I v{d4_id}\n")
            f.write("P" + "".join(f" v{remapping[i]}" for i in projected_ids) + "\n")
            for line in walker.gate_lines:
                f.write(line + "\n")
            f.write(f"T {root_gate}\n")

    def _run_d4(self, circuit_path: Path, out_path: Path) -> None:
        cmd = [
            str(D4_BIN),
            "-i",
            str(circuit_path),
            "--input-type",
            self.input_mode,
            "--dump-file",
            str(out_path),
        ]
        if self.input_mode == "circuit" and not any(
            token == "--remove-gates" or token.startswith("--remove-gates=") for token in self.options
        ):
            # with circuit mode, by default enable the gate-removal option
            cmd.extend(["--remove-gates", "1"])
        cmd.extend(self.options)
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if result.returncode != 0:
            raise RuntimeError(f"d4 compilation failed (exit {result.returncode}):\n{result.stderr.decode()}")

    def compile(
        self,
        phi: FNode,
        abstractor: Abstractor,
        *,
        all_atoms: Sequence[FNode],
        exists_atoms: Sequence[FNode] = (),
        forall_atoms: Sequence[FNode] = (),
        computation_logger: dict[str, object] | None = None,
    ) -> D4CompiledTarget:
        retained = compilation_vocabulary(phi, all_atoms, exists_atoms, forall_atoms)
        assert all(atom in abstractor for atom in all_atoms), "Abstraction must be prepared before compilation"
        if forall_atoms:
            raise NotImplementedError("d4 does not support universal variable elimination")
        stats = StatsCollector(computation_logger)
        with stats.track_time("compile_time"):
            if not all_atoms:
                if phi.is_true():
                    stats.log("n_atoms", 0)
                    stats.log("n_proj_vars", 0)
                    return D4CompiledTarget("t 1\n", ())
                if phi.is_false():
                    stats.log("n_atoms", 0)
                    stats.log("n_proj_vars", 0)
                    return D4CompiledTarget("f 1\n", ())

            with stats.track_time("register_atoms_time"):
                atoms, remapping = retained_first(abstractor, retained, exists_atoms)

            with tempfile.TemporaryDirectory(prefix="d4_compile_") as tmpdir:
                tmp = Path(tmpdir)
                circuit_path = tmp / ("circuit.bc" if self.input_mode == "circuit" else "circuit.cnf")
                out_path = tmp / "output.nnf"

                writer = self._write_circuit if self.input_mode == "circuit" else self._write_cnf
                with stats.track_time(f"write_{self.input_mode}_time"):
                    writer(phi, abstractor, remapping, atoms, circuit_path)
                with stats.track_time("run_d4_time"):
                    self._run_d4(circuit_path, out_path)

                nnf_text = out_path.read_text()

            var_count = len(atoms)
            if nnf_text.startswith("f"):
                nnf_text = "f 1\n"
            elif not var_count:
                nnf_text = "t 1\n"
            else:
                nnf_text = _clean_nnf(nnf_text, var_count)
            stats.log("n_atoms", len(all_atoms))
            stats.log("n_proj_vars", len(atoms))
            return D4CompiledTarget(nnf_text, atoms)
