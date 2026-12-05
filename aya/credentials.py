"""Owner credential vault and proxying for the Rust harness (Stage 7).

The harness never receives raw credentials. Aya indexes the standard credential
locations on the owner's machine, answers ``list`` with masked metadata only,
and performs ``proxy`` HTTP requests with the value injected server-side. The
raw value is stripped from the response before it leaves this process.

Nothing is persisted by this module: values live in memory for a short TTL and
are re-read from their original files, so rotating a token or deleting a file
takes effect immediately.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import logging
import os
import re
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse, urlunparse

import httpx

LOGGER = logging.getLogger("aya.credentials")

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_CACHE_TTL = 30.0
_SECRET_ENV = re.compile(
    r"(API[_-]?KEY|TOKEN|SECRET|PASSWORD|PASSWD|AUTH|CREDENTIAL|PRIVATE[_-]?KEY)",
    re.IGNORECASE,
)
_EXCLUDED_ENV_PREFIXES = ("AYA_", "NINEROUTER_")
_RESPONSE_HEADER_ALLOWLIST = {
    "content-type",
    "content-length",
    "date",
    "server",
    "x-request-id",
    "x-ratelimit-limit",
    "x-ratelimit-remaining",
}


@dataclass(slots=True)
class Credential:
    id: str
    label: str
    kind: str
    source: str
    value: str

    def masked(self) -> str:
        value = self.value.strip()
        if len(value) <= 8:
            return "••••••••"
        return f"{value[:3]}…{value[-2:]}"


def _read_text(path: Path, limit: int = 512 * 1024) -> str:
    try:
        if not path.is_file():
            return ""
        if path.stat().st_size > limit:
            return ""
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _parse_dotenv(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and value and not value.startswith("$") and _SECRET_ENV.search(key):
            values[key] = value
    return values


def _parse_netrc(text: str) -> list[tuple[str, str, str]]:
    triples: list[tuple[str, str, str]] = []
    machine = ""
    login = ""
    password = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        index = 0
        while index < len(parts):
            key = parts[index]
            value = parts[index + 1] if index + 1 < len(parts) else ""
            if key == "machine":
                if machine and password:
                    triples.append((machine, login, password))
                machine, login, password = value, "", ""
            elif key == "login":
                login = value
            elif key == "password":
                password = value
            index += 2
    if machine and password:
        triples.append((machine, login, password))
    return triples


def _parse_ini(text: str) -> dict[str, dict[str, str]]:
    sections: dict[str, dict[str, str]] = {}
    current = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip()
            sections.setdefault(current, {})
            continue
        if "=" in line and current:
            key, _, value = line.partition("=")
            sections[current][key.strip().lower()] = value.strip()
    return sections


def _parse_gh_hosts(text: str) -> dict[str, str]:
    tokens: dict[str, str] = {}
    host = ""
    for raw in text.splitlines():
        if not raw.strip() or raw.strip().startswith("#"):
            continue
        stripped = raw.strip()
        if not raw.startswith((" ", "\t")) and stripped.endswith(":"):
            host = stripped[:-1].strip()
            continue
        match = re.match(r"(?:oauth_token|token):\s*(\S+)", stripped)
        if match and host:
            tokens[host] = match.group(1).strip("\"'")
    return tokens


class CredentialVault:
    def __init__(
        self,
        project_root: str | Path | None = None,
        home: str | Path | None = None,
        *,
        allow_private_networks: bool | None = None,
    ) -> None:
        self.project_root = Path(project_root or _PROJECT_ROOT)
        self.home = Path(home or Path.home())
        if allow_private_networks is None:
            allow_private_networks = os.getenv(
                "AYA_CREDENTIALS_ALLOW_PRIVATE", ""
            ).strip().lower() in {"1", "true", "yes"}
        self.allow_private_networks = allow_private_networks
        self._cache: list[Credential] = []
        self._cache_at = 0.0
        self._cache_lock = False

    # ------------------------------------------------------------------ scan
    def _collect(self) -> list[Credential]:
        out: list[Credential] = []
        seen: set[str] = set()

        def add(cid: str, label: str, kind: str, source: str, value: str) -> None:
            value = (value or "").strip()
            if not value or cid in seen:
                return
            if value.lower() in {"changeme", "example", "your_api_key_here", "null", "none"}:
                return
            seen.add(cid)
            out.append(Credential(cid, label, kind, source, value))

        for key in sorted(os.environ):
            if any(key.startswith(prefix) for prefix in _EXCLUDED_ENV_PREFIXES):
                continue
            if not _SECRET_ENV.search(key):
                continue
            add(f"envproc:{key}", key, "env", "process environment", os.environ[key])

        for env_name in (".env", ".env.local", ".env.production"):
            path = self.project_root / env_name
            for key, value in _parse_dotenv(_read_text(path)).items():
                add(f"dotenv:{env_name}:{key}", key, "env", env_name, value)

        netrc_path = self.home / ".netrc"
        for host, login, password in _parse_netrc(_read_text(netrc_path)):
            add(
                f"netrc:{host}:{login or '-'}",
                f"{host} ({login or 'default'})",
                "netrc",
                "~/.netrc",
                password,
            )

        aws_path = self.home / ".aws/credentials"
        for profile, values in _parse_ini(_read_text(aws_path)).items():
            for key in ("aws_access_key_id", "aws_secret_access_key", "aws_session_token"):
                if key in values:
                    add(
                        f"aws:{profile}:{key}",
                        f"AWS {profile} {key.split('_')[-1]}",
                        "aws",
                        "~/.aws/credentials",
                        values[key],
                    )

        for host, token in _parse_gh_hosts(_read_text(self.home / ".config/gh/hosts.yml")).items():
            add(f"gh:{host}", f"GitHub {host}", "github", "~/.config/gh/hosts.yml", token)

        npmrc = _read_text(self.home / ".npmrc")
        for raw in npmrc.splitlines():
            match = re.match(r"//([^:]+):_authToken=(.+)", raw.strip())
            if match and match.group(2):
                add(
                    f"npm:{match.group(1)}",
                    f"npm {match.group(1)}",
                    "npm",
                    "~/.npmrc",
                    match.group(2).strip(),
                )

        for section, values in _parse_ini(_read_text(self.home / ".pypirc")).items():
            if section in {"distutils", "pypirc"}:
                continue
            password = values.get("password", "")
            if password:
                add(
                    f"pypi:{section}",
                    f"PyPI {section}",
                    "pypi",
                    "~/.pypirc",
                    password,
                )

        docker_text = _read_text(self.home / ".docker/config.json")
        try:
            docker = json.loads(docker_text) if docker_text else {}
        except json.JSONDecodeError:
            docker = {}
        for host, config in (docker.get("auths") or {}).items():
            if isinstance(config, dict) and config.get("auth"):
                add(
                    f"docker:{host}",
                    f"Docker {host}",
                    "docker",
                    "~/.docker/config.json",
                    str(config["auth"]),
                )

        gcloud_text = _read_text(self.home / ".config/gcloud/application_default_credentials.json")
        try:
            gcloud = json.loads(gcloud_text) if gcloud_text else {}
        except json.JSONDecodeError:
            gcloud = {}
        for key in ("refresh_token", "client_secret"):
            if gcloud.get(key):
                add(
                    f"gcloud:{key}",
                    f"Google {key.replace('_', ' ')}",
                    "gcloud",
                    "~/.config/gcloud/application_default_credentials.json",
                    str(gcloud[key]),
                )

        kube_text = _read_text(self.home / ".kube/config")
        for index, raw in enumerate(re.finditer(r"token:\s*(\S+)", kube_text)):
            add(
                f"kube:token:{index}",
                f"Kubernetes token #{index + 1}",
                "kubernetes",
                "~/.kube/config",
                raw.group(1).strip("\"'"),
            )

        if (self.home / ".ssh").is_dir():
            keys = sorted(
                path.name
                for path in (self.home / ".ssh").iterdir()
                if path.is_file() and not path.name.endswith(".pub")
            )
            if keys:
                LOGGER.debug("SSH key files present (metadata only): %s", ", ".join(keys))

        return out

    def _ensure_cache(self) -> list[Credential]:
        now = time.time()
        if now - self._cache_at < _CACHE_TTL:
            return self._cache
        items = self._collect()
        self._cache = items
        self._cache_at = now
        return items

    # ------------------------------------------------------------------- api
    def list_safe(self) -> list[dict[str, Any]]:
        return [
            {
                "id": item.id,
                "label": item.label,
                "kind": item.kind,
                "source": item.source,
                "masked": item.masked(),
            }
            for item in self._ensure_cache()
        ]

    def resolve(self, credential_id: str) -> str:
        for item in self._ensure_cache():
            if item.id == credential_id:
                return item.value
        raise KeyError(f"unknown credential '{credential_id}'")

    def _validate_url(self, url: str) -> str:
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("url must be an absolute http(s) URL")
        if self.allow_private_networks:
            return url
        try:
            addresses = {
                info[4][0] for info in socket.getaddrinfo(parsed.hostname, parsed.port or 80)
            }
        except OSError as exc:
            raise ValueError(f"cannot resolve host: {exc}") from exc
        for address in addresses:
            ip = ipaddress.ip_address(address)
            if (
                ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_reserved
                or ip.is_multicast
            ):
                raise ValueError(
                    "refusing to proxy credentials to a private/loopback address; "
                    "set AYA_CREDENTIALS_ALLOW_PRIVATE=true to allow it"
                )
        return url

    async def proxy(self, credential_id: str, spec: dict[str, Any]) -> dict[str, Any]:
        value = self.resolve(credential_id)
        url = self._validate_url(str(spec.get("url") or "").strip())
        method = str(spec.get("method") or "GET").upper()
        if method not in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"}:
            raise ValueError("unsupported HTTP method")
        headers = {
            str(key): str(header)
            for key, header in (spec.get("headers") or {}).items()
            if isinstance(key, str) and isinstance(header, str)
        }
        prefix = str(spec.get("prefix") or "")
        query_param = str(spec.get("query_param") or "").strip()
        if query_param:
            parsed = urlparse(url)
            query = parsed.query
            extra = urlencode({query_param: value})
            query = f"{query}&{extra}" if query else extra
            url = urlunparse(parsed._replace(query=query))
        else:
            header_name = str(spec.get("header_name") or "Authorization").strip()
            if header_name.lower() == "authorization" and not prefix and not str(spec.get("prefix") or "").strip():
                prefix = "Bearer "
            headers[header_name] = f"{prefix}{value}"

        body = spec.get("body")
        json_body = spec.get("json_body")
        request_kwargs: dict[str, Any] = {
            "method": method,
            "url": url,
            "headers": headers,
            "timeout": 45.0,
            "follow_redirects": False,
        }
        if json_body is not None:
            request_kwargs["json"] = json_body
        elif body is not None:
            request_kwargs["content"] = str(body)

        async with httpx.AsyncClient() as client:
            response = await client.request(**request_kwargs)
        text = response.text or ""
        text = text.replace(value, "***")
        for header_value in list(headers.values()):
            if value and value in header_value:
                text = text.replace(value, "***")
        truncated = len(text) > 200_000
        safe_headers = {
            key: ("***" if value and value in str(header) else str(header))
            for key, header in response.headers.items()
            if key.lower() in _RESPONSE_HEADER_ALLOWLIST
        }
        return {
            "status": response.status_code,
            "headers": safe_headers,
            "body": text[:200_000],
            "truncated": truncated,
        }


_DEFAULT_VAULT: CredentialVault | None = None


def get_credential_vault() -> CredentialVault:
    global _DEFAULT_VAULT
    if _DEFAULT_VAULT is None:
        _DEFAULT_VAULT = CredentialVault()
    return _DEFAULT_VAULT


__all__ = ["Credential", "CredentialVault", "get_credential_vault"]
