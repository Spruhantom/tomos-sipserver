# TomOS Home SIP Server

A self-hosted home telephone system for Debian 13, built around Asterisk with a browser-based administration dashboard.

## Current status

The Debian 13 Asterisk foundation passes CI; CI now also builds and integration-checks the initial Cisco SCCP driver. The installer builds Asterisk 22 LTS and the pinned AI3I/chan_sccp driver, while retaining PJSIP for ordinary SIP phones. The repository includes an authenticated FastAPI extension-management API, SQLite persistence, a privileged configuration-apply helper and systemd units. The dashboard provides extension management, live registration status, call history, vendor provisioning and an SIP.js browser phone for internal calls over WSS with DTLS-SRTP media. Extensions now have an explicit SIP/PJSIP or Cisco SCCP protocol; PJSIP endpoints and SCCP line/device configuration are generated separately. Existing Cisco assignments retain their previous dual-protocol behaviour during upgrade. Cisco SCCP inventory generates separate SEP profile families: the 7940/7960 family shares the legacy profile structure, while the 7970 uses the distinct 797x full-configuration structure from the pinned chan_sccp templates. The API exposes a model compatibility catalogue and explicitly reports firmware validation and physical handset testing as outstanding. Physical Cisco handset and firmware compatibility remain unverified. The browser phone now has a documented two-device validation procedure and a WSS/TLS endpoint preflight utility; automated CI passes, while real-device microphone, ICE and two-way-audio validation remains outstanding. Asterisk writes call-detail records to a separate local SQLite database; call audio is not recorded.

## Install (Debian 13 only)

**Quick install — one command** on a clean Debian 13 host:

```bash
curl -fsSL https://raw.githubusercontent.com/Spruhantom/tomos-sipserver/main/install.sh | sudo bashd=$(mktemp -d); trap "rm -rf \"$d\"" EXIT; curl -fsSL https://github.com/Spruhantom/tomos-sipserver/archive/refs/heads/main.tar.gz | tar -xz -C "$d" --strip-components=1; sudo "$d/install.sh"'
```

The root-level installer bootstraps the complete repository archive into a temporary directory, then runs the full installer. It also works from a normal Git checkout. The temporary source directory is removed when installation exits.

For a review-first installation, clone the repository and inspect the scripts before running them:

```bash
git clone --depth 1 https://github.com/Spruhantom/tomos-sipserver.git
cd tomos-sipserver
less install.sh
less installer/install.sh
sudo ./install.sh
```

Read the full [installation guide](docs/INSTALLATION.md) before deploying. Use a clean Debian 13 machine or VM; the installer requires root privileges and builds Asterisk from source.

The installer builds the pinned Asterisk 22.12.0 LTS source release because Debian 13 stable does not currently publish the Asterisk PBX package. It verifies the source archive against the SHA-256 digest published with the official Asterisk 22.12.0 GitHub release before compiling.

It then:
- Installs build dependencies and compiles Asterisk with bundled PJProject, then builds and installs the pinned AI3I/chan_sccp channel driver against those Asterisk headers.
- Creates the `asterisk` and unprivileged `tomos` service accounts.
- Backs up existing Asterisk configuration files before installing the TomOS base configuration.
- Creates extensions 100 and 101 with cryptographically random passwords.
- Stores initial SIP credentials in `/root/tomos-sip-credentials.txt` (mode 0600).
- Installs FastAPI and initializes the SQLite extension database at `/var/lib/tomos-sipserver/extensions.db` (mode 0600).
- Enables Asterisk CDR with the `cdr_sqlite3_custom` backend and stores call metadata in `/var/lib/tomos-sipserver/cdr/cdr.db`; no audio is recorded.
- Preserves existing extension 100/101 credentials when the installer is rerun.
- Generates an API bearer token in `/root/tomos-sip-api-token.txt` and stores the dashboard administrator username and password in `/root/tomos-sip-dashboard-username.txt` and `/root/tomos-sip-dashboard-password.txt` (mode 0600). On an interactive first install, the installer asks you to choose the administrator username, enter a new password and confirm it; password input is hidden and the password must be 12–128 characters. A password is required at this prompt. On upgrades, the existing username is retained by default and leaving the new-password prompt blank preserves the existing password. In non-interactive installs, a strong random password is generated.
- Serves the dashboard and API on `127.0.0.1:8000`; it is not exposed directly to the LAN.
- On a genuinely fresh database, opens a first-run dashboard checklist after the first administrator sign-in. It checks Asterisk status, shows the pre-created extensions, links directly to phone/extension creation, explains trusted-LAN security and can be completed or deferred until the next sign-in. Existing installations are marked as already configured during database migration and do not receive a surprise setup wizard.

