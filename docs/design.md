# Design

## Overview

SoC-Consistency is a rule-based checker that validates the system-level
configuration of a Linux Device Tree.  It complements dt-schema by focusing
on engineering correctness rather than schema compliance.

The key insight is that a DTS file can be fully schema-valid and yet describe
a board that cannot boot: a missing regulator, an incorrect clock rate, a
duplicated GPIO assignment, or a broken interrupt chain.  These problems are
invisible to a schema validator because they require cross-node, cross-subsystem
reasoning against SoC datasheet constraints.

---

## Pipeline

```
DTS text
  |
  v
DTSTokenizer          -- lexical analysis (tokens)
  |
  v
DTSParser             -- recursive descent parser (raw dict tree)
  |
  v
DTSMapper             -- semantic extraction (SoC model)
  |
  +-- PowerTree        (regulators, supply edges, power domains)
  +-- ClockTree        (providers, clocks, parent chains)
  +-- devices          (Dict[str, IRNode])
  +-- device_supplies  (Dict[str, List[str]])
  +-- device_clocks    (Dict[str, List[str]])
  |
  v
RuleRegistry.execute_all()    -- run all registered rules
  |
  v
List[Violation]
  |
  v
Checker.generate_report()     -- text, JSON, SARIF or GitHub annotations
```

---

## Module Map

```
socc/
  cli.py             Command-line interface (Click), commands in commands/
  api.py             check_source(): the check of a tree in memory
  missing.py         A board whose source tree lacks labels, files or macros
  boards.py          Board data from SBC Mainline (socc board)
  cpp.py             C preprocessor in Python
  places.py          Finds the source line of a finding
  fdt.py             Reader for .dtb files
  __main__.py        Allows python -m socc
  parser/
    dts_parser.py    DTSTokenizer, DTSParser, parse_dts()
    dts_mapper.py    DTSMapper, dts_to_soc()
    __init__.py      parse_dts_file() convenience wrapper
  model/
    base.py          IRNode, Violation, Device
    clock.py         Clock, ClockProvider, ClockTree
    power.py         Regulator, PowerTree
    soc.py           SoC (root model object)
    thermal.py       ThermalZone, TripPoint
  rules/
    base.py          BaseRule (ABC), CheckContext
    registry.py      RuleRegistry
    common/          Cross-SoC rules (BW, PIN, SEC, THM, NET, ...)
    rockchip/        Rockchip-specific rules (PD, CK, PIN, MEM, BUS, IRQ)
    allwinner/       Allwinner-specific rules (AW-xxx)
    amlogic/         Amlogic-specific rules (ML-xxx)
    qualcomm/        Qualcomm-specific rules (QC-xxx)
    nxp/             NXP i.MX-specific rules (IMX-xxx)
  engine/
    checker.py       Checker (orchestrates check + report generation)
  memmap.py          MMIO sweep-line overlap scanner (MM-xxx rules)
  depgraph.py        Power/clock DFS cycle and orphan detector (DG-xxx)
  smartdiff.py       Semantic DTS/DTB differ (ignores labels/phandles)
  gc.py              Zombie-node garbage collector
  bounds.py          Physical resource bounds auditor (BND-xxx)
  irqcheck.py        IRQ collision and routing checker (IRQ-Cxx)
  autofix.py         DTS patch generator
  report.py          HTML report renderer
  compliance.py      Isolation report for nodes marked as safety-relevant
  kernel_audit.py    Cross-check DTS against a kernel .config
```

---

## Data Model

### IRNode

Every parsed DTS node is stored as an `IRNode`:

```python
@dataclass
class IRNode:
    name: str                        # e.g. "i2c0"
    path: str                        # e.g. "/soc/i2c@fac0000"
    properties: Dict[str, Any]
    children: List[IRNode]
    parent: Optional[IRNode]
```

### SoC

The top-level model object:

```python
@dataclass
class SoC:
    name: str
    power_tree:     PowerTree
    clock_tree:     ClockTree
    devices:        Dict[str, IRNode]         # keyed by node name
    device_supplies: Dict[str, List[str]]     # device -> list of supply names
    device_clocks:  Dict[str, List[str]]      # device -> list of clock refs
```

### PowerTree

Directed graph of `Regulator` nodes connected by supply edges.
Supports cycle detection (DFS) and orphan detection.

### ClockTree

Collection of `ClockProvider` objects and `Clock` objects.
Supports path-to-root traversal, cycle detection, and dangling-parent
detection.

---

## Rule Engine

Each rule is a subclass of `BaseRule`:

```python
class BaseRule(ABC):
    code:        str   # e.g. "PD-001"
    name:        str
    description: str   # for `socc rules` and `socc explain`
    severity:    str   # "error" | "warning" | "info"

    @abstractmethod
    def check(self, model: SoC, context: CheckContext) -> List[Violation]:
        ...
```

`RuleRegistry` holds the rules per SoC name, and those for all SoCs under `common`.
`execute_all(model, soc_name, context)` runs every rule that applies to the
given SoC and aggregates the resulting `Violation` list.

---

## Parser Limitations

The DTS parser is a hand-written recursive-descent parser for DTS text after C
preprocessor expansion.  `--preprocess` runs `clang`, `gcc` or `cpp` first, or
`socc/cpp.py` where there is none; the latter also finds the source line of a syntax
error, which `cpp -P` does not tell.  A `.dtb` is read by `socc/fdt.py`, never by `dtc`.  Without
`--preprocess`, a file with `#include` or `/include/` is an error.

dtc is the reference: `tests/test_parser_dtc.py` compares every property of
mainline boards and overlays with the compiled binary.  Known differences:

- A file without `/dts-v1/` is read as a fragment that may refer to nodes it
  does not contain.
- A macro that was not expanded stays in `<...>` as text.
- A reference to a missing label in a property value is left to the rules.
- A property or node defined and then deleted in the same body is gone.
- Escaped bytes that are not valid UTF-8 (`"\xff"`) become Latin-1 characters.

The test fixture `data/examples/rk3588s-orangepi-5.dts` was produced exactly
this way from the mainline Linux kernel source.

---

## Extensibility

### Adding a new rule

1. Create a class in the appropriate `socc/rules/<vendor>/` module.
2. Inherit from `BaseRule` and implement `check()`.
3. Register it in `socc/rules/<vendor>/__init__.py` via
   `registry.register(MyRule(), soc_name)`.

### Adding a new SoC

1. Create `socc/rules/<vendor>/` with an `__init__.py` that exposes
   `register_<vendor>_rules(registry, soc_name)`.
2. Add a YAML constraint file under `socc/data/soc/<vendor>/<soc>.yaml` with
   voltage ranges, clock limits, etc.
3. Register the new SoC in `socc/commands/_shared.py`; see
   [development.md](development.md#adding-a-new-soc).
