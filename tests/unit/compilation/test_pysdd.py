import pytest
from pysdd.sdd import SddManager, SddNode

from tddnnf.compilation.d4 import D4CompiledTarget
from tddnnf.compilation.pysdd import PySddCompiledTarget, PySddCompiler
from tddnnf.core.abstraction import Abstractor


def rebuild_root(target: D4CompiledTarget, manager: SddManager) -> SddNode:
    roots = {}
    for node_id, node in target.walk_nodes():
        conjunction = node.node_type == "a"
        result = manager.true() if conjunction or node.node_type == "t" else manager.false()
        for child, literals in node.edges:
            term = roots[child]
            for literal in literals:
                term &= manager.literal(literal)
            result = result & term if conjunction else result | term
        roots[node_id] = result
    return roots[1]


def test_to_d4target_preserves_root():
    manager = SddManager(var_count=4)
    a, b, c, d = (manager.literal(i) for i in range(1, 5))
    prime = a & b
    decision = (prime & c) | (~prime & d)
    assert any(p.is_decision() for p, _ in decision.elements())
    for root in (manager.true(), manager.false(), a, ~b, decision, ~decision):
        target = PySddCompiledTarget(root, (1, 2, 3, 4)).to_d4target()
        assert rebuild_root(target, manager).id == root.id


def test_to_d4target_includes_unused_atoms_in_native_order():
    manager = SddManager(var_count=3)
    target = PySddCompiledTarget(manager.literal(-3), (7, 5, 9)).to_d4target()

    assert target.atoms == (7, 5, 9)
    nodes = dict(target.walk_nodes())
    [(child, literals)] = nodes[1].edges
    assert literals == [-9] and nodes[child].node_type == "t"


def test_to_d4target_preserves_variable_numbering():
    manager = SddManager(var_count=4)
    a, b, c = (manager.literal(i) for i in range(1, 4))
    target = PySddCompiledTarget((a | c) & (a | b), (1, 2, 3, 4)).to_d4target()
    assert target.atoms == (1, 2, 3, 4)


def test_rejects_invalid_sdd_support():
    manager = SddManager(var_count=2)
    with pytest.raises(ValueError, match="count"):
        PySddCompiledTarget(manager.true(), (7, 11, 42))
    with pytest.raises(ValueError, match="support"):
        PySddCompiledTarget(manager.literal(1) & manager.literal(-2), (7,))


def test_retained_first_numbering_preserves_vtree_order(env):
    mgr = env.formula_manager
    a, b, c = map(mgr.Symbol, ("a", "b", "c"))
    target = PySddCompiler(auto_gc_and_minimize=False).compile(
        mgr.And(a, b, c), Abstractor({7: a, 11: b, 42: c}), all_atoms=[c, b, a], exists_atoms=[b]
    )
    assert target.atoms == (7, 42)
    assert list(target.manager.var_order()) == [1, 3, 2]