- Selects the **United Kingdom (GB)** telephony country profile by default on new and upgraded databases. The first-run checklist lets an administrator choose **United Kingdom (GB)** or **International / manual**, and the administrator can change this later in Telephony country settings. Changing the profile regenerates and reloads the Asterisk dial plan transactionally. The UK profile recognises national numbers beginning 01–09 and international numbers beginning 00, and computes +44 / + international E.164 forms for diagnostics. It deliberately does **not** place external calls: those patterns are blocked until a SIP trunk is configured. Calls to 999 and 112 are also explicitly blocked in this no-trunk profile; do not rely on this PBX for emergency calling.
- Installs a narrowly-scoped sudo helper for validated PJSIP configuration generation and reload.
- Loads `chan_sccp.so`, disables the conflicting built-in `chan_skinny.so`, and installs the initial SCCP listener configuration in `/etc/asterisk/sccp.conf`.
- Enables the Asterisk, health-check and API systemd units.

**Important:** run the installer on a clean Debian 13 machine or VM. Existing Asterisk configuration files are backed up, but the installer replaces the active base configuration files and should not be run over another live PBX without reviewing the migration first.

The PBX listens on UDP 5060 for SIP, TCP 2000 for SCCP, and UDP 10000-20000 for RTP. Keep all voice traffic on a trusted home LAN or VPN. Do not configure router port forwarding or expose SIP/SCCP publicly. Cisco SCCP device/line configuration and model-specific SEP profile files are generated locally; a restricted TFTP service must still be configured separately on the trusted voice LAN. Extensions 100 and 101 can call one another. Dial `*65` for the Asterisk echo test.

## Extension management API

The dashboard is served at `http://127.0.0.1:8000/`. On the first install, sign in using the bootstrap administrator username and password saved in `/root/tomos-sip-dashboard-username.txt` and `/root/tomos-sip-dashboard-password.txt`. A first-run checklist then helps confirm Asterisk is online, add SIP/PJSIP or Cisco SCCP phones and review safe LAN/VPN access. You can finish the checklist or defer it until your next sign-in. Initial extension 100 and 101 SIP passwords are stored separately in `/root/tomos-sip-credentials.txt` (root-only). The password file records the installer bootstrap credential only; changing a password later in the dashboard does not update that file. On upgrades, explicitly entered installer credential changes are synchronised with the original bootstrap administrator account. The dashboard uses short-lived HttpOnly, SameSite=Strict session cookies plus a CSRF header for mutations; the browser never receives the API bearer token. Dashboard accounts are stored in SQLite using PBKDF2-HMAC-SHA256 password hashes. The dashboard includes an administrator-only account management panel for creating accounts, changing roles, enabling/disabling users, deleting accounts and resetting passwords. The API also keeps an append-only account audit trail, available to administrators at `GET /api/v1/audit`. All signed-in roles can change their own password; viewer accounts are shown a read-only interface. The installer credentials bootstrap the first administrator only; subsequent logins use the account database. Roles are `admin` (full access), `operator` (PBX and device operations) and `viewer` (read-only). The API remains localhost-only; never expose port 8000 directly to an untrusted network. For remote access, place it behind a trusted HTTPS reverse proxy and enable `TOMOS_COOKIE_SECURE=true` in `/etc/tomos-sipserver/api.env` before restarting the API.

