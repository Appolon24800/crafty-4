"""Pumpkin MC server logic.

Isolated in its own module to keep Pumpkin-specific configuration parsing,
ban-list reading, and GitHub Releases binary resolution cleanly separated
from upstream Crafty Controller code.
"""

import json
import logging
import os
import platform
import re
from pathlib import Path
from urllib.parse import quote

import requests

from app.classes.helpers.helpers import Helpers

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11 fallback
    tomllib = None

logger = logging.getLogger(__name__)

PUMPKIN_GITHUB_REPO = "Pumpkin-MC/Pumpkin"
PUMPKIN_RELEASES_API = f"https://api.github.com/repos/{PUMPKIN_GITHUB_REPO}/releases"
PUMPKIN_RELEASES_WEB = f"https://github.com/{PUMPKIN_GITHUB_REPO}/releases"

EXECUTABLE_UNIX = "pumpkin"
EXECUTABLE_WINDOWS = "pumpkin.exe"

_REQUEST_HEADERS = {
    "Accept": "application/vnd.github+json",
    "User-Agent": "Crafty-Controller-Pumpkin",
}

_X86_64_V3_FLAGS = {"avx2", "bmi1", "bmi2", "fma", "movbe", "popcnt"}


def get_executable_name(is_windows: bool | None = None) -> str:
    """Return the default Pumpkin executable filename for the current OS."""
    if is_windows is None:
        is_windows = Helpers.is_os_windows()
    return EXECUTABLE_WINDOWS if is_windows else EXECUTABLE_UNIX


def parse_address_port(address: str, default: int) -> int:
    """Extract the TCP/UDP port from a Pumpkin address string like 0.0.0.0:25565."""
    if not address or not isinstance(address, str):
        return default
    text = address.strip()
    if ":" not in text:
        return default
    port_str = text.rsplit(":", 1)[1].strip()
    try:
        port = int(port_str)
    except ValueError:
        return default
    if 1 <= port <= 65535:
        return port
    return default


def _parse_toml_fallback(content: str) -> dict:
    """Minimal TOML subset parser used only when tomllib is unavailable."""
    result: dict = {}
    current = result
    for raw_line in content.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            current = result
            for part in section.split("."):
                part = part.strip()
                current = current.setdefault(part, {})
            continue
        if "=" in line:
            key, raw_val = line.split("=", 1)
            key = key.strip()
            val_str = raw_val.strip()
            if val_str.startswith('"') and val_str.endswith('"'):
                value: object = val_str[1:-1]
            elif val_str.lower() == "true":
                value = True
            elif val_str.lower() == "false":
                value = False
            else:
                try:
                    value = int(val_str)
                except ValueError:
                    value = val_str
            current[key] = value
    return result


def read_config(server_path: str | Path) -> dict:
    """Read and parse ``pumpkin.toml`` from ``server_path``."""
    config_path = os.path.join(str(server_path), "pumpkin.toml")
    try:
        os_path = Helpers.get_os_understandable_path(config_path)
        if tomllib is not None:
            with open(os_path, "rb") as file:
                return tomllib.load(file)
        with open(os_path, "r", encoding="utf-8") as file:
            return _parse_toml_fallback(file.read())
    except FileNotFoundError:
        return {}
    except Exception as exc:
        logger.warning("Failed to read pumpkin.toml at %s: %s", config_path, exc)
        return {}


def get_java_port(server_path: str | Path, default: int = 25565) -> int:
    """Return the configured Java Edition port from ``pumpkin.toml``."""
    config = read_config(server_path)
    java_cfg = config.get("networking", {}).get("java", {})
    if isinstance(java_cfg, dict) and "address" in java_cfg:
        return parse_address_port(java_cfg["address"], default)
    return default


