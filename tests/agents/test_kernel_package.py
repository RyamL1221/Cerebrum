"""The kernel's ``aios`` package comes from the environment, by name
(AIOS NeurIPS Subtask 20d; ``cerebrum/utils/aios_checkout.py``).

Cerebrum's venv installs the AIOS checkout as an editable install
(``pip install --no-deps -e ../AIOS``), and the scorer, the ablation
switches and the replicated agents import the memory library from it.
Before, each loaded files of a sibling ``../AIOS`` by path or put that
directory on ``sys.path``, because this checkout's development stub was
a package named ``aios`` too (AIOS known issue 18). The stub is
``aios_stub`` now.
"""
import importlib
import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from benchmarks.shared_memory import models
from cerebrum.example.agents.replicated import library
from cerebrum.utils import aios_checkout

REPO = Path(__file__).resolve().parents[2]


def git(directory, *args):
    return subprocess.run(["git", "-C", str(directory), *args],
                          capture_output=True, text=True,
                          check=True).stdout.strip()


# -- the package ---------------------------------------------------------

def test_aios_is_the_kernels_package_not_a_directory_of_this_checkout():
    assert not (REPO / "aios").exists(), (
        "a directory named aios in the Cerebrum checkout hides the "
        "kernel's package (the stub is aios_stub; remove a leftover "
        "directory of caches)")
    package = aios_checkout.package_dir()
    assert package is not None, aios_checkout.INSTALL
    assert REPO not in package.parents
    assert (package / "memory" / "pipeline" / "matching.py").is_file()
    import aios

    assert Path(aios.__file__).resolve() == package / "__init__.py"


def test_the_kernel_package_is_a_checkouts_source_not_an_installed_copy():
    """An editable install (or a checkout first on ``PYTHONPATH``): the
    files imported are the files of a checkout, so an edit there needs
    no reinstall and a copy cannot go stale."""
    package = aios_checkout.package_dir()
    assert "site-packages" not in package.parts, aios_checkout.INSTALL
    assert aios_checkout.require() == package.parent


def test_the_stub_is_aios_stub():
    from aios_stub.config import config_loader
    from aios_stub.memory import context_injector

    assert config_loader._DEFAULT_CONFIG_PATH.is_file()
    assert context_injector.logger.name == \
        "aios_stub.memory.context_injector"
    assert REPO in Path(context_injector.__file__).resolve().parents


def test_the_library_loads_in_a_process_that_imported_the_stub():
    """Before, any import of the stub made ``library.load()`` raise: the
    stub was the process's ``aios``."""
    import aios_stub.memory.context_injector  # noqa: F401

    pipeline = library.load()
    assert pipeline is importlib.import_module("aios.memory.pipeline")
    assert pipeline.PIPELINE_VERSION and pipeline.MemoryPipeline
    assert Path(pipeline.__file__).resolve().parent == \
        aios_checkout.package_dir() / "memory" / "pipeline"


def test_the_install_exposes_aios_and_nothing_else_of_the_kernel():
    """AIOS has regular packages named ``tests`` and ``scripts`` at its
    root. An install that put the AIOS root on the path would make them
    this venv's, and ``from tests.agents ...`` would fail."""
    import tests

    root = aios_checkout.aios_root()
    assert getattr(tests, "__file__", None) is None  # a namespace package
    assert REPO / "tests" in {Path(p).resolve() for p in tests.__path__}
    assert not [p for p in tests.__path__
                if root in Path(p).resolve().parents]
    assert importlib.util.find_spec("tests.agents") is not None
    for name in ("scripts", "runtime"):
        spec = importlib.util.find_spec(name)
        assert spec is None or not any(
            Path(p).resolve().parent == root
            for p in (spec.submodule_search_locations or ())), name