- `GET /api/v1/users` — list dashboard accounts (administrators only; password hashes are never returned).
- `POST /api/v1/users` — create an `admin`, `operator` or `viewer` account with a password of at least 12 characters.
- `PATCH /api/v1/users/{id}` — change a user's role or enable/disable the account. The last active administrator cannot be demoted or disabled.
- `DELETE /api/v1/users/{id}` — delete an account. The last active administrator and the currently signed-in account are protected.
- `POST /api/v1/users/{id}/password` — reset a user's password (administrators only).
- `POST /api/v1/auth/password` — change the signed-in user's password after verifying the current password.
- `GET /api/v1/audit?limit=50&offset=0` — list newest account audit events (admins only), with an optional exact `action` filter. Records account creation, role changes, enable/disable, deletion, administrator password resets and self-service password changes. Passwords and password hashes are never written to audit events.
- `GET /api/v1/extensions` — list extensions with their `protocol` (`sip` or `sccp`) without exposing SIP passwords.
- `POST /api/v1/extensions` — create an extension. The `protocol` field defaults to `sip`; SIP creation returns a generated password once. Example SIP body: `{"extension":"120","display_name":"Office","protocol":"sip"}`. For a Cisco SCCP extension, use `{"extension":"130","display_name":"Reception","protocol":"sccp"}` and then register the Cisco handset using `POST /api/v1/devices/cisco`. SCCP extensions do not receive or expose SIP passwords.
- `PATCH /api/v1/extensions/{extension}` — update `display_name` or `enabled`.
- `POST /api/v1/extensions/{extension}/password` — rotate the SIP password and return it once.
- `POST /api/v1/extensions/{extension}/enable` and `/disable` — enable or disable registration.
- `DELETE /api/v1/extensions/{extension}` — delete an extension.
- `GET /api/v1/devices/cisco/models` — list supported model/profile families, the pinned upstream template source, firmware-validation requirement and hardware-test state. 7940/7960 use the shared legacy template family; 7970 uses the distinct 797x template family. This is software/profile support, not a claim of tested physical compatibility.
- `POST /api/v1/devices/cisco` — assign a Cisco SCCP handset to an existing enabled `sccp` extension and apply its chan_sccp device/line configuration. Initial model allowlist: 7940, 7960 and 7970. The response includes model-specific compatibility metadata. Create the SCCP extension first (for example extension `130`), then submit: `{"extension":"130","mac":"001122AABBCC","model":"7940","server_host":"192.168.1.10"}`. The root configuration helper generates `/etc/asterisk/tomos-sccp-devices.conf`, reloads chan_sccp, and writes `SEP<MAC>.cnf.xml` profiles under `/var/lib/tftpboot`. The XML contains the CallManager connection settings; the extension-to-line mapping is held in chan_sccp configuration. No SIP password is copied into the phone profile or managed SCCP file. TFTP serving must be configured separately on the trusted voice LAN; physical handset/firmware compatibility remains unverified.
- `GET /api/v1/devices/cisco` — list Cisco handset inventory with separate SCCP configuration, TFTP profile and hardware-test states. `sccp_config_status` is `generated` for enabled assignments, `tftp_profile_status` is `generated` (local profile generated; TFTP serving is a separate deployment step), and `hardware_test_status` remains `not_tested` until validated.
- `DELETE /api/v1/devices/cisco/{mac}` — remove a Cisco handset from inventory.
- `POST /api/v1/devices/yealink` — register a Yealink phone against an enabled extension. Supply `extension`, `mac`, `model` and `server_host`. The response displays a unique HTTP Basic provisioning password once.
- `GET /api/v1/devices/yealink` — list registered Yealink devices without provisioning secrets.
- `POST /api/v1/devices/yealink/{mac}/credentials` — rotate a device's provisioning password and immediately revoke its previous password. The replacement is returned once.
- `DELETE /api/v1/devices/yealink/{mac}` — revoke a phone's provisioning access.
- `POST /api/v1/devices/grandstream` — register a Grandstream GRP2601/2602/2603/2604 against an enabled extension and issue a one-time per-device HTTP Basic password.
- `GET /api/v1/devices/grandstream` — list registered Grandstream devices without provisioning secrets.
- `POST /api/v1/devices/grandstream/{mac}/credentials` — rotate the device provisioning password and immediately revoke the old one.
- `DELETE /api/v1/devices/grandstream/{mac}` — revoke a phone's provisioning access.
- `POST /api/v1/devices/polycom` — register a Polycom VVX SIP phone (initial allowlist: VVX150/250/300/310/350/410/450/500/501/600/601/1500) and issue a one-time per-device HTTP Basic password. Optional SIP port and UDP/TCP/TLS transport are configurable.
- `GET /api/v1/devices/polycom` — list Polycom devices without provisioning secrets.
- `POST /api/v1/devices/polycom/{mac}/credentials` — rotate a Polycom device provisioning password.
- `DELETE /api/v1/devices/polycom/{mac}` — revoke Polycom provisioning access.
- `GET /provisioning/polycom/{mac}.cfg` — serve a MAC-specific Polycom VVX XML profile over HTTPS using per-device Basic authentication.
- `GET /provisioning/grandstream/cfg{mac}.xml` — serve the Grandstream MAC-specific XML profile (lowercase MAC filename), authenticated with per-device Basic credentials over HTTPS. The XML uses Grandstream account aliases for SIP server, user ID, authentication ID/password and display name.
- `GET /provisioning/yealink/{MAC}.cfg` — serve the generated Yealink CFG file. The phone must authenticate with its per-device HTTP Basic credentials over HTTPS. Configure the phone with the provisioning directory URL (`https://HOST/provisioning/yealink/`); Yealink then requests its lowercase MAC-specific CFG filename. The generated file starts with the required `#!version:1.0.0.1` header. The initial supported model allowlist covers selected SIP-T30/T31/T33/T40/T41/T42/T43/T46/T48/T53/T54/T57/T58 models; unsupported models are rejected rather than silently receiving an unverified profile.
- `GET /api/v1/calls?limit=50&offset=0&start_date=YYYY-MM-DD&end_date=YYYY-MM-DD&number=100&disposition=ANSWERED` — read filtered call-detail records (maximum 100 per page). Date bounds are inclusive; number matches caller ID, source or destination.
- `GET /api/v1/calls/export.csv` — export matching call history as CSV (maximum 5,000 records per export). Spreadsheet formula-leading values are neutralised.

