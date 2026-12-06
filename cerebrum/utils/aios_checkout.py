"""Where the AIOS kernel's package comes from in this environment (AIOS
NeurIPS Subtask 20d).

The benchmark harness and the replicated agents import the kernel's
``aios`` package by name. The environment provides it: Cerebrum's venv
holds the AIOS checkout as an editable install,

    pip install --no-deps -e ../AIOS

so the scorer's matcher, the ablation switches and the replicated
agents' pipeline are the modules of that checkout, and no module finds
the kernel's code by a path of its own. (Before, each loaded files of a
sibling ``../AIOS`` directory by path, because this checkout had a
package of its own named ``aios``; it is ``aios_stub`` now.)

Some code still needs the checkout's directory: for its ``.env``, its
``aios/config/config.yaml`` and its commit. ``aios_root()`` is the
lookup of it: the directory holding the package this environment
imports. (The report redaction, ``pytest_redact``, also reads the keys
of the directory ``AIOS_ROOT`` names when that is another.)

``AIOS_ROOT`` selects no code. A driver exports it as the directory it
runs from (and starts its kernel from). When it is set and this
environment imports another checkout's package, ``aios_root()``
refuses: the scorer and the replicated agents must run the library of
the checkout the driver names. Without an importable package
``aios_root()`` returns ``AIOS_ROOT`` (``require()`` still refuses).
The comparison is of directories, not of text: a symlink, a relative
path or another letter case naming the same directory is accepted.

To use another AIOS tree (a worktree, a mutation copy), install it into
the venv, or put on ``PYTHONPATH`` a directory holding only a symlink
``aios -> <tree>/aios`` and set ``AIOS_ROOT=<tree>``. Not the tree
itself on ``PYTHONPATH``: its regular package ``tests`` would replace
this checkout's namespace package ``tests``, and the suite would not
collect.
"""
import importlib.util
import os
from pathlib import Path
from typing import Optional

PACKAGE = "aios"
INSTALL = "pip install --no-deps --no-build-isolation -e ../AIOS"
INSTALL_ROOT = ('pip install --no-deps --no-build-isolation -e "$AIOS_ROOT", '
                'or a directory holding only a symlink aios -> '
                '"$AIOS_ROOT/aios" first on PYTHONPATH')


def package_dir() -> Optional[Path]:
    """The directory of the importable ``aios`` package (``<checkout>/
    aios``), found without importing it; None when the environment has
    no such package. A directory named ``aios`` with no ``__init__.py``
    (a namespace portion, such as one that holds only caches) is not
    the kernel's package: None."""
    try:
        spec = importlib.util.find_spec(PACKAGE)
    except (ImportError, ValueError):
        return None
    if spec is None or not spec.origin or not spec.has_location:
        return None
    origin = Path(spec.origin)
    if origin.name != "__init__.py":
        return None
    return origin.parent.resolve()


def _same(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return a.resolve() == b.resolve()


def aios_root() -> Optional[Path]:
    """The checkout whose ``aios`` package this environment imports:
    the directory holding the package. Without an importable package,
    ``AIOS_ROOT`` when it is set, else None.

    Raises ``ImportError`` when ``AIOS_ROOT`` is set and the importable
    package is not that directory's."""
    package = package_dir()
    wanted = os.environ.get("AIOS_ROOT")
    if package is None:
        return Path(wanted).resolve() if wanted else None
    root = package.parent
    if wanted and not _same(Path(wanted), root):
        raise ImportError(
            f"this environment imports the kernel's {PACKAGE} package "
            f"from {root}, but AIOS_ROOT is {wanted}: the harness would "
            "run one checkout's memory library against another's kernel. "
            f"Use that checkout here ({INSTALL_ROOT}), or unset "
            "AIOS_ROOT."
        )
    return root


def require() -> Path:
    """``aios_root()`` of an importable kernel package, or an
    ``ImportError`` that says what is missing."""
    if package_dir() is None:
        shadow = _shadow()
        raise ImportError(
            f"the AIOS kernel's {PACKAGE} package is not importable in "
            "this environment"
            + (f": {shadow} is a directory named {PACKAGE} with no "
               "__init__.py, which hides it (remove it; a renamed "
               "package leaves such a directory of caches behind)"
               if shadow else
               f". Install the AIOS checkout: {INSTALL}")
        )
    return aios_root()


def _shadow() -> Optional[str]:
    """A namespace directory that answers for ``aios``, if one does."""
    try:
        spec = importlib.util.find_spec(PACKAGE)
    except (ImportError, ValueError):
        return None
    if spec is None or spec.origin:
        return None
    locations = list(spec.submodule_search_locations or ())
    return locations[0] if locations else None