def get_bedrock_port(server_path: str | Path, default: int = 19132) -> int:
    """Return the configured Bedrock Edition port from ``pumpkin.toml``."""
    config = read_config(server_path)
    bedrock_cfg = config.get("networking", {}).get("bedrock", {})
    if not isinstance(bedrock_cfg, dict):
        return default
    nethernet_cfg = bedrock_cfg.get("nethernet", {})
    if isinstance(nethernet_cfg, dict) and "address" in nethernet_cfg:
        return parse_address_port(nethernet_cfg["address"], default)
    if "address" in bedrock_cfg:
        return parse_address_port(bedrock_cfg["address"], default)
    return default


def get_game_port(server_path: str | Path, default: int = 25565) -> int:
    """Return the primary game port configured in ``pumpkin.toml``."""
    config = read_config(server_path)
    networking = config.get("networking", {})
    if not isinstance(networking, dict):
        return default
    java_cfg = networking.get("java", {})
    if isinstance(java_cfg, dict) and java_cfg.get("enabled", True):
        if "address" in java_cfg:
            return parse_address_port(java_cfg["address"], default)
        return default
    bedrock_cfg = networking.get("bedrock", {})
    if isinstance(bedrock_cfg, dict) and bedrock_cfg.get("enabled", False):
        return get_bedrock_port(server_path, default)
    return default


def write_initial_config(
    server_path: str | Path,
    java_port: int = 25565,
    bedrock_port: int | None = None,
) -> Path:
    """Write a minimal ``pumpkin.toml`` if one does not already exist.

    Pumpkin fills any omitted keys with its built-in defaults on first boot.
    Setting ``use_tty = false`` ensures piped stdin/stdout commands such as
    ``stop`` work cleanly under Crafty's process wrapper.
    """
    config_path = Path(server_path) / "pumpkin.toml"
    if config_path.exists():
        return config_path

    lines = [
        "[networking.java]",
        "enabled = true",
        f'address = "0.0.0.0:{int(java_port)}"',
        "",
    ]
    if bedrock_port is not None:
        lines.extend(
            [
                "[networking.bedrock.nethernet]",
                f'address = "0.0.0.0:{int(bedrock_port)}"',
                "",
            ]
        )
    lines.extend(
        [
            "[commands]",
            "use_console = true",
            "use_tty = false",
            "",
        ]
    )
    config_path.write_text("\n".join(lines), encoding="utf-8")
    return config_path


def get_banned_players(server_path: str | Path):
    """Read Pumpkin's ``data/banned-players.json`` (falling back to root)."""
    candidates = [
        os.path.join(str(server_path), "data", "banned-players.json"),
        os.path.join(str(server_path), "banned-players.json"),
    ]
    for candidate in candidates:
        os_path = Helpers.get_os_understandable_path(candidate)
        if not os.path.exists(os_path):
            continue
        try:
            with open(os_path, "r", encoding="utf-8") as file:
                data = json.load(file)
            return data if isinstance(data, list) else []
        except Exception as exc:
            logger.warning("Failed to read Pumpkin bans at %s: %s", candidate, exc)
            return {}
    return []


def _is_musl_linux() -> bool:
    """Best-effort detection of musl libc on Linux hosts."""
    if platform.system().lower() != "linux":
        return False
    libc, _ = platform.libc_ver()
    if libc.lower() == "glibc":
        return False
    if "musl" in libc.lower():
        return True
    return Path("/etc/alpine-release").exists()


def _supports_x86_64_v3() -> bool:
    """Best-effort detection of x86-64-v3 CPU features on Linux."""
    if platform.system().lower() != "linux":
        return False
    try:
        cpuinfo = Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    match = re.search(r"^flags\s*:\s*(.+)$", cpuinfo, flags=re.MULTILINE)
    if not match:
        return False
    flags = set(match.group(1).split())
    has_lzcnt = "abm" in flags or "lzcnt" in flags
    return _X86_64_V3_FLAGS.issubset(flags) and has_lzcnt


def _normalize_arch(machine: str) -> str:
    lower = machine.lower()
    if lower in ("x86_64", "amd64", "x64"):
        return "x64"
    if lower in ("aarch64", "arm64"):
        return "arm64"
    return lower