def run_python(code, cwd, this_checkout=True, **env):
    """``code`` in a child interpreter from ``cwd``. With
    ``this_checkout`` the child imports this checkout's ``cerebrum`` and
    ``benchmarks`` (``PYTHONPATH``), not those of the checkout the
    venv's path file names: in a second checkout (a worktree, a mutation
    copy) the test then runs the code under test."""
    environment = {k: v for k, v in os.environ.items()
                   if k not in ("PYTHONPATH", "AIOS_ROOT")}
    if this_checkout:
        environment["PYTHONPATH"] = str(REPO)
    environment.update(env)
    return subprocess.run([sys.executable, "-c", code], cwd=cwd, env=environment,
                          capture_output=True, text=True, timeout=120)


def test_the_venv_provides_both_packages_from_any_directory(tmp_path):
    """The two editable installs are live: from a directory outside both
    checkouts the harness and the kernel's library import. (In the
    iCloud checkouts every file of the venvs carried macOS's hidden
    flag, and Python skips a hidden path file: neither install was.)"""
    result = run_python(
        "import aios.memory.pipeline, aios_stub, cerebrum.utils.usage\n"
        "import benchmarks.shared_memory.probes as probes\n"
        "import aios.memory.pipeline.matching as matching\n"
        "print(probes.normalize is matching.normalize)\n", tmp_path,
        this_checkout=False)
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip() == "True"


def test_importing_the_scorer_loads_the_library_and_no_backend(tmp_path):
    """The scorer now imports the kernel's package, not one file. It
    must stay light: the analysis and the dataset tools import it."""
    heavy = ("litellm", "chromadb", "mem0", "ollama", "graphiti_core",
             "agentic_memory", "torch", "yaml", "dotenv",
             "aios.config.config_manager", "aios.memory.manager",
             "runtime.launch")
    result = run_python(
        "import sys\n"
        "import benchmarks.shared_memory.probes\n"
        "import benchmarks.shared_memory.ablation\n"
        f"print([m for m in {heavy!r} if m in sys.modules])\n"
        "print('aios.memory.pipeline.matching' in sys.modules)\n", tmp_path)
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.split("\n")[:2] == ["[]", "True"]


def test_a_directory_named_aios_without_a_package_is_reported(tmp_path):
    """A renamed package leaves a directory of caches behind in any
    checkout that crosses the rename. It answers for ``aios`` as a
    namespace and hides the kernel's package: say so."""
    (tmp_path / "aios" / "__pycache__").mkdir(parents=True)
    result = run_python(
        "from cerebrum.utils import aios_checkout\n"
        "print(aios_checkout.package_dir())\n"
        "aios_checkout.require()\n", tmp_path)
    assert result.stdout.strip() == "None"
    assert result.returncode != 0
    assert "ImportError" in result.stderr
    assert "no __init__.py" in result.stderr
    assert str((tmp_path / "aios").resolve()) in result.stderr \
        or str(tmp_path / "aios") in result.stderr


# -- the checkout's directory --------------------------------------------

def test_the_root_is_the_directory_holding_the_package(monkeypatch):
    monkeypatch.delenv("AIOS_ROOT", raising=False)
    root = aios_checkout.aios_root()
    assert root == aios_checkout.package_dir().parent
    assert (root / "aios" / "__init__.py").is_file()


def test_aios_root_naming_the_packages_checkout_is_accepted(monkeypatch):
    root = aios_checkout.package_dir().parent
    monkeypatch.setenv("AIOS_ROOT", str(root))
    assert aios_checkout.aios_root() == root
    assert aios_checkout.require() == root
    assert library.load() is importlib.import_module("aios.memory.pipeline")


def test_aios_root_is_compared_as_a_directory(monkeypatch, tmp_path):
    """A driver exports the directory as its shell spells it: through a
    symlink, with a trailing slash, in another letter case on a
    case-insensitive disk. Each names the same directory."""
    root = aios_checkout.package_dir().parent
    link = tmp_path / "link"
    link.symlink_to(root)
    spellings = [str(link), str(root) + "/", str(root / "aios" / "..")]
    other_case = str(root).swapcase()
    if os.path.exists(other_case):  # a case-insensitive disk (macOS)
        spellings.append(other_case)
    for spelled in spellings:
        monkeypatch.setenv("AIOS_ROOT", spelled)
        assert aios_checkout.aios_root() == root, spelled
        assert aios_checkout.require() == root


