"""Installer for Pumpkin MC servers."""

import logging
import os
import uuid
from pathlib import Path

from app.classes.helpers.file_helpers import FileHelpers
from app.classes.helpers.helpers import Helpers
from app.classes.servers import pumpkin as pumpkin_server

logger = logging.getLogger(__name__)


class PumpkinInstaller:
    """Downloads and prepares the Pumpkin MC standalone binary."""

    def __init__(
        self, helper: Helpers, file_helper: FileHelpers, websocket_manager
    ) -> None:
        self.helper = helper
        self.file_helper = file_helper
        self.websocket_manager = websocket_manager

    def install(
        self,
        server_path: str | Path,
        server_id: uuid.UUID,
        version: str = "latest",
        executable_name: str | None = None,
        download_url: str | None = None,
    ) -> bool:
        """Download the Pumpkin binary into ``server_path`` and mark it executable.

        Downloads into a temporary file first and atomically replaces the target
        executable so failed updates do not overwrite a working binary.
        """
        target_dir = Path(server_path)
        self.helper.ensure_dir_exists(target_dir)

        exe_name = executable_name or pumpkin_server.get_executable_name(
            self.helper.is_os_windows()
        )
        resolved_url = download_url
        if not resolved_url:
            info = pumpkin_server.get_release_download_info(version)
            if not info:
                logger.error(
                    "Unable to resolve Pumpkin MC download URL for version '%s' (server %s)",
                    version,
                    server_id,
                )
                return False
            resolved_url = info["download_url"]

        temp_name = f".{exe_name}.download"
        temp_path = target_dir / temp_name
        final_path = target_dir / exe_name

        logger.info(
            "Downloading Pumpkin MC binary for server %s from %s",
            server_id,
            resolved_url,
        )
        downloaded = self.file_helper.ssl_get_file(
            resolved_url, str(target_dir), temp_name
        )
        if not downloaded or not temp_path.exists():
            logger.error(
                "Failed to download Pumpkin MC binary for server %s from %s",
                server_id,
                resolved_url,
            )
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    pass
            return False

        try:
            if not self.helper.is_os_windows():
                os.chmod(temp_path, 0o0744)
            os.replace(temp_path, final_path)
        except OSError as exc:
            logger.exception(
                "Failed to finalize Pumpkin MC binary at %s: %s", final_path, exc
            )
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    pass
            return False

        return True