def select_asset(
    assets: list[dict],
    system: str | None = None,
    machine: str | None = None,
    is_musl: bool | None = None,
    prefer_v3: bool | None = None,
) -> dict | None:
    """Select the best matching Pumpkin binary asset for the target platform."""
    sys_name = (system or platform.system()).lower()
    arch = _normalize_arch(machine or platform.machine())
    if is_musl is None:
        is_musl = _is_musl_linux() if sys_name == "linux" else False
    if prefer_v3 is None:
        prefer_v3 = _supports_x86_64_v3() if (sys_name == "linux" and arch == "x64") else False

    candidates: list[str] = []
    if sys_name == "linux":
        if arch == "x64":
            if is_musl:
                candidates = ["pumpkin-X64-Linux-musl", "pumpkin-X64-Linux"]
            elif prefer_v3:
                candidates = ["pumpkin-X64-v3-Linux", "pumpkin-X64-Linux"]
            else:
                candidates = ["pumpkin-X64-Linux", "pumpkin-X64-v3-Linux"]
        elif arch == "arm64":
            if is_musl:
                candidates = ["pumpkin-ARM64-Linux-musl", "pumpkin-ARM64-Linux"]
            else:
                candidates = ["pumpkin-ARM64-Linux"]
    elif sys_name == "windows":
        if arch == "x64":
            candidates = ["pumpkin-X64-Windows.exe", "pumpkin-X64-v3-Windows.exe"]
        elif arch == "arm64":
            candidates = ["pumpkin-ARM64-Windows.exe"]
    elif sys_name == "darwin":
        if arch == "arm64":
            candidates = ["pumpkin-ARM64-macOS"]
        elif arch == "x64":
            candidates = ["pumpkin-X64-macOS", "pumpkin-ARM64-macOS"]

    by_name = {
        asset.get("name", ""): asset
        for asset in assets
        if isinstance(asset, dict) and asset.get("browser_download_url")
    }
    for name in candidates:
        if name in by_name:
            return by_name[name]
    return None


def find_checksum_asset(assets: list[dict]) -> dict | None:
    """Return the ``checksums.sha256`` asset dict if present in a release."""
    for asset in assets:
        if (
            isinstance(asset, dict)
            and asset.get("name") == "checksums.sha256"
            and asset.get("browser_download_url")
        ):
            return asset
    return None


def build_update_url(version: str = "latest") -> str:
    """Convert a Pumpkin channel or tag into a canonical HTTPS update URL."""
    ver = (version or "latest").strip()
    if ver.startswith("https://"):
        return ver
    if ver.lower() == "latest":
        return f"{PUMPKIN_RELEASES_WEB}/latest"
    return f"{PUMPKIN_RELEASES_WEB}/tag/{ver}"


def _extract_version_from_url(version_or_url: str) -> str:
    """Extract a channel or tag name from a stored Pumpkin update URL."""
    ver = (version_or_url or "latest").strip()
    if not ver or ver.rstrip("/") == f"{PUMPKIN_RELEASES_WEB}/latest":
        return "latest"
    tag_prefix = f"{PUMPKIN_RELEASES_WEB}/tag/"
    if ver.startswith(tag_prefix):
        return ver[len(tag_prefix) :].strip("/") or "latest"
    dl_prefix = f"{PUMPKIN_RELEASES_WEB}/download/"
    if ver.startswith(dl_prefix):
        remainder = ver[len(dl_prefix) :].split("/", 1)[0]
        return remainder or "latest"
    return ver


