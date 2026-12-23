from pysdd.sdd import SddManager, SddNode

from tddnnf.compilation.d4 import D4CompiledTarget
from tddnnf.compilation.pysdd import PySddCompiledTarget


def rebuild_root(target: D4CompiledTarget, manager: SddManager) -> SddNode:
    atoms = {variable: atom for atom, variable in target.remapping.items()}
    roots = {}
    for node_id, node in target._walk_nodes():
        conjunction = node.node_type == "a"
        result = manager.true() if conjunction or node.node_type == "t" else manager.false()
        for child, literals in node.edges:
            term = roots[child]
            for literal in literals:
                atom = atoms[abs(literal)]
                term &= manager.literal(atom if literal > 0 else -atom)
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
        target = PySddCompiledTarget(root, manager).to_d4target()
        assert rebuild_root(target, manager).id == root.id


def test_to_d4target_remaps_only_reachable_atoms():
    manager = SddManager(var_count=3)
    target = PySddCompiledTarget(manager.literal(-3), manager, {7: 1, 5: 2, 9: 3}).to_d4target()

    assert target.var_count == 1
    assert target.remapping == {9: 1}
    nodes = dict(target._walk_nodes())
    [(child, literals)] = nodes[1].edges
    assert literals == [-1] and nodes[child].node_type == "t"


def test_to_d4target_preserves_variable_numbering():
    manager = SddManager(var_count=4)
    a, b, c = (manager.literal(i) for i in range(1, 4))
    target = PySddCompiledTarget((a | c) & (a | b), manager).to_d4target()
    assert target.remapping == {2: 1, 1: 2, 3: 3}
