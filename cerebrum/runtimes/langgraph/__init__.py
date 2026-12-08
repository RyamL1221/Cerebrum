"""The memory library on LangGraph (NeurIPS Subtask 22; AIOS
docs/SECOND_RUNTIME.md).

The benchmark's writers and assistant run as LangGraph nodes. In the
shared locus one ``MemoryLayer`` (``layer.py``) per application holds
the library's ``MemoryHost``, the store and the one chat model, in a
process of its own; agents reach it only through an ``AgentMemory``
handle (``handle.py``), from a process the operating system sandboxes
(``sandbox.py``). In the replicated and native loci each agent runs the
library (or its backend's own client) itself, with a model client of
its own built from the same recorded configuration (``model.py``).
Nothing here imports the AIOS kernel: the library
(``aios.memory.pipeline``) and the providers only.
"""