def test_another_tree_is_used_through_a_directory_of_one_link(tmp_path):
    """The documented way to run against another AIOS tree: a directory
    holding only ``aios -> <tree>/aios`` first on ``PYTHONPATH``, and
    ``AIOS_ROOT=<tree>``. The tree's package wins over the editable
    install, and this checkout's ``tests`` stays importable (the tree
    itself on the path would replace it with its own)."""
    tree = tmp_path / "tree"
    (tree / "aios").mkdir(parents=True)
    (tree / "aios" / "__init__.py").write_text("")
    (tree / "tests").mkdir()
    (tree / "tests" / "__init__.py").write_text("")
    only = tmp_path / "only"
    only.mkdir()
    (only / "aios").symlink_to(tree / "aios")
    code = ("import importlib.util\n"
            "from cerebrum.utils import aios_checkout\n"
            "print(aios_checkout.require())\n"
            "print(importlib.util.find_spec('tests.agents') is not None)\n")
    result = run_python(code, REPO, this_checkout=False,
                        PYTHONPATH=f"{only}:{REPO}", AIOS_ROOT=str(tree))
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.split("\n")[:2] == [str(tree.resolve()), "True"]
    # The tree itself on the path: the harness still finds it, the
    # suite's own tests package does not survive.
    result = run_python(code, REPO, this_checkout=False,
                        PYTHONPATH=f"{tree}:{REPO}", AIOS_ROOT=str(tree))
    assert result.stdout.split("\n")[:2] == [str(tree.resolve()), "False"]


def test_aios_root_naming_another_checkout_is_refused(monkeypatch, tmp_path):
    """``AIOS_ROOT`` no longer selects the code. A driver exports it as
    the checkout its kernel runs from: importing another checkout's
    library would score that kernel with another matcher, silently."""
    monkeypatch.setenv("AIOS_ROOT", str(tmp_path))
    for call in (aios_checkout.aios_root, aios_checkout.require,
                 library.load):
        with pytest.raises(ImportError) as error:
            call()
        assert str(tmp_path) in str(error.value)
        assert str(aios_checkout.package_dir().parent) in str(error.value)


def test_the_harness_refuses_to_import_under_another_aios_root(tmp_path):
    result = run_python("import benchmarks.shared_memory.probes\n",
                        tmp_path, AIOS_ROOT=str(tmp_path))
    assert result.returncode != 0
    assert "AIOS_ROOT" in result.stderr and "ImportError" in result.stderr
    result = run_python("import benchmarks.shared_memory.ablation\n",
                        tmp_path, AIOS_ROOT=str(tmp_path))
    assert result.returncode != 0
    assert "AIOS_ROOT" in result.stderr and "ImportError" in result.stderr


def test_without_a_package_the_root_is_aios_root_or_nothing(monkeypatch,
                                                            tmp_path):
    monkeypatch.setattr(aios_checkout, "package_dir", lambda: None)
    monkeypatch.delenv("AIOS_ROOT", raising=False)
    assert aios_checkout.aios_root() is None
    monkeypatch.setenv("AIOS_ROOT", str(tmp_path))
    assert aios_checkout.aios_root() == tmp_path.resolve()
    with pytest.raises(ImportError, match="not importable"):
        aios_checkout.require()


def test_a_namespace_directory_or_a_module_is_not_the_package(monkeypatch):
    class Spec:
        def __init__(self, origin, has_location=True):
            self.origin, self.has_location = origin, has_location
            self.submodule_search_locations = ["/somewhere/aios"]

    for spec in (None, Spec(None), Spec("/somewhere/aios.py"),
                 Spec("/somewhere/aios/__init__.py", has_location=False)):
        monkeypatch.setattr(importlib.util, "find_spec", lambda name: spec)
        assert aios_checkout.package_dir() is None

    def raises(name):
        raise ValueError("aios.__spec__ is None")

    monkeypatch.setattr(importlib.util, "find_spec", raises)
    assert aios_checkout.package_dir() is None


# -- what reads the directory ---------------------------------------------

