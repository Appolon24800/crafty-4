"""Tests for Pumpkin MC server support."""

import json
import os
import stat
import uuid
from unittest.mock import MagicMock, patch

import jsonschema

from app.classes.installers.pumpkin import PumpkinInstaller
from app.classes.remote_stats.ping import resolve_ping_mode
from app.classes.servers import pumpkin
from app.classes.shared.stats_helpers import StatsConverter
from app.classes.shared.update_mgr import UpdateManager
from app.classes.web.routes.api.servers.index import new_server_schema


SAMPLE_ASSETS = [
    {
        "name": "checksums.sha256",
        "browser_download_url": "https://example.com/checksums.sha256",
    },
    {
        "name": "pumpkin-X64-Linux",
        "browser_download_url": "https://example.com/pumpkin-X64-Linux",
    },
    {
        "name": "pumpkin-X64-v3-Linux",
        "browser_download_url": "https://example.com/pumpkin-X64-v3-Linux",
    },
    {
        "name": "pumpkin-X64-Linux-musl",
        "browser_download_url": "https://example.com/pumpkin-X64-Linux-musl",
    },
    {
        "name": "pumpkin-ARM64-Linux",
        "browser_download_url": "https://example.com/pumpkin-ARM64-Linux",
    },
    {
        "name": "pumpkin-ARM64-macOS",
        "browser_download_url": "https://example.com/pumpkin-ARM64-macOS",
    },
    {
        "name": "pumpkin-X64-Windows.exe",
        "browser_download_url": "https://example.com/pumpkin-X64-Windows.exe",
    },
    {
        "name": "pumpkin-ARM64-Windows.exe",
        "browser_download_url": "https://example.com/pumpkin-ARM64-Windows.exe",
    },
]


def test_parse_address_port():
    assert pumpkin.parse_address_port("0.0.0.0:25565", 25500) == 25565
    assert pumpkin.parse_address_port("[::]:25570", 25565) == 25570
    assert pumpkin.parse_address_port("invalid", 25565) == 25565
    assert pumpkin.parse_address_port("0.0.0.0:99999", 25565) == 25565


def test_config_port_reading(tmp_path):
    (tmp_path / "pumpkin.toml").write_text(
        '[networking.java]\nenabled = true\naddress = "0.0.0.0:25577"\n\n'
        '[networking.bedrock]\nenabled = true\n'
        '[networking.bedrock.nethernet]\naddress = "0.0.0.0:19140"\n',
        encoding="utf-8",
    )
    assert pumpkin.get_java_port(tmp_path) == 25577
    assert pumpkin.get_bedrock_port(tmp_path) == 19140
    assert pumpkin.get_game_port(tmp_path) == 25577


def test_config_game_port_bedrock_only(tmp_path):
    (tmp_path / "pumpkin.toml").write_text(
        '[networking.java]\nenabled = false\naddress = "0.0.0.0:25565"\n\n'
        '[networking.bedrock]\nenabled = true\n'
        '[networking.bedrock.nethernet]\naddress = "0.0.0.0:19199"\n',
        encoding="utf-8",
    )
    assert pumpkin.get_game_port(tmp_path, 25565) == 19199


def test_write_initial_config_does_not_overwrite(tmp_path):
    cfg_path = pumpkin.write_initial_config(tmp_path, java_port=25580)
    assert cfg_path.exists()
    parsed = pumpkin.read_config(tmp_path)
    assert parsed["networking"]["java"]["address"] == "0.0.0.0:25580"
    assert parsed["commands"]["use_tty"] is False

    # Calling again must preserve existing file
    pumpkin.write_initial_config(tmp_path, java_port=25599)
    assert pumpkin.get_java_port(tmp_path) == 25580