def get_releases(
    limit: int = 15,
    timeout: int = 10,
    system: str | None = None,
    machine: str | None = None,
) -> list[dict]:
    """Fetch available Pumpkin MC releases from GitHub Releases."""
    try:
        response = requests.get(
            PUMPKIN_RELEASES_API,
            params={"per_page": limit},
            headers=_REQUEST_HEADERS,
            timeout=timeout,
        )
        response.raise_for_status()
        raw_releases = response.json()
    except (TimeoutError, requests.exceptions.RequestException, ValueError) as exc:
        logger.warning("Failed to fetch Pumpkin releases from GitHub: %s", exc)
        return []

    releases: list[dict] = []
    for release in raw_releases:
        if not isinstance(release, dict) or release.get("draft"):
            continue
        assets = release.get("assets", [])
        asset = select_asset(assets, system=system, machine=machine)
        if not asset:
            continue
        checksum = find_checksum_asset(assets)
        tag = release.get("tag_name", "")
        releases.append(
            {
                "tag_name": tag,
                "name": release.get("name") or tag,
                "prerelease": bool(release.get("prerelease", False)),
                "published_at": release.get("published_at", ""),
                "asset_name": asset["name"],
                "download_url": asset["browser_download_url"],
                "checksum_url": checksum["browser_download_url"] if checksum else None,
            }
        )
    return releases


def get_release_download_info(
    version: str = "latest",
    timeout: int = 10,
    system: str | None = None,
    machine: str | None = None,
) -> dict | None:
    """Resolve download metadata for a Pumpkin channel, tag, or release URL."""
    raw = (version or "latest").strip()
    if raw.startswith(f"{PUMPKIN_RELEASES_WEB}/download/"):
        asset_name = raw.rsplit("/", 1)[-1]
        tag = _extract_version_from_url(raw)
        return {
            "tag_name": tag,
            "name": tag,
            "asset_name": asset_name,
            "download_url": raw,
            "checksum_url": f"{PUMPKIN_RELEASES_WEB}/download/{quote(tag, safe='')}/checksums.sha256",
        }

    resolved = _extract_version_from_url(raw)
    if resolved.lower() == "latest":
        endpoint = f"{PUMPKIN_RELEASES_API}/latest"
    else:
        endpoint = f"{PUMPKIN_RELEASES_API}/tags/{quote(resolved, safe='')}"

    try:
        response = requests.get(endpoint, headers=_REQUEST_HEADERS, timeout=timeout)
        response.raise_for_status()
        release = response.json()
    except (TimeoutError, requests.exceptions.RequestException, ValueError) as exc:
        logger.warning("Failed to resolve Pumpkin release '%s': %s", version, exc)
        return None

    assets = release.get("assets", [])
    asset = select_asset(assets, system=system, machine=machine)
    if not asset:
        logger.error(
            "No compatible Pumpkin binary found in release '%s' for %s/%s",
            release.get("tag_name", version),
            system or platform.system(),
            machine or platform.machine(),
        )
        return None

    checksum = find_checksum_asset(assets)
    tag = release.get("tag_name", resolved)
    return {
        "tag_name": tag,
        "name": release.get("name") or tag,
        "asset_name": asset["name"],
        "download_url": asset["browser_download_url"],
        "checksum_url": checksum["browser_download_url"] if checksum else None,
    }


def parse_checksum_file(content: str, asset_name: str) -> str | None:
    """Extract the SHA-256 hex digest for ``asset_name`` from ``checksums.sha256``."""
    for line in content.splitlines():
        parts = line.strip().split()
        if len(parts) < 2:
            continue
        digest, filename = parts[0], parts[-1].lstrip("*")
        if filename == asset_name and re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            return digest.lower()
    return None


def get_remote_sha256(
    version_or_url: str = "latest",
    timeout: int = 5,
    system: str | None = None,
    machine: str | None = None,
) -> str | None:
    """Fetch the expected SHA-256 checksum for a Pumpkin release binary."""
    info = get_release_download_info(
        version_or_url, timeout=timeout, system=system, machine=machine
    )
    if not info or not info.get("checksum_url"):
        return None
    try:
        response = requests.get(
            info["checksum_url"], headers=_REQUEST_HEADERS, timeout=timeout
        )
        if response.status_code != 200:
            return None
        return parse_checksum_file(response.text, info["asset_name"])
    except (TimeoutError, requests.exceptions.RequestException) as exc:
        logger.warning("Failed to fetch Pumpkin checksum file: %s", exc)
        return None