def test_the_kernel_commit_is_the_imported_checkouts(monkeypatch):
    monkeypatch.delenv("AIOS_ROOT", raising=False)
    root = aios_checkout.aios_root()
    head = git(root, "rev-parse", "HEAD")
    assert models._kernel_commit() in (head, head + "-dirty")


def test_the_kernel_commit_follows_the_lookup(monkeypatch, tmp_path):
    """Before, it was the commit of a sibling directory named AIOS,
    whatever library the run imported."""
    git(tmp_path, "init", "-q")
    (tmp_path / "f").write_text("x")
    git(tmp_path, "add", "f")
    git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@example.com",
        "commit", "-q", "-m", "one")
    monkeypatch.setattr(aios_checkout, "aios_root", lambda: tmp_path)
    assert models._kernel_commit() == git(tmp_path, "rev-parse", "HEAD")


def test_the_kernel_commit_is_never_an_enclosing_repositorys(monkeypatch):
    """``git -C`` answers for any directory inside a work tree: a
    package copied into this checkout's venv would be recorded under
    Cerebrum's commit."""
    inside = REPO / "benchmarks"
    assert git(inside, "rev-parse", "HEAD")  # git does answer there
    monkeypatch.setattr(aios_checkout, "aios_root", lambda: inside)
    assert models._kernel_commit() is None


def test_no_kernel_commit_without_a_checkout_or_under_a_mismatch(monkeypatch,
                                                                 tmp_path):
    monkeypatch.setattr(aios_checkout, "aios_root", lambda: None)
    assert models._kernel_commit() is None
    monkeypatch.setattr(aios_checkout, "aios_root", lambda: tmp_path)
    assert models._kernel_commit() is None  # not a repository
    monkeypatch.undo()
    monkeypatch.setenv("AIOS_ROOT", str(tmp_path))
    assert models._kernel_commit() is None  # another checkout named
    # No importable package: AIOS_ROOT names a real checkout, and still
    # no commit is recorded (no results file can be written then).
    monkeypatch.setenv("AIOS_ROOT", str(aios_checkout.package_dir().parent))
    monkeypatch.setattr(aios_checkout, "package_dir", lambda: None)
    assert aios_checkout.aios_root() is not None
    assert models._kernel_commit() is None


def test_the_report_redaction_reads_the_imported_checkouts_files(
        monkeypatch, tmp_path):
    """Its copy in a venv's site-packages looked for a sibling of the
    venv. It reads the checkout the package comes from, and the one
    ``AIOS_ROOT`` names when that is another."""
    from cerebrum.utils import pytest_redact

    monkeypatch.delenv("AIOS_ROOT", raising=False)
    root = aios_checkout.package_dir().parent
    assert pytest_redact._kernel_roots() == [root]
    monkeypatch.setenv("AIOS_ROOT", str(root))
    assert pytest_redact._kernel_roots() == [root]
    monkeypatch.setenv("AIOS_ROOT", str(tmp_path))
    assert pytest_redact._kernel_roots() == [root, tmp_path]
    monkeypatch.setattr(aios_checkout, "package_dir", lambda: None)
    assert pytest_redact._kernel_roots() == [tmp_path]
    monkeypatch.delenv("AIOS_ROOT")
    assert pytest_redact._kernel_roots() == []



def test_the_report_redaction_reads_both_roots(monkeypatch, tmp_path):
    """The keys of the imported checkout and of the one ``AIOS_ROOT``
    names. Read through the uncached function: the hook caches its
    keys for the session, and a test must never leave its fake set in
    that cache (the hook would then redact no real key)."""
    from cerebrum.utils import pytest_redact

    imported, named = tmp_path / "imported", tmp_path / "named"
    (imported / "aios").mkdir(parents=True)
    named.mkdir()
    (imported / ".env").write_text("AZURE_API_KEY=not-a-real-key-000111\n")
    (named / ".env").write_text("OPENAI_API_KEY=not-a-real-key-000222\n")
    monkeypatch.setattr(aios_checkout, "package_dir",
                        lambda: imported / "aios")
    monkeypatch.setenv("AIOS_ROOT", str(named))
    configs = pytest_redact._file_configs.__wrapped__()
    assert {"azure_api_key": "not-a-real-key-000111"} in configs
    assert {"openai_api_key": "not-a-real-key-000222"} in configs


