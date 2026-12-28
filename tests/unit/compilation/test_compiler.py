from functools import partial
from pathlib import Path
from typing import Callable

import pytest
from pysmt.environment import Environment
from pysmt.fnode import FNode
from pysmt.shortcuts import FALSE, TRUE, And, Not, Or, Symbol

from tddnnf.compilation.compiler import PropCompiler
from tddnnf.compilation.cudd import CuddCompiledTarget, CuddCompiler
from tddnnf.compilation.d4 import D4CompiledTarget, D4Compiler
from tddnnf.compilation.pysdd import PySddCompiledTarget, PySddCompiler
from tddnnf.compilation.targets import DagSize, PropCompiledTarget, validated_ids
from tddnnf.core.abstraction import Abstractor
from tests.helpers import equivalent
from tests.unit.cases import ELIMINATION_CASES, PLAIN_CASES

FormulaFactoryType = Callable[[], FNode]
COMPILERS = [CuddCompiler, PySddCompiler, D4Compiler, partial(D4Compiler, input_mode="cnf")]
COMPILER_IDS = ["cudd", "pysdd", "d4", "d4-cnf"]


@pytest.mark.parametrize("compiler_type", COMPILERS, ids=COMPILER_IDS)
@pytest.mark.parametrize("formula_factory", PLAIN_CASES)
def test_plain_compilation_preserves_meaning(
    env: Environment, compiler_type: Callable[[], PropCompiler], formula_factory: FormulaFactoryType
):
    formula = formula_factory()
    atoms = sorted(formula.get_atoms(), key=lambda atom: atom.symbol_name())
    abstractor = Abstractor()
    for atom in atoms:
        abstractor.get_id(atom)

    target = compiler_type().compile(formula, abstractor, all_atoms=atoms)

    assert equivalent(env, target.to_pysmt(abstractor, env.formula_manager), formula)


@pytest.mark.parametrize("compiler_type", COMPILERS, ids=COMPILER_IDS)
@pytest.mark.parametrize(
    "formula_factory, variable_names",
    [
        *ELIMINATION_CASES,
        pytest.param(lambda: Symbol("p"), ("p",), id="atom"),
        pytest.param(lambda: And(Symbol("p"), Not(Symbol("p"))), ("p",), id="contradiction"),
        pytest.param(lambda: Or(Symbol("p"), Not(Symbol("p"))), ("p",), id="tautology"),
    ],
)
def test_existential_elimination(
    env: Environment,
    compiler_type: Callable[[], PropCompiler],
    formula_factory: FormulaFactoryType,
    variable_names: list[str],
):
    formula = formula_factory()
    atoms = sorted(formula.get_atoms(), key=lambda atom: atom.symbol_name())
    variables = [Symbol(name) for name in variable_names]
    abstractor = Abstractor()
    for atom in atoms:
        abstractor.get_id(atom)

    target = compiler_type().compile(formula, abstractor, all_atoms=atoms, exists_atoms=variables)
    reconstructed = target.to_pysmt(abstractor, env.formula_manager)

    assert set(target.atoms) == {abstractor.get_id(a) for a in atoms if a not in variables}
    assert set(variables).isdisjoint(reconstructed.get_atoms())
    assert equivalent(env, reconstructed, env.formula_manager.Exists(variables, formula))


@pytest.mark.parametrize("compiler_type", COMPILERS, ids=COMPILER_IDS)
@pytest.mark.parametrize(
    "formula_factory, atom_names",
    [
        pytest.param(TRUE, ["p"], id="true-with-declared-atom"),
        pytest.param(FALSE, ["p"], id="false-with-declared-atom"),
        pytest.param(lambda: Symbol("p"), ["p", "q"], id="unused-declared-atom"),
        pytest.param(
            lambda: Or(*(And(Symbol(f"p{i}"), Symbol(f"p{i + 1}")) for i in range(0, 10, 2))),
            [f"p{i}" for i in range(11)],
            id="auxiliaries-with-unused-declared-atom",
        ),
    ],
)
def test_compilation_preserves_meaning_and_declared_abstraction(
    env: Environment,
    compiler_type: Callable[[], PropCompiler],
    formula_factory: FormulaFactoryType,
    atom_names: list[str],
):
    formula = formula_factory()
    atoms = [Symbol(name) for name in atom_names]
    abstraction = {7 * index: atom for index, atom in enumerate(atoms, 1)}
    abstractor = Abstractor(abstraction)

    target = compiler_type().compile(formula, abstractor, all_atoms=atoms)
    reconstructed = target.to_pysmt(abstractor, env.formula_manager)

    assert equivalent(env, reconstructed, formula)
    assert set(target.atoms) == set(abstraction)
    assert dict(abstractor.id_to_atom) == abstraction
    assert dict(abstractor.atom_to_id) == {atom: idx for idx, atom in abstraction.items()}


