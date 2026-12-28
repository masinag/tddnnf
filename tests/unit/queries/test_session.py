from collections.abc import Generator
from contextlib import nullcontext
from pathlib import Path
from typing import Self

import pytest
from pysmt.environment import Environment
from pysmt.fnode import FNode
from pysmt.formula import FormulaManager
from pysmt.typing import INT

from tddnnf.compilation.targets import DagSize, TheoryCompiledTarget
from tddnnf.core.abstraction import Abstractor
from tddnnf.queries import QuerySession
from tddnnf.queries.engine import QueryEngine


class RecordingTarget:
    atoms = (1, 2, 3, 4)

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[FNode] | None]] = []

    def dag_size(self) -> DagSize:
        raise NotImplementedError

    def save(self, directory: Path) -> None:
        raise NotImplementedError

    @classmethod
    def load(cls, directory: Path) -> Self:
        raise NotImplementedError

    def to_pysmt(self, abstr: Abstractor, mgr: FormulaManager) -> FNode:
        raise NotImplementedError


TargetType = TheoryCompiledTarget[RecordingTarget]


class RecordingEngine(QueryEngine[RecordingTarget]):
    def __init__(self, theory_target: TargetType):
        self.calls = theory_target.target.calls
        self.assignments = [{theory_target.atoms[0]: True}, {theory_target.atoms[0]: False}]

    def close(self):
        pass

    def is_satisfiable(self, assumptions: list[FNode] | None = None):
        self.calls.append(("is_satisfiable", assumptions))
        return False

    def count_truth_assignments(self, assumptions: list[FNode] | None = None):
        self.calls.append(("count_truth_assignments", assumptions))
        return 17

    def is_valid(self):
        return False

    def entails_clause(self, query_clause: list[FNode]):
        self.calls.append(("entails_clause", query_clause))
        return True

    def is_implicant(self, query_cube: list[FNode]):
        self.calls.append(("is_implicant", query_cube))
        return False

    def enumerate_truth_assignments(self) -> Generator[dict[FNode, bool], None, None]:
        yield from self.assignments


@pytest.fixture
def target(env: Environment) -> TheoryCompiledTarget[RecordingTarget]:
    mgr = env.formula_manager
    p, q = mgr.Symbol("p"), mgr.Symbol("q")
    n = mgr.Symbol("n", INT)
    atoms = [p, q, mgr.GE(n, mgr.Int(2)), mgr.LT(n, mgr.Int(5))]
    return TheoryCompiledTarget(RecordingTarget(), Abstractor(dict(enumerate(atoms, 1))), env=env)


def test_public_queries_return_engine_results(target: TargetType):
    p = target.atoms[0]
    with QuerySession(target, RecordingEngine) as session:
        assert session.is_satisfiable() is False
        assert session.count_truth_assignments(None) == 17
        assert session.is_satisfiable([]) is False
        assert session.is_valid() is False
        assert session.entails_clause(p) is True
        assert session.is_implicant(p) is False
        assert list(session.enumerate_truth_assignments()) == [{p: True}, {p: False}]


def test_arithmetic_alignment_and_polarity(target: TargetType):
    mgr = target.env.formula_manager
    n = mgr.Symbol("n", INT)
    scaled = mgr.Times(mgr.Int(2), n)
    lower, upper = target.atoms[2:]
    literals = [
        mgr.GE(scaled, mgr.Int(4)),
        mgr.Not(mgr.GE(scaled, mgr.Int(4))),
        mgr.LT(scaled, mgr.Int(10)),
        mgr.GE(n, mgr.Int(5)),
    ]
    with QuerySession(target, RecordingEngine) as session:
        session.is_satisfiable(literals)
    assert target.target.calls == [("is_satisfiable", [lower, mgr.Not(lower), upper, mgr.Not(upper)])]


def test_nested_clauses_and_cubes_preserve_order_and_duplicates(target: TargetType):
    mgr = target.env.formula_manager
    p, q = target.atoms[:2]
    with QuerySession(target, RecordingEngine) as session:
        session.entails_clause(mgr.Or(p, mgr.Or(mgr.Not(q), p)))
        session.is_implicant(mgr.And(p, mgr.And(mgr.Not(q), p)))
    assert target.target.calls == [
        ("entails_clause", [p, mgr.Not(q), p]),
        ("is_implicant", [p, mgr.Not(q), p]),
    ]


def test_constants_are_accepted(target: TargetType):
    mgr = target.env.formula_manager
    with QuerySession(target, RecordingEngine) as session:
        assert session.count_truth_assignments([mgr.TRUE(), mgr.FALSE()]) == 17
        assert session.entails_clause(mgr.TRUE()) is True
        assert session.is_implicant(mgr.FALSE()) is False


def test_invalid_inputs_never_reach_engine(target: TargetType):
    mgr = target.env.formula_manager
    p, q = target.atoms[:2]
    unknown = mgr.Symbol("undeclared")
    with QuerySession(target, RecordingEngine) as session:
        for operation, query in (
            (session.is_satisfiable, [mgr.And(p, q)]),
            (session.count_truth_assignments, [mgr.FALSE(), unknown]),
            (session.entails_clause, mgr.Or(mgr.TRUE(), unknown)),
            (session.is_implicant, mgr.And(mgr.FALSE(), unknown)),
            (session.is_satisfiable, [42]),
            (session.entails_clause, 42),
        ):
            with pytest.raises(ValueError):
                operation(query)  # pyright: ignore[reportArgumentType]
    assert target.target.calls == []


@pytest.mark.parametrize("exceptional", [False, True])
def test_context_exit_closes_session(target: TargetType, exceptional: bool):
    session = QuerySession(target, RecordingEngine)
    with pytest.raises(ValueError) if exceptional else nullcontext():
        with session as entered:
            assert entered is session
            if exceptional:
                raise ValueError("context failure")
    with pytest.raises(RuntimeError):
        session.is_valid()
    session.close()
    with pytest.raises(RuntimeError):
        session.count_truth_assignments()
    with pytest.raises(RuntimeError):
        session.enumerate_truth_assignments()
    with pytest.raises(RuntimeError):
        with session:
            pytest.fail("Closed session entered")


def test_sessions_over_same_target_are_independent(target: TargetType):
    with QuerySession(target, RecordingEngine) as first, QuerySession(target, RecordingEngine) as second:
        first.close()
        assert second.count_truth_assignments() == 17


def test_enumerations_remain_independent_after_exhaustion_and_close(target: TargetType):
    p = target.atoms[0]
    with QuerySession(target, RecordingEngine) as session:
        first = session.enumerate_truth_assignments()
        second = session.enumerate_truth_assignments()
        third = session.enumerate_truth_assignments()
        assert next(first) == next(second) == next(third) == {p: True}
        assert list(first) == [{p: False}]
        third.close()
        assert list(third) == []
        assert list(second) == [{p: False}]
        assert session.count_truth_assignments() == 17


def test_session_close_stops_active_and_unstarted_enumerations(target: TargetType):
    with QuerySession(target, RecordingEngine) as session:
        first = session.enumerate_truth_assignments()
        second = session.enumerate_truth_assignments()
        unstarted = session.enumerate_truth_assignments()
        next(first)
        next(second)
        session.close()
        assert list(first) == list(second) == list(unstarted) == []