def test_no_test_leaves_a_fake_key_set_in_the_hooks_cache():
    """Run after the redaction tests in this file: the cached set is
    the real one (the checkout's files and nothing of a test's)."""
    from cerebrum.utils import pytest_redact

    if pytest_redact._file_configs.cache_info().currsize:
        assert pytest_redact._file_configs() == \
            pytest_redact._file_configs.__wrapped__()


# -- one lookup -------------------------------------------------------------

SIBLING = re.compile(r"""/\s*["']AIOS["']""")
OLD_NAMES = ("MATCHER_PATH", "ABLATION_PATH", "DEFAULT_ROOT", "DEFAULT_AIOS",
             "_library_matching", "_library_ablation")


def sources(tops=("cerebrum", "benchmarks", "aios_stub")):
    for top in tops:
        for path in sorted((REPO / top).rglob("*.py")):
            if path.stem.isidentifier() and path != Path(__file__).resolve():
                yield path


def test_no_module_finds_the_kernel_by_a_path_of_its_own():
    """Four modules computed a sibling ``AIOS`` directory by path
    arithmetic and two loaded library files by path. One lookup now."""
    lookup = REPO / "cerebrum" / "utils" / "aios_checkout.py"
    found = []
    for path in sources():
        text = path.read_text()
        if SIBLING.search(text):
            found.append(f"{path.relative_to(REPO)}: a sibling AIOS path")
        found += [f"{path.relative_to(REPO)}: {name}"
                  for name in OLD_NAMES if name in text]
        if path != lookup and "AIOS_ROOT" in text and (
                "environ" in text or "getenv" in text):
            if re.search(r"""(environ|getenv)[^\n]*AIOS_ROOT""", text):
                found.append(f"{path.relative_to(REPO)}: reads AIOS_ROOT")
    # pytest_redact reads AIOS_ROOT as a second place to look for keys.
    assert found == ["cerebrum/utils/pytest_redact.py: reads AIOS_ROOT"], \
        found
    # The tests too (the Graphiti helper was the fourth module).
    in_tests = [f"{path.relative_to(REPO)}: {name}"
                for path in sources(("tests",))
                for name in OLD_NAMES + ("sibling AIOS path",)
                if (name in path.read_text() if name in OLD_NAMES
                    else SIBLING.search(path.read_text()))]
    assert in_tests == [], in_tests


def test_the_graphiti_helper_reads_the_lookups_checkout(monkeypatch,
                                                         tmp_path):
    from tests.agents import _graphiti_script as script

    monkeypatch.setattr(aios_checkout, "aios_root", lambda: tmp_path)
    assert script.aios_root() == tmp_path
    (tmp_path / ".env").write_text("NEO4J_URI=bolt://127.0.0.1:2\n")
    monkeypatch.setenv("NEO4J_URI", "x")
    monkeypatch.delenv("NEO4J_URI")
    script.load_env()
    assert os.environ["NEO4J_URI"] == "bolt://127.0.0.1:2"

    def refused():
        raise ImportError("another checkout")

    monkeypatch.setattr(aios_checkout, "aios_root", refused)
    assert script.aios_root() is None
    script.load_env()  # no root: nothing read, nothing raised


def test_no_code_imports_the_stub_under_the_kernels_name():
    """An import of a stub module as ``aios.`` would now bind the
    kernel's module of that name, or fail."""
    stub_only = re.compile(
        r"^\s*from aios\.(config\.config_loader|memory\.mem0_provider|"
        r"memory\.pending_writes_tracker)\b|"
        r"^\s*from aios\.memory\.context_injector import[^\n]*"
        r"InjectionResult", re.MULTILINE)
    paths = list(sources()) + sorted((REPO / "tests").rglob("*.py"))
    assert [str(p.relative_to(REPO)) for p in paths
            if p != Path(__file__).resolve()
            and stub_only.search(p.read_text())] == []
