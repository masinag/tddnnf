import pytest
from dd.cudd import BDD, Function

from tddnnf.compilation.cudd import CuddCompiledTarget
from tddnnf.compilation.d4 import D4CompiledTarget


def rebuild_root(target: D4CompiledTarget, manager: BDD) -> Function:
    roots = {}
    for node_id, node in target.walk_nodes():
        if node.node_type in ("t", "f"):
            assert not node.edges
            roots[node_id] = manager.true if node.node_type == "t" else manager.false
            continue
        assert node.node_type == "o"
        (low, [negative]), (high, [positive]) = sorted(node.edges, key=lambda edge: edge[1])
        assert positive > 0 and negative == -positive
        roots[node_id] = manager.ite(manager.var(f"b{positive}"), roots[high], roots[low])
    return roots[1]


@pytest.mark.parametrize("expression", ["TRUE", "FALSE", "b1 ^ b2", "~(b1 ^ b2)"])
def test_to_d4target_preserves_root(expression: str):
    manager = BDD()
    manager.configure(reordering=False)
    manager.declare("b1", "b2")
    root = manager.add_expr(expression)
    target = CuddCompiledTarget(root, manager).to_d4target()

    assert rebuild_root(target, manager) == root


def test_to_d4target_remaps_atom_ids_in_bdd_order():
    manager = BDD()
    manager.configure(reordering=False)
    manager.declare("b7", "b9", "b2")
    root = manager.var("b7") & ~manager.var("b2")
    target = CuddCompiledTarget(root, manager).to_d4target()

    assert target.var_count == 2
    assert target.remapping == {7: 1, 2: 2}
    assert target.variables == (7, 2)
    assert rebuild_root(target, manager) == root
    nodes = dict(target.walk_nodes())
    branches = {literal: child for child, [literal] in nodes[1].edges}
    assert branches.keys() == {-7, 7}
    assert nodes[branches[-7]].node_type == "f"
    assert {literal for _, [literal] in nodes[branches[7]].edges} == {-2, 2}
