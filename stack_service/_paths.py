"""Path and module resolution helpers for ``stack_service``.

Delegates cleanly to the stack's existing scripts and packages without
duplicating their business logic. Stdlib-only, Python >= 3.11.
"""

from __future__ import annotations

import os
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType

_PACKAGE_DIR = Path(__file__).resolve().parent


def repo_root() -> Path:
    """Resolve the agent-stack-train root directory for bundled scripts."""
    env_root = os.environ.get("AGENT_STACK_ROOT")
    if env_root:
        candidate = Path(env_root).expanduser().resolve()
        if (candidate / "scripts").is_dir():
            return candidate
    pkg_parent = _PACKAGE_DIR.parent
    if (pkg_parent / "scripts").is_dir():
        return pkg_parent
    cwd = Path.cwd().resolve()
    if (cwd / "scripts").is_dir():
        return cwd
    return pkg_parent


def cache_gc_script(root: Path | None = None) -> Path:
    """Path to the tool-agnostic ACS cache sweeper."""
    base = root or repo_root()
    return base / "acs" / "modules" / "coordination" / "multi-agent-hotload" / "v0.1.0" / "scripts" / "cache_gc.py"


def audit_budget_script(root: Path | None = None) -> Path:
    """Path to the startup-budget auditor script."""
    base = root or repo_root()
    return base / "scripts" / "audit_startup_budget.py"


def validate_octo_script(root: Path | None = None) -> Path:
    """Path to the live Octo validation script."""
    base = root or repo_root()
    return base / "scripts" / "validate_octo_live.py"


def ensure_continuity_importable(root: Path | None = None) -> None:
    """Make ``continuity`` importable either as an installed dist or from ``pcm/src``."""
    try:
        import continuity  # noqa: F401
        return
    except ImportError:
        pass
    base = root or repo_root()
    pcm_src = str(base / "pcm" / "src")
    if Path(pcm_src).is_dir() and pcm_src not in sys.path:
        sys.path.insert(0, pcm_src)


def load_module(name: str, script_path: Path) -> ModuleType:
    """Load a standalone stack script as a Python module without executing ``__main__``."""
    if not script_path.is_file():
        raise FileNotFoundError(f"Expected stack script not found: {script_path}")
    spec = spec_from_file_location(name, script_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not build import spec for {script_path}")
    module = module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module