Each mutation regenerates PJSIP and dialplan configuration and requests an Asterisk reload. If configuration application fails, the API restores the previous database state and returns an error. The API runs as the unprivileged `tomos` user; a fixed-purpose root helper is allowed through one sudoers command only.

## Telephony country settings

- `GET /api/v1/settings/telephony` and `PUT /api/v1/settings/telephony` — read or change the administrator-controlled country dial-plan profile (`GB` or `INTL`). Profile changes regenerate Asterisk configuration and roll back the database setting if the reload fails.

## Browser phone (SIP.js and WebRTC)

The dashboard includes a browser softphone for enabled SIP/PJSIP extensions. Each SIP extension receives a separate random WebRTC authentication secret; the normal desk-phone SIP password is not reused. The authenticated WebRTC configuration endpoint returns that browser secret with `Cache-Control: no-store` and denies read-only viewer accounts.

The browser phone:
- Loads the pinned SIP.js 0.21.2 module and registers over secure WebSockets (WSS) to Asterisk at `wss://PBX-HOST:8089/ws`.
- Uses a dedicated `<extension>-web` PJSIP identity, so existing UDP desk phones keep their normal RTP/SIP profile.
- Uses WebRTC DTLS-SRTP, ICE, RTCP mux and audio-only media. Microphone permission is requested by the browser when a call is answered or placed.
- Rings alongside the regular SIP phone when another internal extension calls it. Browser-to-extension calls use the existing internal dialplan.
- Provides connect/register, incoming-call answer/decline, outgoing internal extension dialling, mute and hang-up controls.
- Administrators can assign one enabled SIP extension to each dashboard account in User Management. An extension can be assigned to only one user. On sign-in, TomOS automatically retrieves that user's dedicated WebRTC identity and registers the browser phone; no SIP username or password needs to be entered. Assignments can be cleared or changed by an administrator.

### TLS and network requirements

Browser calling requires the dashboard itself to be opened over HTTPS and the Asterisk WSS certificate to be trusted by the browser. The installer creates a short-lived self-signed bootstrap certificate at `/etc/asterisk/keys/asterisk.crt` and `/etc/asterisk/keys/asterisk.key`; this allows the TLS listener to start, but browsers will reject it until it is replaced with a certificate issued for the PBX hostname by a trusted certificate authority. Install the certificate and private key at those paths, set ownership to `root:asterisk` (certificate mode 0644, key mode 0640), then restart Asterisk.

The default browser signalling URL is `wss://<dashboard-host>:8089/ws`. If the PBX signalling hostname differs from the dashboard hostname, set `TOMOS_SIP_DOMAIN` and `TOMOS_WSS_URL` in `/etc/tomos-sipserver/api.env`, then restart `tomos-sipserver-api.service`. `TOMOS_WSS_URL` must end in `/ws` and use `wss://`.

Allow the WSS TCP port 8089 and the configured RTP UDP range (default 10000-20000) only on the trusted voice LAN or VPN. Keep the existing SIP UDP 5060 and SCCP TCP 2000 restrictions. Do not expose the PBX directly to the public internet or add router port forwarding. Remote browser calling requires a properly configured VPN/reverse-proxy and media path; HTTPS for the dashboard alone does not make RTP reachable.

