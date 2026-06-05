import os
from pathlib import Path
from typing import Any, Optional

try:
    import tomllib
except ImportError:
    try:
        import tomli as tomllib
    except ImportError:
        raise ImportError(
            "Please install tomli or use Python 3.11+ to use this module."
        )


class Config:
    def __init__(self, config_path: str = "config.toml"):
        self.config_path = Path(__file__).parent / config_path
        self._config: dict = {}
        self.load()

    def load(self) -> None:
        if not self.config_path.exists():
            raise FileNotFoundError(f"Config file not found at {self.config_path}")
        else:
            try:
                with open(self.config_path, "rb") as f:
                    self._config = tomllib.load(f)
            except Exception as e:
                raise RuntimeError(f"Error loading config file: {e}")

    def get(self, key: str, default: Any = None) -> Any:
        keys = key.split(".")
        value = self._config
        for k in keys:
            if isinstance(value, dict):
                value = value.get(k)
            else:
                return default

            if value is None:
                return default
        return value


config = Config()