def test_get_banned_players_prefers_data_dir(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    expected = [
        {
            "uuid": "00000000-0000-0000-0000-000000000001",
            "name": "Griefer",
            "source": "Server",
            "reason": "Griefing",
            "created": "2026-12-13 12:00:00 +0000",
        }
    ]
    (data_dir / "banned-players.json").write_text(
        json.dumps(expected), encoding="utf-8"
    )
    assert pumpkin.get_banned_players(tmp_path) == expected


def test_get_banned_players_missing_returns_empty_list(tmp_path):
    assert pumpkin.get_banned_players(tmp_path) == []


def test_select_asset_platforms():
    assert (
        pumpkin.select_asset(
            SAMPLE_ASSETS,
            system="Linux",
            machine="x86_64",
            is_musl=False,
            prefer_v3=True,
        )["name"]
        == "pumpkin-X64-v3-Linux"
    )
    assert (
        pumpkin.select_asset(
            SAMPLE_ASSETS,
            system="Linux",
            machine="x86_64",
            is_musl=False,
            prefer_v3=False,
        )["name"]
        == "pumpkin-X64-Linux"
    )
    assert (
        pumpkin.select_asset(
            SAMPLE_ASSETS,
            system="Linux",
            machine="x86_64",
            is_musl=True,
            prefer_v3=True,
        )["name"]
        == "pumpkin-X64-Linux-musl"
    )
    assert (
        pumpkin.select_asset(
            SAMPLE_ASSETS, system="Linux", machine="aarch64", is_musl=False
        )["name"]
        == "pumpkin-ARM64-Linux"
    )
    assert (
        pumpkin.select_asset(SAMPLE_ASSETS, system="Windows", machine="AMD64")["name"]
        == "pumpkin-X64-Windows.exe"
    )
    assert (
        pumpkin.select_asset(SAMPLE_ASSETS, system="Darwin", machine="arm64")["name"]
        == "pumpkin-ARM64-macOS"
    )


def test_build_and_extract_update_url():
    assert (
        pumpkin.build_update_url("latest")
        == "https://github.com/Pumpkin-MC/Pumpkin/releases/latest"
    )
    assert (
        pumpkin.build_update_url("nightly")
        == "https://github.com/Pumpkin-MC/Pumpkin/releases/tag/nightly"
    )
    assert (
        pumpkin.build_update_url("0.3.0+26.4-26.70")
        == "https://github.com/Pumpkin-MC/Pumpkin/releases/tag/0.3.0+26.4-26.70"
    )


def test_parse_checksum_file():
    digest = "a" * 64
    content = (
        f"{'b' * 64}  pumpkin-ARM64-Linux\n"
        f"{digest} *pumpkin-X64-Linux\n"
    )
    assert pumpkin.parse_checksum_file(content, "pumpkin-X64-Linux") == digest
    assert pumpkin.parse_checksum_file(content, "missing") is None


def test_installer_atomic_replace_and_failure_preservation(tmp_path):
    existing = tmp_path / "pumpkin"
    existing.write_bytes(b"old-binary")

    helper = MagicMock()
    helper.is_os_windows.return_value = False
    helper.ensure_dir_exists.side_effect = lambda p: os.makedirs(p, exist_ok=True)

    file_helper = MagicMock()

    def fake_download(_url, dest_dir, filename):
        (tmp_path / filename).write_bytes(b"new-binary")
        return True

    file_helper.ssl_get_file.side_effect = fake_download

    installer = PumpkinInstaller(helper, file_helper, MagicMock())
    ok = installer.install(
        tmp_path,
        uuid.uuid4(),
        download_url="https://example.com/pumpkin-X64-Linux",
    )
    assert ok is True
    assert existing.read_bytes() == b"new-binary"
    assert os.stat(existing).st_mode & stat.S_IXUSR

    # Failed download must not clobber the existing binary
    file_helper.ssl_get_file.side_effect = lambda *_args: False
    ok_fail = installer.install(
        tmp_path,
        uuid.uuid4(),
        download_url="https://example.com/pumpkin-X64-Linux",
    )
    assert ok_fail is False
    assert existing.read_bytes() == b"new-binary"


def test_update_manager_pumpkin_checksum_check(tmp_path):
    exe = tmp_path / "pumpkin"
    exe.write_bytes(b"binary-content")

    helper = MagicMock()
    helper.crypto_helper.calculate_file_hash_sha256.return_value = "a" * 64
    mgr = UpdateManager(MagicMock(), helper, MagicMock())

    settings = {
        "type": "pumpkin",
        "update_watcher": True,
        "path": str(tmp_path),
        "executable": "pumpkin",
        "executable_update_url": "https://github.com/Pumpkin-MC/Pumpkin/releases/latest",
    }

    with patch.object(pumpkin, "get_remote_sha256", return_value="a" * 64):
        mgr.check_server_version(settings)
        assert mgr.update_available is False

    with patch.object(pumpkin, "get_remote_sha256", return_value="b" * 64):
        mgr.check_server_version(settings)
        assert mgr.update_available is True


def test_api_schema_accepts_pumpkin_download_and_import():
    download_payload = {
        "name": "My Pumpkin Server",
        "roles": [],
        "monitoring_type": "pumpkin",
        "pumpkin_monitoring_data": {"host": "127.0.0.1", "port": 25565},
        "create_type": "pumpkin",
        "pumpkin_create_data": {
            "create_type": "download_exe",
            "download_exe_create_data": {"version": "latest"},
        },
    }
    jsonschema.validate(instance=download_payload, schema=new_server_schema)

    import_payload = {
        "name": "Imported Pumpkin",
        "roles": [],
        "monitoring_type": "pumpkin",
        "pumpkin_monitoring_data": {"host": "127.0.0.1", "port": 25565},
        "create_type": "pumpkin",
        "pumpkin_create_data": {
            "create_type": "import_server",
            "import_server_create_data": {
                "archive_name": "server.zip",
                "archive_internal_path": "",
                "executable": "pumpkin",
            },
        },
    }
    jsonschema.validate(instance=import_payload, schema=new_server_schema)


def test_ping_mode_and_metrics_for_pumpkin():
    assert resolve_ping_mode("pumpkin", "auto") == "java"
    assert resolve_ping_mode("pumpkin", "nethernet") == "nethernet"

    series = StatsConverter.prepare_chart_datasets(
        [{"created": None, "online": 3, "mem_percent": 10.0, "mem": 1024, "cpu": 5.0}],
        server_type="pumpkin",
    )
    assert series["players"] == [3]