@pytest.mark.parametrize("compiler_type", [CuddCompiler, PySddCompiler], ids=["cudd", "pysdd"])
@pytest.mark.parametrize("formula_factory, variable_names", ELIMINATION_CASES)
def test_universal_elimination(
    env: Environment,
    compiler_type: Callable[[], PropCompiler],
    formula_factory: FormulaFactoryType,
    variable_names: list[str],
):
    formula = formula_factory()
    atoms = sorted(formula.get_atoms(), key=lambda atom: atom.symbol_name())
    variables = [Symbol(name) for name in variable_names]
    abstractor = Abstractor()
    for atom in atoms:
        abstractor.get_id(atom)

    target = compiler_type().compile(formula, abstractor, all_atoms=atoms, forall_atoms=variables)
    reconstructed = target.to_pysmt(abstractor, env.formula_manager)

    assert set(target.atoms) == {abstractor.get_id(a) for a in atoms if a not in variables}
    assert set(variables).isdisjoint(reconstructed.get_atoms())
    assert equivalent(env, reconstructed, env.formula_manager.ForAll(variables, formula))


@pytest.mark.parametrize(
    "compiler_type, target_type",
    [
        (CuddCompiler, CuddCompiledTarget),
        (PySddCompiler, PySddCompiledTarget),
        (D4Compiler, D4CompiledTarget),
        (partial(D4Compiler, input_mode="cnf"), D4CompiledTarget),
    ],
    ids=COMPILER_IDS,
)
@pytest.mark.parametrize(
    "formula_factory",
    [
        pytest.param(TRUE, id="true"),
        pytest.param(FALSE, id="false"),
        pytest.param(lambda: And(Symbol("p"), Or(Not(Symbol("q")), Symbol("r"))), id="compound"),
    ],
)
def test_native_round_trip_preserves_meaning(
    env: Environment,
    tmp_path: Path,
    compiler_type: Callable[[], PropCompiler],
    target_type: PropCompiledTarget,
    formula_factory: FormulaFactoryType,
):
    formula = formula_factory()
    atoms = sorted(formula.get_atoms(), key=lambda atom: atom.symbol_name())
    abstractor = Abstractor({7 * index: atom for index, atom in enumerate(atoms, 1)})
    target = compiler_type().compile(formula, abstractor, all_atoms=atoms)

    directory = tmp_path / "target"
    target.save(directory)
    loaded = target_type.load(directory)
    assert loaded.atoms == target.atoms == tuple(abstractor.id_to_atom)
    mgr = env.formula_manager
    reconstructed = loaded.to_pysmt(abstractor, mgr)

    assert equivalent(env, reconstructed, formula)


@pytest.mark.parametrize("compiler_type", [CuddCompiler, PySddCompiler])
@pytest.mark.parametrize("formula_factory", [TRUE, FALSE])
@pytest.mark.parametrize("retain_unused", [True, False])
def test_projected_constant_vocabulary(env, compiler_type, formula_factory, retain_unused):
    p, q = Symbol("p"), Symbol("q")
    abstr = Abstractor({3: p, 7: q})
    formula = formula_factory()
    target = compiler_type().compile(formula, abstr, all_atoms=[p, q] if retain_unused else [p], exists_atoms=[p])
    converted = target.to_d4target()

    assert target.atoms == converted.atoms == ((7,) if retain_unused else ())
    assert converted.dag_size() == DagSize(1, 0)
    assert converted.to_pysmt(abstr, env.formula_manager) == formula


@pytest.mark.parametrize("invalid", [(0,), (-1,), (1, 1), (True,), (1.0,), ("1",)])
def test_invalid_retained_ids(invalid):
    with pytest.raises(ValueError, match="unique positive"):
        validated_ids(invalid)


@pytest.mark.parametrize("compiler", [CuddCompiler(), PySddCompiler(vtree_type="right", auto_gc_and_minimize=False)])
def test_to_pysmt_handles_deep_diagrams(env, compiler):
    mgr = env.formula_manager
    atoms = [mgr.Symbol(f"p{i}") for i in range(1100)]
    abstr = Abstractor(dict(enumerate(atoms, 1)))
    formula = mgr.Not(mgr.And(reversed(atoms)))
    target = compiler.compile(formula, abstr, all_atoms=atoms)

    assert equivalent(env, target.to_pysmt(abstr, mgr), formula)
