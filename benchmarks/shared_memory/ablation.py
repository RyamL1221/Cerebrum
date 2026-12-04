"""Kernel ablation switches in the harness (NeurIPS Subtask 19, AIOS
docs/ABLATION.md).

The switches, their values and the old controls' aliases are the AIOS
memory library's (``aios/memory/pipeline/ablation.py``), imported by
name from the kernel's package, as the scorer imports the library's
matcher (``probes.py``): the harness and the kernel read one definition.

A run's ablation is a dict of the switches that differ from the full
kernel (``{}`` for the full kernel): what ``--ablate`` and an aliased
``--control`` name, what the pre-flight compares with the kernel's
``/memory/config`` ``pipeline.ablate``, and what every ``TrialResult``
records as ``ablation``.
"""
from typing import Any, Dict, Iterable, List, Optional

from cerebrum.utils import aios_checkout

# The kernel's package, from the environment (cerebrum/utils/
# aios_checkout.py); ``require`` first, as in probes.py.
aios_checkout.require()
from aios.memory.pipeline.ablation import (  # noqa: E402
    ALIASES,
    SWITCHES,
    Ablation,
    parse_switch,
)

# Where each locus implements a switch (ABLATION.md, "The mechanism"):
# the kernel all of them; a replicated agent those of the library it
# links, copied from the kernel's settings (it has no session binding,
# no canonicalization and no channel for another consumer's config);
# native agents those their own code has, visibility in the consumer
# and the writers' delete (``forget_scope: none``). Native revokes by
# owner and retires nothing, so a writer scope or supersession has no
# native counterpart.
LIBRARY_SWITCHES = frozenset(SWITCHES) - {"identity", "consumer_config"}
NATIVE_SWITCHES = {"visibility": ("off",), "forget_scope": ("none",)}


def run_ablation(ablate: Iterable[str] = (),
                 control: Optional[str] = None) -> Dict[str, Any]:
    """The switches a run turns off: each ``--ablate SWITCH[=VALUE]``
    and an aliased ``--control``. Raises ``ValueError`` for an unknown
    switch or value, or a switch named twice (by the flag or the
    alias)."""
    switches: Dict[str, Any] = {}
    for text in ablate or ():
        name, value = parse_switch(text)
        if name in switches:
            raise ValueError(f"--ablate names {name} twice")
        switches[name] = value
    for name, value in ALIASES.get(control, {}).items():
        if name in switches:
            raise ValueError(f"--control {control} already sets {name}")
        switches[name] = value
    return Ablation.from_config(switches).changed()


def locus_problems(ablation: Dict[str, Any], locus: str) -> List[str]:
    """Why ``locus`` cannot run ``ablation`` ([] when it can)."""
    problems = []
    for name, value in ablation.items():
        if locus == "kernel":
            continue
        if locus == "replicated" and name not in LIBRARY_SWITCHES:
            problems.append(f"{name}: a replicated agent has no "
                            "kernel to remove it from")
        if locus == "native" and value not in NATIVE_SWITCHES.get(name, ()):
            problems.append(f"{name}: {value} has no native counterpart")
    return problems


def kernel_problems(reported: Optional[Dict[str, Any]],
                    ablation: Dict[str, Any]) -> List[str]:
    """How the kernel's ``pipeline.ablate`` differs from ``ablation``
    ([] when they match in every switch). A kernel that reports no
    block predates the switches."""
    if reported is None:
        return ["the kernel reports no pipeline.ablate (it predates "
                "the ablation switches)"]
    try:
        kernel = Ablation.from_config(reported).changed()
    except ValueError as e:
        return [f"the kernel's pipeline.ablate is invalid: {e}"]
    if kernel == ablation:
        return []
    names = sorted(set(kernel) | set(ablation))
    return [f"ablate.{name} is {kernel.get(name, SWITCHES[name][0])!r}, "
            f"not {ablation.get(name, SWITCHES[name][0])!r}"
            for name in names if kernel.get(name) != ablation.get(name)]


def trial_ablation(trial: Dict[str, Any]) -> Dict[str, Any]:
    """A trial's ablation: its ``ablation``, or, for a trial written
    before Subtask 19, the alias of its ``control`` ({} for none)."""
    recorded = trial.get("ablation")
    if recorded is not None:
        return dict(recorded)
    return dict(ALIASES.get(trial.get("control"), {}))
