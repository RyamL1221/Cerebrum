"""Import the kernel's memory pipeline library.

The library is ``aios.memory.pipeline`` in the AIOS repo. A replicated
agent links it as the kernel does: by importing the kernel's ``aios``
package, which the environment provides (Cerebrum's venv installs the
AIOS checkout as an editable install; ``cerebrum/utils/
aios_checkout.py``). Nothing is loaded by a path: the agents, the
benchmark's scorer and the kernel of that checkout run one copy of the
library's source.

Since AIOS Subtask 20d. Before, this module put a sibling ``AIOS``
directory (``AIOS_ROOT``) first on ``sys.path`` for the import, because
this checkout's own development stub was a package named ``aios`` too;
the stub is ``aios_stub`` now.
"""
import importlib

from cerebrum.utils import aios_checkout


def load():
    """The ``aios.memory.pipeline`` module of the kernel, imported by
    name. Raises ``ImportError`` when the environment has no kernel
    package, or when ``AIOS_ROOT`` names another checkout than the one
    the package comes from."""
    aios_checkout.require()
    return importlib.import_module("aios.memory.pipeline")
