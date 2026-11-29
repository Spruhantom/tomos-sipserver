# TomOS SIP Server installation guide

This guide covers the supported installation path for TomOS SIP Server.

## Supported platform

- Debian 13 (only)
- A clean machine or virtual machine is strongly recommended
- Root privileges via `sudo`
- Internet access to download Debian packages and the pinned Asterisk/chan_sccp sources

The installer checks the operating system and exits unless it detects Debian 13. It builds Asterisk 22.12.0 LTS and the pinned AI3I/chan_sccp driver from source.

## Quick install

On a clean Debian 13 host, run this single command:

```bash
bash -e -o pipefail -c 'd=$(mktemp -d); trap "rm -rf \"$d\"" EXIT; curl -fsSL https://github.com/Spruhantom/tomos-sipserver/archive/refs/heads/main.tar.gz | tar -xz -C "$d" --strip-components=1; sudo "$d/install.sh"'
```

The command downloads the complete `main` branch archive rather than piping the small root-level wrapper directly into Bash. The wrapper needs the accompanying `installer/`, `scripts/`, `asterisk/`, `tomos_sipserver/`, `dashboard/`, `systemd/` and other project files, so the complete archive must be extracted before it runs.

The archive is extracted into a newly created temporary directory. The installer runs with root privileges, and the temporary directory is removed when the command exits.

## Review-first installation

If you want to inspect the code before installation, use a normal checkout:

```bash
git clone --depth 1 https://github.com/Spruhantom/tomos-sipserver.git
cd tomos-sipserver
less install.sh
less installer/install.sh
sudo ./install.sh
```

You can also inspect the [root installer wrapper](../install.sh) and the [main installer implementation](../installer/install.sh) on GitHub before running anything.

## Administrator account setup

The one-line command launches the installer interactively when run from a terminal. Before installing packages, it asks you to choose the dashboard administrator username (default: `admin`) and set a new administrator password.

- The password is entered without being displayed on screen.
- You must enter it twice to confirm it.
- It must be 12–128 characters and use only letters, numbers, dot, underscore, tilde or hyphen.
- On a first interactive install, a password is required; leaving it blank stops the installation.
- On an upgrade, the existing username is shown by default. Leave the new-password prompt blank to keep the existing password, or enter and confirm a replacement.
- If installation is deliberately run without an interactive terminal, a strong random password is generated instead. The credentials are saved in root-only files under `/root/`.

The administrator credentials are for the TomOS web dashboard; they are separate from the SIP extension passwords.

## What the installer does

The installer:

1. Verifies that the host is Debian 13 and that required project files are present.
2. Installs build dependencies.
3. Downloads Asterisk 22.12.0 LTS and verifies its SHA-256 checksum.
4. Builds and installs Asterisk with bundled PJProject.
5. Checks out the pinned AI3I/chan_sccp source revision and builds the driver against the installed Asterisk headers.
6. Backs up existing Asterisk configuration files before installing the TomOS base configuration.
7. Creates the service accounts, Python environment, API, dashboard and systemd units.
8. Creates initial SIP extensions 100 and 101 with random credentials.
9. Creates or preserves the dashboard administrator credentials and API token.
10. Enables the Asterisk, health-check and API services.

## Important deployment cautions

- **Use a clean Debian 13 host or VM.** Existing Asterisk configuration files are backed up, but the installer replaces active base configuration files. Do not run it over another live PBX without reviewing the migration and preparing a recovery plan.
- The installer compiles substantial software and can take time. Build parallelism can be controlled with `TOMOS_BUILD_JOBS` (a positive integer from 1 to 99).
- The dashboard and API bind to `127.0.0.1:8000` by default. They are not exposed directly to the LAN.
- Keep SIP, SCCP, RTP and administration traffic on a trusted LAN or VPN. Do not expose the PBX directly to the public internet or configure router port forwarding.
- The default UK dial plan does not enable external calls. SIP trunk configuration is separate.
- Calls to 999 and 112 are blocked in the default no-trunk profile. **Do not rely on this PBX for emergency calling.** Keep an independent way to contact emergency services.
- The installer creates a self-signed bootstrap certificate for Asterisk WSS. Browser calling requires a trusted certificate and real-device validation.
- Store generated credentials securely. Initial dashboard credentials, the API token and initial SIP credentials are written to root-only files under `/root/`.

## After installation

1. Review the installer output and confirm the Asterisk and TomOS services are active.
2. Read the generated dashboard administrator username and password from:
   - `/root/tomos-sip-dashboard-username.txt`
   - `/root/tomos-sip-dashboard-password.txt`
3. Read the initial SIP extension credentials from `/root/tomos-sip-credentials.txt`.
4. Access the dashboard locally at `http://127.0.0.1:8000/`, or use a properly secured HTTPS reverse proxy/VPN arrangement.
5. Complete the first-run checklist, verify extensions 100 and 101, and test an internal call.
6. Complete the [Debian 13 backup and restore drill](DEBIAN13-RECOVERY-DRILL.md) before relying on the system.

## Related documentation

- [Project README](../README.md)
- [Debian 13 recovery drill](DEBIAN13-RECOVERY-DRILL.md)
- [Browser WebRTC device testing](BROWSER-WEBRTC-DEVICE-TESTING.md)
- [Trunk and recovery notes](TRUNK-AND-RECOVERY.md)
