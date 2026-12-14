"""Register _pytest_session_log in every pytest run of this interpreter, without an entry point.

Imported at interpreter start by _pytest_session_log.pth (both in the venv's site-packages; environment/Dockerfile
installs them). It waits for pytest's `_pytest.config` module to be imported, then wraps its `get_config` so every
new pytest config (a command-line run, `python -m pytest`, an xdist worker, an in-process pytester run) imports the
plugin by name. Plugins registered by name are not listed on pytest's "plugins:" line (only entry-point plugins
are), and nothing is added to the environment of child processes. `-p no:_pytest_session_log` unloads it;
PYTEST_SESSION_LOG=off keeps it from loading. This module itself imports nothing but os and sys at start-up.
"""
import os
import sys

NAME = "_pytest_session_log"


def _patch(config_module):
    orig = config_module.get_config
    if getattr(orig, "_session_log", False):
        return

    def get_config(*args, **kwargs):
        config = orig(*args, **kwargs)
        if os.environ.get("PYTEST_SESSION_LOG", "").strip().lower() != "off":
            config.pluginmanager.import_plugin(NAME)
        return config

    get_config._session_log = True
    config_module.get_config = get_config


class _Finder:
    """A meta path finder that only acts on `_pytest.config`: it finds the real module and patches it after it ran."""

    def find_spec(self, name, path=None, target=None):
        if name != "_pytest.config":
            return None
        import importlib.util
        sys.meta_path.remove(self)  # once: find the real spec without this finder
        spec = importlib.util.find_spec(name)
        if spec is None or spec.loader is None:
            return spec
        run = spec.loader.exec_module

        def exec_module(module):
            run(module)
            _patch(module)

        spec.loader.exec_module = exec_module
        return spec


if "_pytest.config" in sys.modules:
    _patch(sys.modules["_pytest.config"])
elif not any(isinstance(f, _Finder) for f in sys.meta_path):
    sys.meta_path.insert(0, _Finder())
