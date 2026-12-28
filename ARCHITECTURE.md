# Architecture

`tddnnf` is a Python library for compiling SMT formulas into theory-consistent
d-DNNFs, answering online reasoning queries in polynomial time. It supports both
general d-DNNFs as well as subcases like OBDDs and SDDs. It implements the
compilation and querying framework introduced in
[_"d-DNNF Modulo Theories: A General Framework for Polytime SMT Queries"_](https://doi.org/10.4230/LIPIcs.SAT.2026.25).

## 1. Motivation and Conceptual Model

Online SMT reasoning is computationally expensive because every query requires
invoking an SMT solver. Knowledge compilation shifts this cost offline by
translating a quantifier-free SMT formula $\varphi$ into a tractable
representation that supports answering online SMT queries in polynomial time.

In the paper's framework, compiling a formula requires three steps:

1. **Refinement via Theory Lemmas:** Enumerate a set of theory lemmas
   $\mathit{Cl}$ that rule out theory-inconsistent truth assignments
   propositionally satisfying either the formula or its negation, depending on
   the queries one wants the compiled representation to support. These lemmas
   are then suitably combined with the input formula.
2. **Boolean Abstraction ($\mathcal{T}2\mathcal{B}$):** Every distinct theory
   atom in the obtained formula is mapped to a fresh propositional variable,
   decoupling Boolean structure from theory semantics.
3. **Propositional Compilation and Projection:** The abstracted formula is
   compiled into a target language (d-DNNF, SDD, or OBDD), possibly projecting
   away auxiliary atoms introduced during lemma generation or Tseitin encoding.

Thanks to the theory lemmas, propositional queries on the compiled
representation are semantically sound in SMT. For example, theory satisfiability
corresponds to propositional satisfiability, theory validity to propositional
validity, and so on.

**Architectural Scope:** `tddnnf` intentionally separates **theory-lemma
enumeration** from **knowledge compilation and querying**. In particular, the
user generates $\mathcal{T}$-lemmas externally (e.g., via the
[tlemma_enum](https://github.com/ecivini/tlemmas-enumeration/tree/develop)
package) and pass them into `tddnnf`. This keeps the core library lean,
solver-agnostic, and focused on canonicalization, compilation, persistence, and
querying.

## 2. End-to-End Workflow

The system operates in two distinct phases: **offline compilation** and **online
querying**.

```mermaid
flowchart TB
    subgraph Offline ["TheoryCompilation"]
        direction TB
        In["Formula φ, Lemmas L, Atoms α"] --> Norm["NormalizerWalker"]
        Norm --> Comb["Combine: φ ∧ L  or  φ ∨ ¬L"]
        Comb --> Abstr["Abstractor"]
        Abstr --> Comp["PropCompiler"]
    end

    Comp --> Target(["TheoryCompiledTarget<br/>circuit · abstractor · retained atoms"])

    subgraph Online ["QuerySession"]
        direction TB
        Q["SMT Query"] --> QNorm["NormalizerWalker"]
        QNorm --> QAbstr["Abstractor"]
        QAbstr --> Engine["QueryEngine"]
        Engine --> Ans["Polytime Answer"]
    end

    Target -.-> QNorm
    Target -.-> QAbstr
    Target --> Engine
```

### Offline Compilation (`TheoryCompilation`)

`TheoryCompilation` is the orchestrator class responsible for compiling a
theory-reduced or theory-extended formula that is theory-equivalent to
$\varphi[\boldsymbol{\alpha}]$. $\varphi[\boldsymbol{\alpha}]$ denotes the SMT
formula $\varphi$ considered over the set $\boldsymbol{\alpha}$ of atoms, which
must be a superset of atoms appearing in $\varphi$ and in the queries. All atoms
are preprocessed and converted into a canonical form.

- **Constructor & Assumptions:** `TheoryCompilation(phi, atoms=None, env=None)`
  - `phi`: The input quantifier-free PySMT formula $\varphi$.
  - `atoms`: An optional iterable or tuple of PySMT atoms
    ($\boldsymbol{\alpha}$). If omitted, defaults to the set of atoms appearing
    in `phi`.

    _Assumption:_ `atoms` represents the complete set of atoms of interest,
    covering all atoms in $\varphi$ as well as any atoms that will appear in
    subsequent online queries.

  - `env`: Optional PySMT environment.
- **Exposed Methods:**
  - `compile_treduced(compiler, lemmas, computation_logger=None, *, exists_atoms=None, abstractor=None)`:
    Combines $\varphi$ conjunctionally with theory lemmas $L$ (${\varphi \land
    \bigwedge_{C \in L} C}$), and compiles the Boolean abstraction of the
    resulting formula via the supplied propositional `compiler`. Supports
    optional existential projection over `exists_atoms` ($V$) to eliminate
    atoms. If supplied, a `computation_logger` dictionary records compilation
    statistics. An optional `abstractor` reuses an existing atom-to-ID mapping.

    _Assumption:_ lemmas must rule out all the theory-inconsistent truth
    assignments over `self.atoms` that propositionally satisfy `self.phi`. If
    lemmas contain atoms that are not in `self.atoms`, those extra atoms are
    existentially quantified.

  - `compile_textended(compiler, lemmas, computation_logger=None, *, abstractor=None)`:
    Combines $\varphi$ disjunctionally with negated theory lemmas $L$ (${\varphi
    \lor \bigvee_{C \in L} \neg C}$), and compiles the Boolean abstraction of
    the resulting formula via the supplied propositional `compiler`. If
    supplied, a `computation_logger` dictionary records compilation statistics.
    An optional `abstractor` reuses an existing atom-to-ID mapping.

    _Assumption:_ lemmas must rule out all the theory-inconsistent truth
    assignments over `self.atoms` that propositionally satisfy `Not(self.phi)`.
    If lemmas contain atoms that are not in `self.atoms`, those extra atoms are
    universally quantified.

  - Context manager support (`with TheoryCompilation(...) as comp:`):
    Automatically manages internal resource cleanup and safe state transitions
    upon exit.

- **What it Produces:** A `TheoryCompiledTarget` instance, containing the
  compiled Boolean circuit, an `Abstractor` with the abstraction mapping, and
  the set of retained atoms $\boldsymbol{\alpha}\setminus V$, where $V$ is the
  set `exists_atoms` supplied to `compile_treduced`.

### Online Querying (`QuerySession`)

`QuerySession` manages the runtime querying interaction. It normalizes and
abstracts queries to match the compiled target vocabulary, and evaluates them in
polynomial time by means of a pluggable query engine.

- **Constructor & Assumptions:** `QuerySession(theory_target, engine_type)`
  - `theory_target`: A compiled `TheoryCompiledTarget`.
  - `engine_type`: A `QueryEngine` subclass (such as `DdnnifeEngine`,
    `DecdnnfRsEngine`, `PySddEngine`, or `CuddEngine`).

  _Assumption:_ Since queries are reduced to their propositional counterpart,
  the user must be aware that their SMT-level soundness depends on the
  characteristics of the supplied `theory_target`. In particular, some queries
  are SMT-sound only for theory-reduced or theory-extended targets. Furthermore,
  all query inputs are assumed to reference atoms belonging to
  `theory_target.atoms`.

- **Exposed Methods:**
  - `is_satisfiable(assumptions=None)`: Checks whether the given theory literals
    are consistent with the compiled target.
  - `count_truth_assignments(assumptions=None)`: Computes the number of
    satisfying truth assignments under optional conditioning assumptions.
  - `is_valid()`: Checks validity of the target under assumptions.
  - `entails_clause(clause)`: Determines whether conditioning assumptions entail
    a disjunctive theory clause.
  - `is_implicant(cube)`: Checks whether a conjunctive cube is an implicant.
  - `enumerate_truth_assignments()`: Returns a generator yielding total
    assignments over `theory_target.atoms` satisfying the target.
  - Context manager support (`with QuerySession(target, Engine) as session:`):
    Automatically tracks active generators and ensures robust lifecycle cleanup
    of engines and normalizers upon exit.
- **What it Produces:** Query answers computed in polynomial time relative to
  the size of the compiled circuit.

```python
from tddnnf import QuerySession, TheoryCompilation
from tddnnf.compilation import D4Compiler
from tddnnf.queries import DdnnifeEngine

with TheoryCompilation(phi, atoms=atoms) as comp:
    target = comp.compile_treduced(D4Compiler(), lemmas)

with QuerySession(target, DdnnifeEngine) as session:
    if session.is_satisfiable([assumption]):
        count = session.count_truth_assignments()
```

## 3. Core Subsystems and Invariants

### Canonical Atom Normalization (`core/normalizer.py`)

A core requirement of the architecture is **syntactic normalization**:
mathematically equivalent theory atoms (such as $x \le y$ and $x - y \le 0$, or
$x \ge 2$ and $2x \ge 4$) must map to the exact same PySMT `FNode` during both
compilation and querying. Without normalization, equivalent atoms would receive
distinct Boolean variable IDs or fail vocabulary lookup at query time.

`NormalizerWalker` achieves this by traversing formulas with `DagWalker`
memoization, rebuilding Boolean connectives, and exploting `MathSAT` to obtain a
deterministic canonical `FNode`. While MathSAT backs the current normalizer, any
deterministic, semantics-preserving normalizer can substitute for it.

### Bidirectional Abstraction (`core/abstraction.py`)

`Abstractor` implements the $\mathcal{T}2\mathcal{B}$ mapping from atoms to
their Boolean abstraction: here atoms are PySMT's `FNodes` and the Boolean
abstraction is a positive integer ID. IDs may have gaps.

- **Append-Only Registration:** New atoms receive sequential IDs above the
  current maximum. Existing `Abstractor` instances can be passed across multiple
  compilations (`abstractor=...`), allowing targets to share variable IDs
  without invalidating earlier artifacts.

### Declared atoms, retained atoms and Boolean support

- **Declared atoms** are the inputs in `all_atoms`, including unused atoms and
  any auxiliary atoms introduced by lemmas. The abstractor may also contain
  unrelated atoms from earlier compilations.
- **Retained atoms** are the declared atoms left after quantification. They
  determine the vocabulary for queries and total assignments. A retained atom
  that is free to take either value doubles the unconditioned model count.
- **Boolean support** consists of the atoms whose values can affect the result.
  The support must be a subset of the retained atoms.

Propositional targets expose their retained atoms as abstraction IDs in
backend order. `TheoryCompiledTarget` resolves these IDs to the corresponding
SMT atoms through the `Abstractor`.

The retained vocabulary is preserved across serialization and conversion
between representations, although its ordering may depend on the backend.

### Persistence (`core/persistence.py`)

Schema 2 stores the retained vocabulary with the propositional circuit. Every
`metadata.json` contains `schema_version`, `representation`, `codec`, `files`
and an `atoms` array of integer abstraction IDs.

| Representation | Native files                   | Additional metadata                                                           |
| -------------- | ------------------------------ | ----------------------------------------------------------------------------- |
| `ddnnf`        | `circuit.nnf`                  | None                                                                          |
| `sdd`          | `circuit.sdd`, `circuit.vtree` | None                                                                          |
| `obdd`         | `circuit.dddmp`                | `variable_order` lists all manager IDs in level order for declaration on load |

`TheoryCompiledTarget.save(directory)` also writes the complete
`Abstractor.to_dict()` mapping from SMT-LIB scripts to integer IDs directly to
`abstraction.json`. Only
`TheoryCompiledTarget.load(directory, target_type, env=None)` needs that file.
It reconstructs the abstractor in the selected environment. Normal loaders
reject earlier schema versions.

### Propositional Backends (`compilation/`)

Compilers implement the `PropCompiler` protocol
(`compile(formula, abstractor, *, all_atoms, exists_atoms, forall_atoms, computation_logger)`):

- **d-DNNF (`compilation/d4.py`, `compilation/cnf.py`):** `D4Compiler` invokes
  the bundled `d4` binary (`bin/d4.bin`, fetched via `install_bin.py`). It
  supports circuit mode (`BC-S1.2`) and DIMACS CNF mode (using an isolated Z3
  tactic for Tseitin conversion in `cnf.py` that never invokes Z3's theory
  simplifier). Tseitin auxiliary variables are existentially projected out. Note
  that `d4` supports existential projection only; universal projection raises
  `NotImplementedError`.

- **SDD (`compilation/pysdd.py`):** `PySddCompiler` recursively constructs a
  Sentential Decision Diagram via `PySddWalker` over a configurable vtree
  (`balanced` by default) and applies native existential or universal
  forgetting.

- **OBDD (`compilation/cudd.py`):** `CuddCompiler` builds a Reduced Ordered
  Binary Decision Diagram via `CuddWalker` and applies native existential or
  universal quantification.

### Query Engines (`queries/`)

All engines implement the `QueryEngine` protocol exposing six polynomial-time
operations: `is_satisfiable`, `count_truth_assignments`, `is_valid`,
`entails_clause`, `is_implicant`, and `enumerate_truth_assignments`:

- **d-DNNF Engines (`queries/ddnnf_engine.py`, `queries/ddnnife_engine.py`,
  `queries/decdnnf_rs_engine.py`):** `GenericDdnnfEngine` provides shared
  variable-remapping, conditioning, and counting logic for `D4CompiledTarget`,
  backed by either the `ddnnife` (`DdnnifeEngine`) or `decdnnf_rs`
  (`DecDnnfRsEngine`) native bindings. Validity and implicant checks are derived
  natively via model counts on conditioned circuits.

- **SDD & OBDD Engines (`queries/pysdd_engine.py`, `queries/cudd_engine.py`):**
  `PySddEngine` and `CuddEngine` perform conditioning, validity, and model
  counting directly on the underlying native SDD/CUDD managers, deduplicating
  forgotten dimensions during enumeration.

## 4. Package Structure and Dependencies

Dependencies flow strictly downward from queries to compilation to core
utilities (`queries -> compilation -> core`). The compilation layer never
imports from `queries`, and native backend codecs are encapsulated within their
respective modules.

```
tddnnf/
├── __init__.py                 # Public exports: TheoryCompilation, TheoryCompiledTarget, QuerySession
├── install_bin.py              # Helper script to install external compiler binaries
├── bin/
│   └── d4.bin                  # Bundled d4 d-DNNF compiler executable
├── core/
│   ├── abstraction.py          # Bidirectional SMT-atom ↔ integer ID mapping & serialization
│   ├── normalizer.py           # MathSAT-backed canonicalization (NormalizerWalker)
│   ├── persistence.py          # Versioned metadata & atomic directory save/load helpers
│   ├── pysmt_utils.py          # Atom, literal, clause, and cube validation/helpers
│   └── stats_collector.py      # Optional timing and count instrumentation
├── compilation/
│   ├── theory_compilation.py   # TheoryCompilation orchestrator (T-reduced / T-extended)
│   ├── compiler.py             # PropCompiler protocol definition
│   ├── targets.py              # PropCompiledTarget protocol, TheoryCompiledTarget, DagSize
│   ├── cnf.py                  # Isolated Z3-based propositional Tseitin CNF converter
│   ├── d4.py                   # D4Compiler and D4CompiledTarget
│   ├── pysdd.py                # PySddCompiler and PySddCompiledTarget
│   └── cudd.py                 # CuddCompiler and CuddCompiledTarget
└── queries/
    ├── query_session.py        # QuerySession: query normalization, validation, and lifecycle
    ├── engine.py               # QueryEngine protocol definition
    ├── ddnnf_engine.py         # Shared base engine for d-DNNF targets
    ├── ddnnife_engine.py       # d-DNNF query engine backed by ddnnife
    ├── decdnnf_rs_engine.py    # d-DNNF query engine backed by decdnnf_rs
    ├── pysdd_engine.py         # SDD query engine backed by PySDD
    └── cudd_engine.py          # OBDD query engine backed by CUDD
```
