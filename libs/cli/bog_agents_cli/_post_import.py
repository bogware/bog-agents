"""Run a callback when a module is imported, without importing it first.

Some fixes patch a third-party module (see the Anthropic client patches in
`server_graph.py`). Installing such a patch by importing the module at startup
makes every session pay that import, including the ones that never use it.
`when_imported` installs the patch the moment the module is loaded instead,
whoever loads it and whenever: before any code can use the unpatched module,
and never if nothing imports it.
"""

from __future__ import annotations

import importlib.abc
import importlib.util
import logging
import sys
import threading
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from importlib.machinery import ModuleSpec
    from types import ModuleType

logger = logging.getLogger(__name__)


def when_imported(module_name: str, callback: Callable[[ModuleType], None]) -> None:
    """Call `callback(module)` once `module_name` has been imported.

    If the module is already imported the callback runs immediately. Otherwise
    it runs right after the module's own code finishes executing, before the
    importing statement returns. A callback that raises is logged and never
    breaks the import.

    Args:
        module_name: Fully qualified module name, e.g. `langchain_anthropic.chat_models`.
        callback: Receives the imported module.
    """
    module = sys.modules.get(module_name)
    if module is not None:
        _fire(callback, module)
        return
    sys.meta_path.insert(0, _PostImportFinder(module_name, callback))


def _fire(callback: Callable[[ModuleType], None], module: ModuleType) -> None:
    try:
        callback(module)
    except Exception:
        logger.warning("Post-import hook for %s failed", module.__name__, exc_info=True)


class _PostImportFinder(importlib.abc.MetaPathFinder):
    """Finds one named module through the normal machinery and wraps its loader."""

    def __init__(
        self, module_name: str, callback: Callable[[ModuleType], None]
    ) -> None:
        self._module_name = module_name
        self._callback = callback
        self._resolving = threading.local()

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None = None,  # noqa: ARG002 - MetaPathFinder protocol
        target: ModuleType | None = None,  # noqa: ARG002 - MetaPathFinder protocol
    ) -> ModuleSpec | None:
        """Return a spec for the watched module whose loader fires the callback."""
        if fullname != self._module_name or getattr(self._resolving, "active", False):
            return None
        # Ask the remaining finders for the real spec; the flag keeps this
        # finder out of that lookup.
        self._resolving.active = True
        try:
            spec = importlib.util.find_spec(fullname)
        finally:
            self._resolving.active = False
        if spec is None or spec.loader is None:
            return None
        # One shot: later imports of the module come from `sys.modules`.
        try:
            sys.meta_path.remove(self)
        except ValueError:
            pass
        spec.loader = _PostImportLoader(spec.loader, self._callback)
        return spec


class _PostImportLoader(importlib.abc.Loader):
    """Delegates to the real loader, then fires the callback."""

    def __init__(self, inner: Any, callback: Callable[[ModuleType], None]) -> None:  # noqa: ANN401 - any importlib loader
        self._inner = inner
        self._callback = callback

    def create_module(self, spec: ModuleSpec) -> ModuleType | None:
        """Defer module creation to the real loader."""
        return self._inner.create_module(spec)

    def exec_module(self, module: ModuleType) -> None:
        """Execute the module with the real loader, then run the hook."""
        self._inner.exec_module(module)
        _fire(self._callback, module)

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 - forwards get_source, get_filename, is_package, ...
        return getattr(self._inner, name)