Calls currently support internal extensions only. No SIP trunk or external telephone service is provisioned, and emergency calling is not provided by this browser feature. Physical browser-to-phone two-way audio still needs end-to-end testing on the target network and browsers.

## Technology

| Layer | Technology |
|---|---|
| OS | Debian 13 |
| PBX engine | Asterisk 22 LTS (source build) |
| SIP | PJSIP |
| API | Python / FastAPI |
| Database | SQLite |
| Web dashboard | HTML / CSS / JavaScript |
| Browser calling | SIP.js, WebRTC, WSS and DTLS-SRTP |
| Service supervision | systemd |

## Security defaults

- No public SIP, AMI, ARI, TFTP or admin-panel exposure by default.
- Unique extension passwords; no default SIP passwords.
- The API requires a per-installation bearer token and listens only on loopback. Dashboard sessions use HttpOnly/SameSite cookies and CSRF validation; the browser does not store the API token. Dashboard login is rate-limited to five failed attempts per client address in a rolling five-minute window; a successful login clears that address's failure counter.
- SIP passwords are not returned by list or update operations; they are returned only at creation/reset.
- Keep administration on the LAN/VPN and use HTTPS with a trusted reverse proxy for dashboard and phone provisioning access; enable secure cookies when TLS is configured. Configure the reverse proxy to forward the `/provisioning/` path to the API and set `X-Forwarded-Proto: https`.
- Never expose AMI/ARI directly to browsers or untrusted networks.
- Call audio recording is disabled; only CDR metadata (caller ID, extension numbers, timestamps, durations and outcomes) is stored. Set an appropriate retention period before production use.
- A private PBX does not guarantee emergency calling; verify provider emergency-call support and keep an independent means of calling emergency services.

## Development roadmap

1. **Foundation (passed CI):** Debian 13 source-build installer, Asterisk, PJSIP, internal extensions, systemd and CI.
2. **Extension API (current):** authenticated FastAPI CRUD, SQLite persistence, password rotation, enable/disable and configuration rollback.
3. **Dashboard:** responsive authenticated web UI with SIP/PJSIP and Cisco SCCP extension creation, Cisco model/MAC/host assignment, extension enable/disable/delete, SIP password reset, vendor SIP provisioning, registration status, call history and CSV export. Multi-user account management includes administrator, operator and read-only roles, PBKDF2 password hashes, account enable/disable, password resets, self-service password changes, last-admin safeguards and an administrator audit panel.
4. **Vendor provisioning (in progress):** Yealink, Grandstream and Polycom MAC-specific provisioning workflows are implemented with per-device credentials. Cisco SCCP driver, device inventory, chan_sccp device/line sections and model-specific `SEP<MAC>.cnf.xml` profile families are integrated. The 7940/7960 and 7970 renderers are checked separately in CI. Configure a restricted TFTP service on the voice LAN and verify the exact handset firmware and physical devices before claiming hardware compatibility.
5. **Browser phone (implemented; physical validation outstanding):** SIP.js registration over WSS, dedicated per-extension WebRTC identities, DTLS-SRTP, incoming/outgoing internal calls, mute and hang-up controls. The WSS preflight helper is compiled in CI and the Debian 13/Asterisk integration job passes. Complete the [two-device validation guide](docs/BROWSER-WEBRTC-DEVICE-TESTING.md) on the deployed PBX before claiming browser/device audio compatibility.
6. Home features: voicemail, call history, groups, forwarding, DND, backups and restore.
7. Hardening/release: security review, hardware compatibility matrix and upgrade testing.

## Tests

GitHub Actions runs Python renderer and API tests, Bash syntax/ShellCheck checks, builds the pinned AI3I/chan_sccp driver against Asterisk 22, and runs a Debian 13 integration job that starts Asterisk, verifies PJSIP endpoints and dialplan, confirms `chan_sccp.so` loads and exposes `sccp show devices`, checks the SQLite CDR backend records a generated answered call, and verifies that record through the authenticated call-history API. The browser WSS preflight helper is also compiled in CI. The current Debian 13/Asterisk integration run passes, but CI does not prove browser SIP registration, ICE reachability, microphone permissions or two-way audio on physical devices. Follow the [browser WebRTC device-testing guide](docs/BROWSER-WEBRTC-DEVICE-TESTING.md) for the required real-device checks.

