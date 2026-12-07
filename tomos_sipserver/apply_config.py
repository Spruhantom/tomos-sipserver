"""Privileged, fixed-purpose configuration renderer and reload helper."""
from __future__ import annotations

import grp
import importlib.util
import os
import re
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

from .cisco import render_phone_xml, render_sccp_config
from .trunk_store import load_trunk
from .trunk import render_trunk_pjsip, render_trunk_transport

APP_DIR = Path(__file__).resolve().parent.parent
RENDERER_PATH = APP_DIR / "render-config.py"
if not RENDERER_PATH.is_file():
    RENDERER_PATH = APP_DIR / "scripts" / "render-config.py"
DB_PATH = Path("/var/lib/tomos-sipserver/extensions.db")
CONFIG_DIR = Path("/etc/asterisk")
SCCP_CONFIG_PATH = CONFIG_DIR / "tomos-sccp-devices.conf"
TFTP_DIR = Path("/var/lib/tftpboot")


def load_renderer():
    spec = importlib.util.spec_from_file_location("tomos_render_config", RENDERER_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError("Could not load TomOS configuration renderer")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def cli(command: str) -> None:
    result = subprocess.run(["/usr/sbin/asterisk", "-rx", command], capture_output=True, text=True, timeout=20)
    output = (result.stdout + result.stderr).strip()
    if result.returncode != 0 or any(marker in output.lower() for marker in ("unable to connect", "no such command", "failed to", "error parsing", "configuration error")):
        raise RuntimeError(f"Asterisk command failed ({command}): {output[-1000:]}")
    return output


def apply(reload_asterisk: bool = True) -> None:
    if os.geteuid() != 0:
        raise PermissionError("Configuration helper must run as root")
    with closing(sqlite3.connect(DB_PATH)) as connection:
        rows = connection.execute(
            "SELECT extension, password, webrtc_password FROM extensions WHERE enabled = 1 AND protocol = 'sip' ORDER BY extension"
        ).fetchall()
        cisco_rows = connection.execute(
            """SELECT d.mac, d.model, d.server_host, e.extension, e.display_name
               FROM cisco_devices d JOIN extensions e ON e.extension = d.extension
               WHERE e.enabled = 1 ORDER BY d.mac"""
        ).fetchall()
        try:
            settings_row = connection.execute(
                "SELECT country_code FROM setup_state WHERE id = 1"
            ).fetchone()
            country_code = str(settings_row[0]) if settings_row and settings_row[0] in {"GB", "INTL"} else "GB"
        except sqlite3.OperationalError:
            country_code = "GB"
    extensions = [(str(row[0]), str(row[1])) for row in rows]
    webrtc_extensions = [(str(row[0]), str(row[2])) for row in rows if row[2]]
    webrtc_numbers = [number for number, _ in webrtc_extensions]
    sccp_extensions = sorted({str(row[3]) for row in cisco_rows})
    cisco_configs = {
        str(mac): (
            render_sccp_config(
                mac=str(mac), model=str(model), extension=str(extension),
                display_name=str(display_name), server_host=str(server_host),
            ),
            render_phone_xml(mac=str(mac), model=str(model), server_host=str(server_host)),
        )
        for mac, model, server_host, extension, display_name in cisco_rows
    }
    renderer = load_renderer()
    aors_path = CONFIG_DIR / "tomos-aors.conf"
    paths = [CONFIG_DIR / "pjsip.conf", CONFIG_DIR / "extensions.conf", SCCP_CONFIG_PATH, aors_path]
    asterisk_gid = grp.getgrnam("asterisk").gr_gid
    previous = {path: path.read_bytes() if path.exists() else None for path in paths}
    previous_modes = {path: path.stat().st_mode & 0o777 if path.exists() else 0o640 for path in paths}

    TFTP_DIR.mkdir(parents=True, exist_ok=True, mode=0o755)
    os.chown(TFTP_DIR, 0, 0)
    os.chmod(TFTP_DIR, 0o755)
    previous_tftp = {
        path: (path.read_bytes(), path.stat().st_mode & 0o777)
        for path in TFTP_DIR.glob("SEP*.cnf.xml") if path.is_file()
    }
    try:
        pjsip_content = renderer.render_pjsip(extensions, webrtc_extensions)
        trunk = load_trunk()
        if trunk is not None and trunk.enabled:
            pjsip_content += render_trunk_transport(trunk) + render_trunk_pjsip(trunk)
        renderer.atomic_write(paths[0], pjsip_content)
        ai_extension = os.environ.get("TOMOS_AI_EXTENSION", "").strip()
        if not re.fullmatch(r"[0-9]{3,6}", ai_extension):
            ai_extension = None
        ai_audiosocket = (os.environ.get("TOMOS_AI_AUDIOSOCKET", "127.0.0.1:9092").strip()
                          or "127.0.0.1:9092")
        renderer.atomic_write(paths[1], renderer.render_dialplan(
            extensions, sccp_extensions, webrtc_numbers, country_code=country_code,
            ai_extension=ai_extension, ai_audiosocket=ai_audiosocket))
        renderer.atomic_write(paths[2], "".join(config for config, _ in cisco_configs.values()))
        renderer.atomic_write(paths[3], renderer.render_aors(extensions, webrtc_extensions))
        for path in paths:
            os.chown(path, 0, asterisk_gid)
            os.chmod(path, 0o640)
        # AOR sections used to live in this WebRTC-only file; it is no longer included.
        (CONFIG_DIR / "tomos-webrtc-aors.conf").unlink(missing_ok=True)

        wanted = {f"SEP{mac.upper()}.cnf.xml": xml for mac, (_, xml) in cisco_configs.items()}
        for path in TFTP_DIR.glob("SEP*.cnf.xml"):
            if path.is_file() and path.name not in wanted:
                path.unlink()
        for filename, content in wanted.items():
            target = TFTP_DIR / filename
            renderer.atomic_write(target, content)
            os.chown(target, 0, 0)
            os.chmod(target, 0o644)

        if reload_asterisk:
            cli("pjsip reload")
            cli("dialplan reload")
            cli("sccp reload")
            transports = cli("pjsip show transports")
            if trunk is not None and trunk.enabled:
                expected_transport = {"udp": "transport-udp", "tcp": "transport-tcp", "tls": "transport-tls"}[trunk.transport]
                if expected_transport not in transports:
                    raise RuntimeError(f"Expected PJSIP transport was not loaded: {expected_transport}")
    except Exception:
        for path in paths:
            old = previous[path]
            if old is None:
                path.unlink(missing_ok=True)
            else:
                renderer.atomic_write(path, old.decode("utf-8"))
                os.chown(path, 0, asterisk_gid)
                os.chmod(path, previous_modes[path])
        for path in TFTP_DIR.glob("SEP*.cnf.xml"):
            if path.is_file() and path not in previous_tftp:
                path.unlink()
        for path, (old, mode) in previous_tftp.items():
            renderer.atomic_write(path, old.decode("utf-8"))
            os.chown(path, 0, 0)
            os.chmod(path, mode)
        if reload_asterisk:
            try:
                cli("pjsip reload")
                cli("dialplan reload")
                cli("sccp reload")
            except Exception as rollback_error:
                raise RuntimeError("Configuration apply failed and Asterisk rollback reload also failed") from rollback_error
        raise


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-reload", action="store_true", help="Render config without contacting a running Asterisk service")
    args = parser.parse_args()
    try:
        apply(reload_asterisk=not args.no_reload)
    except Exception as error:
        print(f"TomOS config apply failed: {error}", file=sys.stderr)
        raise SystemExit(1)
