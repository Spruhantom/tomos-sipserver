# Debian 13 installation, backup and restore drill

This runbook defines a repeatable acceptance drill for a disposable Debian 13 VM.
It is a test plan, not evidence that a production restore has already been performed.

## Safety and scope

- Use a fresh, disposable Debian 13 VM with a console or hypervisor snapshot.
- Do not run the restore drill on a live PBX or a host carrying real calls.
- Do not expose SIP, SCCP, RTP, the dashboard or the API to the public internet.
- Keep external SIP trunk calling disabled. Do not enter carrier credentials.
- Use synthetic extensions and test credentials only.
- The backup archive contains credentials and call metadata and is not encrypted. Keep it root-only and store any off-host copy only on encrypted storage.
- Record VM image/version, repository commit, test date, command output and any deviations.

## 1. Prepare the VM

1. Provision a clean Debian 13 amd64 VM with at least 4 vCPU, 8 GiB RAM and 30 GiB free disk.
2. Update Debian and install the basic tools:

   ```sh
   sudo apt-get update
   sudo apt-get full-upgrade -y
   sudo apt-get install -y ca-certificates curl git openssh-client
   ```

3. Take a hypervisor snapshot named `before-tomos-install`.
4. Confirm the machine is not reachable from untrusted networks and has no real SIP trunk configured.

## 2. Install and record baseline

Run the documented installer from the exact commit under test. Prefer a checked-out commit over an unpinned moving branch for a recorded acceptance run:

```sh
git clone https://github.com/Spruhantom/tomos-sipserver.git
cd tomos-sipserver
git checkout <tested-commit>
sudo ./install.sh
```

Record:

```sh
git rev-parse HEAD
cat /etc/debian_version
sudo systemctl --no-pager --full status asterisk.service tomos-sipserver-api.service
sudo asterisk -rx 'core show version'
sudo asterisk -rx 'pjsip show endpoints'
sudo asterisk -rx 'dialplan show'
```

Acceptance:
- Installer completes without manual repair.
- Asterisk and the API are active.
- Extensions 100 and 101 exist with generated credentials.
- Trunk calling remains disabled; emergency numbers are not routed through a generic outbound pattern.
- Dashboard/API remain bound to localhost unless a separately reviewed trusted HTTPS proxy is deliberately configured.

## 3. Exercise a basic internal call

- Use two SIP softphones on the isolated test LAN, or the documented browser-phone two-device procedure.
- Register extensions 100 and 101.
- Place a call from 100 to 101, answer it, verify two-way audio, hang up, then call the reverse direction.
- Dial `*65` to verify the Asterisk echo test.
- Record registration state, call result and audio result separately. CI endpoint/dialplan checks are not a substitute for this media test.

## 4. Create and verify a backup

Create a backup and capture its path:

```sh
sudo /usr/local/sbin/tomos-sipserver-backup create
sudo find /var/backups/tomos-sipserver -maxdepth 1 -type f -printf '%M %u:%g %p %s bytes\\n'
```

Verify the selected archive:

```sh
sudo /usr/local/sbin/tomos-sipserver-backup verify /var/backups/tomos-sipserver/<archive-name>.tar.gz
```

Acceptance:
- Backup command exits zero and reports verification success.
- Archive and containing directory are accessible only to root.
- Manifest lists the expected available files, including `extensions.db` and any present Asterisk configuration/CDR database.
- Verification detects deliberate corruption or a changed checksum. Perform this only on a copied archive, never the sole backup.

## 5. Prove recovery on a disposable clone

1. Shut down the VM and clone it, or restore the `before-tomos-install` snapshot into a separate disposable VM.
2. Install the same tested repository commit on the clone.
3. Transfer the verified archive to the clone using a trusted method.
4. Confirm no real calls or external trunk are active.
5. Run the restore with explicit confirmation:

   ```sh
   sudo /usr/local/sbin/tomos-sipserver-backup restore /root/<archive-name>.tar.gz --yes
   ```

6. Record the command result, restored file list, service state and Asterisk validation output.
7. Re-run the checks from sections 2 and 3. Confirm extensions, configuration and CDR data are present and usable.

Acceptance:
- Restore exits zero and reports completion.
- Restored SQLite databases pass integrity checks.
- Asterisk and API return to their expected active/inactive states.
- Internal registration, calls and two-way media work.
- No trunk becomes enabled as a side effect.
- A fresh backup can be created and verified after restore.

## 6. Failure and rollback exercises

Run each exercise only on a disposable clone with a fresh snapshot and a known-good backup:

- Corrupt a copy of the archive and verify restore refuses it before stopping services.
- Use the unit-test failure injection for staging ENOSPC, rollback-snapshot ENOSPC and atomic-install write failure.
- Simulate a service stop/start failure and verify the rollback behaviour and error reporting.
- Confirm temporary staging/rollback work directories are removed after success and failure.
- Confirm a failed restore leaves the prior configuration intact where rollback is possible; if rollback itself fails, preserve the host for manual recovery rather than restarting services against uncertain files.

Do not simulate filesystem exhaustion by filling the real VM disk. Use controlled unit-test injection or a dedicated disposable loopback filesystem with a strict size limit.

## 7. Evidence and sign-off

Attach:
- Debian version, VM resources and tested Git commit.
- Installer, backup, verify and restore command outputs.
- Asterisk/API service status before and after restore.
- PJSIP endpoint and dialplan output.
- Test call registration, call setup and two-way audio results.
- Backup archive permissions and manifest summary.
- Failure-injection results and any rollback limitations.

Mark each item as passed, failed or not tested. Do not claim full Debian installation/restore acceptance from GitHub CI alone. A successful source build and PJSIP integration job does not test a complete clean-host install, real SIP device registration, RTP media, backup transfer or destructive restore.
