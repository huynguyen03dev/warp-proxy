"""
Configuration loader for warp-proxy.

Reads config.yml and provides typed access to all settings.
Supports wildcard model name matching via fnmatch.
"""

import os
import fnmatch
from typing import Optional

import yaml


_DEFAULT_CONFIG = {
    "api": {"base_url": "http://localhost:8317", "key": ""},
    "proxy_auth": {"user": "", "pass": ""},
    "model_override": "",
    "model_mappings": {},
    "debug": False,
}


class Config:
    def __init__(self, data: dict):
        api = data.get("api") or {}
        self.api_base: str = api.get("base_url", _DEFAULT_CONFIG["api"]["base_url"])
        self.api_key: str = api.get("key", "")

        auth = data.get("proxy_auth") or {}
        self.proxy_user: str = auth.get("user", "") or ""
        self.proxy_pass: str = auth.get("pass", "") or ""

        self.model_override: str = data.get("model_override", "") or ""
        self.model_mappings: dict[str, str] = data.get("model_mappings") or {}
        self.debug: bool = bool(data.get("debug", False))
        self.max_context_tokens: int = int(data.get("max_context_tokens", 190000) or 190000)
        self.passthrough: bool = bool(data.get("passthrough", False))

    def resolve_model(self, warp_model: str) -> str:
        """Resolve a Warp model name to the target model using mappings.

        Exact matches are checked first, then wildcard patterns
        are evaluated in definition order. First match wins.
        """
        if self.model_override:
            return self.model_override

        # Exact match
        if warp_model in self.model_mappings:
            return self.model_mappings[warp_model]

        # Wildcard match (order-preserving, dict is ordered in Python 3.7+)
        for pattern, target in self.model_mappings.items():
            if pattern != warp_model and fnmatch.fnmatch(warp_model, pattern):
                return target

        # No match — pass through
        return warp_model


def load_config(config_path: Optional[str] = None) -> Config:
    """Load config from YAML file.

    Search order:
    1. Explicit config_path argument
    2. CONFIG_PATH environment variable
    3. <project_root>/config.yml
    """
    if not config_path:
        config_path = os.environ.get("CONFIG_PATH", "")

    if not config_path:
        project_root = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        config_path = os.path.join(project_root, "config.yml")

    if os.path.exists(config_path):
        with open(config_path) as f:
            data = yaml.safe_load(f) or {}
    else:
        data = {}

    cfg = Config(data)

    # Export proxy auth to env so entrypoint.sh can use them for --proxyauth
    if cfg.proxy_user:
        os.environ.setdefault("PROXY_USER", cfg.proxy_user)
    if cfg.proxy_pass:
        os.environ.setdefault("PROXY_PASS", cfg.proxy_pass)

    return cfg


class ConfigManager:
    """Auto-reloading config manager. Checks file mtime on each access."""

    def __init__(self):
        self._cfg: Optional[Config] = None
        self._path: str = ""
        self._mtime: float = 0.0
        self._on_change_cb = None
        self._resolve_path()
        self._load()

    def _resolve_path(self):
        self._path = os.environ.get("CONFIG_PATH", "")
        if not self._path:
            project_root = os.path.dirname(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            )
            self._path = os.path.join(project_root, "config.yml")

    def _load(self):
        old_cfg = self._cfg
        self._cfg = load_config(self._path)
        try:
            self._mtime = os.path.getmtime(self._path)
        except OSError:
            self._mtime = 0.0
        if old_cfg is not None and self._on_change_cb:
            self._on_change_cb(old_cfg, self._cfg)

    def on_change(self, callback):
        """Register a callback(old_cfg, new_cfg) invoked on config reload."""
        self._on_change_cb = callback

    def get(self) -> Config:
        """Return current config, reloading if file changed."""
        try:
            current_mtime = os.path.getmtime(self._path)
        except OSError:
            return self._cfg
        if current_mtime != self._mtime:
            self._load()
        return self._cfg
