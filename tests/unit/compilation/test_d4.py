import subprocess
from pathlib import Path
from typing import Literal
from unittest.mock import patch

import pytest
from pysmt.environment import Environment
from pysmt.shortcuts import And, Symbol

from tddnnf.compilation.d4 import D4CompiledTarget, D4Compiler, D4Node
from tddnnf.compilation.targets import DagSize
from tddnnf.core.abstraction import Abstractor

ModeType = Literal["circuit", "cnf"]


@pytest.mark.parametrize("mode", ["circuit", "cnf"])
def test_d4_rejects_universal_elimination(env: Environment, mode: ModeType):
    p, q = (Symbol(name) for name in ("p", "q"))
    abstractor = Abstractor()
    for atom in (p, q):
        abstractor.get_id(atom)

    with pytest.raises(NotImplementedError):
        D4Compiler(input_mode=mode).compile(And(p, q), abstractor, all_atoms=[p, q], forall_atoms=[q])


@pytest.mark.parametrize("mode", ["circuit", "cnf"])
@pytest.mark.parametrize("override", [[], ["--remove-gates", "0"], ["--remove-gates=0"]])
def test_d4_argument_forwarding_and_snapshot(mode: ModeType, override: list[str]):
    options = [*override, "--some-option", "literal argument; $HOME"]
    compiler = D4Compiler(input_mode=mode, options=options)
    options.append("later")
    with patch("tddnnf.compilation.d4.subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as run:
        compiler._run_d4(Path("input file"), Path("output file"))
    cmd = run.call_args.args[0]
    assert cmd[1:7] == ["-i", "input file", "--input-type", mode, "--dump-file", "output file"]
    default = ["--remove-gates", "1"] if mode == "circuit" and not override else []
    assert cmd[7:] == default + options[:-1]


def test_d4_constructor_validation():
    assert D4Compiler().input_mode == "circuit"
    with pytest.raises(ValueError, match="Unsupported"):
        D4Compiler(input_mode="invalid")  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize("mode", ["circuit", "cnf"])
def test_d4_failure_propagation_and_temporary_cleanup(env: Environment, mode: ModeType):
    p = Symbol("p")
    abstractor = Abstractor({1: p})
    paths = []

    def fail(cmd, **kwargs):
        paths.append(Path(cmd[2]))
        assert paths[-1].exists()
        return subprocess.CompletedProcess(cmd, 7, stderr=b"native failure")

    with patch("tddnnf.compilation.d4.subprocess.run", side_effect=fail):
        with pytest.raises(RuntimeError, match=r"exit 7.*\n.*native failure"):
            D4Compiler(input_mode=mode).compile(p, abstractor, all_atoms=[p])
    assert paths and not paths[0].parent.exists()


def test_d4_target_walks_shared_child_once(env: Environment):
    target = D4CompiledTarget(
        "c shared child\n\no 1 0\nt 2\n1 2 1 -2 0\n1 2 -1 2 0\n",
        2,
        remapping={7: 2, 9: 1},
    )
    mgr = env.formula_manager
    p, q = mgr.Symbol("p"), mgr.Symbol("q")

    assert target.variables == (9, 7)
    assert list(target.walk_nodes()) == [
        (2, D4Node("t", [])),
        (1, D4Node("o", [(2, [9, -7]), (2, [-9, 7])])),
    ]
    assert target.dag_size() == DagSize(2, 2)
    assert target.to_pysmt(Abstractor({7: q, 9: p}), mgr) == mgr.Or(
        mgr.And(mgr.TRUE(), p, mgr.Not(q)), mgr.And(mgr.TRUE(), mgr.Not(p), q)
    )


def test_d4_false_retains_unquantified_variables(env: Environment):
    mgr = env.formula_manager
    p, q = mgr.Symbol("p"), mgr.Symbol("q")
    compiler = D4Compiler()
    with patch.object(compiler, "_run_d4", side_effect=lambda _, out: out.write_text("f 1 0\n")):
        target = compiler.compile(mgr.FALSE(), Abstractor({7: p, 3: q}), all_atoms=[p, q], exists_atoms=[q])

    assert target.variables == (7,)
    assert target.remapping == {7: 1, 3: 2}
    assert target.to_pysmt(Abstractor(), mgr) == mgr.FALSE()


@pytest.mark.parametrize("remapping", [{7: 1}, {7: 1, 9: 1}, {0: 1, 9: 2}, {7: 1, 9: 0}])
def test_d4_target_rejects_invalid_remapping(remapping: dict[int, int]):
    with pytest.raises(ValueError, match="remapping"):
        D4CompiledTarget("t 1\n", 2, remapping)


@pytest.mark.parametrize(
    ("nnf", "message"),
    [
        ("o 1 0\na 2 0\nt 3 0\n1 2 0\n2 3 0\n", "5: outgoing edge after first reference to d4 node 2"),
        ("o 1 0\n1 2 0\nt 2 0\n", "Missing declaration for d4 node 2"),
        ("o 1 0\nt 1 0\n", "2: malformed serialized d4 record"),
        ("o 1 0\na 2 0\n2 1 0\n", "3: malformed serialized d4 record"),
        ("o 1 0\na 2 0\n2 2 0\n", "3: malformed serialized d4 record"),
        ("o 1 0\nt 2 0\n", "Disconnected d4 circuit"),
        ("t 2 0\n", "Missing declaration for d4 node 1"),
        ("o 1 0\n1 2 -1\n", "2: malformed serialized d4 record"),
        ("o 1 0\nt 2 0\n1 2 -2 0\n", "3: literal outside retained variable range"),
        ("t 1 0\nt 2 0\n1 2 0\n", "3: terminal has outgoing edges"),
    ],
)
def test_d4_target_rejects_invalid_circuits(env: Environment, nnf: str, message: str):
    target = D4CompiledTarget(nnf, 1)

    with pytest.raises(ValueError, match=message):
        target.dag_size()
    with pytest.raises(ValueError, match=message):
        target.to_pysmt(Abstractor(), env.formula_manager)
