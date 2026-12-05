"""Configuration loading, validation, and persistence for Aya.

All settings live in a single ``config.toml`` file at the project root.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from aya.core.exceptions import ConfigurationError

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_CONFIG_PATH = _PROJECT_ROOT / "config.toml"


def _format_scalar(key: str, value: Any) -> str:
    if isinstance(value, bool):
        return f"{key} = {'true' if value else 'false'}"
    if isinstance(value, (int, float)):
        return f"{key} = {value}"
    if isinstance(value, str):
        return f'{key} = "{value}"'
    if isinstance(value, (list, tuple)):
        parts = []
        for v in value:
            if isinstance(v, (int, float, bool)):
                parts.append(str(v).lower() if isinstance(v, bool) else str(v))
            else:
                parts.append(f'"{v}"')
        return f"{key} = [{', '.join(parts)}]"
    return f'{key} = "{value}"'


def _write_table_body(values: dict[str, Any], lines: list[str], prefix: str = "") -> None:
    for key, value in values.items():
        full = f"{prefix}{key}"
        if isinstance(value, dict):
            if prefix:
                lines.append(f"[{full}]")
            _write_table_body(value, lines, prefix=f"{full}.")
        else:
            lines.append(_format_scalar(full, value))


class ConfigManager:
    """Manage configuration from a single TOML file with env overrides."""

    def __init__(
        self,
        *,
        env_prefix: str = "AYA_",
        config_path: str | Path | None = None,
    ) -> None:
        self.env_prefix = env_prefix
        self._config_path = Path(config_path) if config_path else _DEFAULT_CONFIG_PATH
        self._values: dict[str, Any] = {}
        self.reload()

    @property
    def values(self) -> dict[str, Any]:
        return dict(self._values)

    @property
    def config_path(self) -> Path:
        return self._config_path

    def reload(self) -> None:
        values: dict[str, Any] = {}
        if self._config_path.exists():
            values.update(self._load_toml(self._config_path))
        values.update(self._load_env())
        self._values = values

    def save(self, overrides: dict[str, Any] | None = None) -> None:
        data = dict(self._values)
        if overrides:
            data.update(overrides)
        self._write_toml(self._config_path, data)
        self._values = data

    def get(self, key: str, default: Any = None) -> Any:
        return self._values.get(key, default)

    def get_nested(self, *keys: str, default: Any = None) -> Any:
        cur: Any = self._values
        for k in keys:
            if isinstance(cur, dict):
                cur = cur.get(k)
            else:
                return default
            if cur is None:
                return default
        return cur

    def require(self, key: str) -> Any:
        if key not in self._values or self._values[key] in (None, ""):
            raise ConfigurationError(f"Missing required config key '{key}'")
        return self._values[key]

    def set(self, key: str, value: Any) -> None:
        if not key:
            raise ConfigurationError("Config key cannot be empty")
        self._values[key] = value

    def update(self, values: Mapping[str, Any]) -> None:
        for key, value in values.items():
            self.set(key, value)

    def _load_toml(self, path: Path) -> dict[str, Any]:
        if not path.exists():
            raise ConfigurationError(f"Config file not found: {path}")
        try:
            import tomllib

            with path.open("rb") as fh:
                data = tomllib.load(fh)
        except Exception as exc:
            raise ConfigurationError(f"Invalid TOML config file: {path}") from exc
        if not isinstance(data, dict):
            raise ConfigurationError("Config file must contain a table")
        return data

    def _write_toml(self, path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            import tomli_w

            path.write_bytes(tomli_w.dumps(data).encode("utf-8"))
        except Exception:
            # Fallback: minimal TOML writer for simple flat + nested tables.
            text = self._dumps_simple(data)
            path.write_text(text, encoding="utf-8")

    @staticmethod
    def _dumps_simple(data: dict[str, Any]) -> str:
        lines: list[str] = []
        for section, values in data.items():
            if isinstance(values, dict):
                lines.append(f"[{section}]")
                _write_table_body(values, lines)
            else:
                lines.append(_format_scalar(section, values))
            lines.append("")
        return "\n".join(lines)

    def _load_env(self) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for key, value in os.environ.items():
            if key.startswith(self.env_prefix):
                normalized = key[len(self.env_prefix) :].lower()
                values[normalized] = self._coerce_value(value)
        return values

    def _coerce_value(self, value: str) -> Any:
        lowered = value.lower()
        if lowered in {"true", "false"}:
            return lowered == "true"
        if lowered in {"none", "null"}:
            return None
        try:
            return int(value)
        except ValueError:
            pass
        try:
            return float(value)
        except ValueError:
            return value
