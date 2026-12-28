import pytest
from dd.cudd import BDD, Function

from tddnnf.compilation.cudd import CuddCompiledTarget
from tddnnf.compilation.d4 import D4CompiledTarget
from tddnnf.compilation.targets import TheoryCompiledTarget
from tddnnf.core.abstraction import Abstractor
from tddnnf.core.persistence import read_metadata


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
    target = CuddCompiledTarget(root, (1, 2)).to_d4target()

    assert rebuild_root(target, manager) == root


def test_to_d4target_remaps_atom_ids_in_bdd_order():
    manager = BDD()
    manager.configure(reordering=False)
    manager.declare("b7", "b9", "b2")
    root = manager.var("b7") & ~manager.var("b2")
    target = CuddCompiledTarget(root, (2, 7, 9)).to_d4target()

    assert target.var_count == 3
    assert target.atoms == (7, 9, 2)
    assert rebuild_root(target, manager) == root
    nodes = dict(target.walk_nodes())
    branches = {literal: child for child, [literal] in nodes[1].edges}
    assert branches.keys() == {-7, 7}
    assert nodes[branches[-7]].node_type == "f"
    assert {literal for _, [literal] in nodes[branches[7]].edges} == {-2, 2}


def test_atoms_follow_reordering(tmp_path, env):
    manager = BDD()
    manager.declare("b7", "b9", "b2")
    target = CuddCompiledTarget(manager.var("b7"), (2, 7))
    assert target.atoms == (7, 2)
    p, q = map(env.formula_manager.Symbol, ("p", "q"))
    theory = TheoryCompiledTarget(target, Abstractor({7: p, 2: q}))
    assert theory.atoms == (p, q)
    manager.reorder({"b2": 0, "b9": 1, "b7": 2})
    assert target.atoms == target.to_d4target().atoms == (2, 7)

    assert theory.atoms == (q, p)
    directory = tmp_path / "native"
    target.save(directory)
    assert read_metadata(directory)["variable_order"] == [2, 9, 7]
    loaded = CuddCompiledTarget.load(directory)
    assert loaded.atoms == (2, 7)
    assert loaded.root == loaded.manager.var("b7")


def test_rejects_invalid_bdd_vocabulary():
    manager = BDD()
    manager.declare("b7", "b2")
    with pytest.raises(ValueError, match="declared"):
        CuddCompiledTarget(manager.true, (1,))
    with pytest.raises(ValueError, match="support"):
        CuddCompiledTarget(manager.var("b2"), (7,))
