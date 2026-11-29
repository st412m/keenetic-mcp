# Installation

What the installer does, its options, a second copy next to the first, and installation by hand with git.

The short version is in the [README](../README.md#installation): install Entware, log in over SSH, run one command.

## The command

    opkg update && opkg install curl && curl -fsSL -o /tmp/km-install.sh https://raw.githubusercontent.com/st412m/keenetic-mcp/main/install.sh && sh /tmp/km-install.sh

The script is downloaded first and run second, not piped into `sh`: its questions need the terminal.

`/tmp` is cleared on reboot. If `/tmp/km-install.sh` is gone, download it again with the `curl` part of the command. `--uninstall`, `--show-url` and `--publish` need no download: they run the copy installed with the server, `/opt/keenetic-mcp/install.sh`.

## What the installer does

A new installation:

1. Checks that Entware is installed (`/opt/bin/opkg`).
2. Installs `python3` with `opkg` if it is missing. Nothing else is installed.
3. Downloads the latest release from GitHub and unpacks it into `/opt/keenetic-mcp.new`.
4. Checks the router's local RCI (`http://127.0.0.1:79`). It answers without a password, so the admin password is not asked. If it does not answer, the installer asks for the router's LAN address and admin password and checks the login.
5. If mesh extenders are found, asks for the admin password so that `get_extender_log` can read their logs. Enter skips it.
6. If port 9584 is taken, offers the next free one.
7. Writes `.env` (mode 600): router address, a random `MCP_SECRET`, port, KeenDNS name, path of the init script, watcher state file. Everything else keeps its default; `.env.example` lists every setting.
8. Moves the release to `/opt/keenetic-mcp`, writes the init script `/opt/etc/init.d/S99keenetic-mcp` and starts the server.
9. Waits up to 10 s for the server to answer. If it does not, prints the end of its log (`/tmp/keenetic-mcp.log`) and stops; nothing is rolled back.
10. If KeenDNS is set up on the router, offers to publish the server as `https://keenetic-mcp.<KeenDNS name>`, saves the router configuration and checks the result. A mapping with that name that points elsewhere is shown and only replaced if you agree.
11. Prints the version, the LAN address, the internet address if published, and where `.env` is.

The secret is printed at the end of an installation and by `--show-url`, nowhere else.

Nothing is written to the USB drive except the installation in `/opt`; downloads and temporary files go to `/tmp`.

## Updating

Run the same command. The installer compares the installed version with the release:

- Same version: `Already up to date`, nothing changes.
- Newer version: `.env` and `watch_rules.json` are copied into the new release, the server is stopped, `/opt/keenetic-mcp` becomes `/opt/keenetic-mcp.prev` (the previous `.prev` is deleted), the new release takes its place, the init script is rewritten and the server is started. `.env` is not rewritten.

If the server does not answer after an update, the installer prints the rollback command and does not run it:

    /opt/etc/init.d/S99keenetic-mcp stop; mv /opt/keenetic-mcp /opt/keenetic-mcp.failed; mv /opt/keenetic-mcp.prev /opt/keenetic-mcp; /opt/etc/init.d/S99keenetic-mcp start

## Options

| Option | Effect |
|---|---|
| `--version vX.Y.Z` | Install or update to that release instead of the latest. Releases older than v2.10.0 have no installer and are refused |
| `--from-dir PATH` | Take the files from a local directory instead of GitHub. `.git`, `.env`, `__pycache__`, `CLAUDE.md`, `.claude`, `.ruff_cache`, `.pytest_cache` and `.venv` are not copied. An update from a directory always runs, even when the version is the same. A directory whose `install.sh` or `init.d/S99keenetic-mcp` has Windows (CRLF) line endings is refused |
| `--yes` | Take the default answer to every question. Confirms `--uninstall`. Cannot answer the admin password question |
| `--show-url` | Print the LAN address and the internet address, with the secret |
| `--publish` | Publish the server via KeenDNS, the same step as at the end of an installation |
| `--uninstall` | Remove the server; see below |

`--version`, `--from-dir` and `--yes` go with the install command: `sh /tmp/km-install.sh --version v2.10.0`. The other three use the installed copy: `sh /opt/keenetic-mcp/install.sh --show-url`.

`KM_DEBUG=1` in front of the command shows Python tracebacks instead of one-line errors.

## Uninstall

    sh /opt/keenetic-mcp/install.sh --uninstall

After a confirmation it removes the KeenDNS mapping if it points at this server (it asks first), stops the server, deletes the init script, moves `.env` and `watch_rules.json` to `/opt/keenetic-mcp-config-<YYYYMMDD-HHMM>/` and deletes `/opt/keenetic-mcp` and `/opt/keenetic-mcp.prev`. Python and curl stay installed.

## A second copy

`KM_NAME` and `KM_PORT` select another copy: directory `/opt/<KM_NAME>`, init script `/opt/etc/init.d/S99<KM_NAME>`, KeenDNS name `<KM_NAME>`, its own log, pid-file and watcher state in `/tmp`.

    KM_NAME=keenetic-mcp-dev KM_PORT=9585 sh /tmp/km-install.sh

Every other option works the same with `KM_NAME` set, for example `KM_NAME=keenetic-mcp-dev sh /opt/keenetic-mcp-dev/install.sh --uninstall`.

## Your own reverse proxy

Without KeenDNS, point any reverse proxy with HTTPS at `http://<router LAN address>:9584` and connect claude.ai to its address with `/<MCP_SECRET>` appended.

## Installation by hand, with git

    opkg update
    opkg install python3 git git-http curl
    cd /opt
    git clone https://github.com/st412m/keenetic-mcp.git
    cd keenetic-mcp
    cp .env.example .env
    vi .env
    cp init.d/S99keenetic-mcp /opt/etc/init.d/
    chmod +x /opt/etc/init.d/S99keenetic-mcp
    /opt/etc/init.d/S99keenetic-mcp start

In `.env`, set at least `MCP_SECRET` to a long random string. Check that it runs:

    /opt/etc/init.d/S99keenetic-mcp status
    curl http://localhost:9584/YOUR_MCP_SECRET

To publish it, in the Keenetic web interface go to Network Rules → Domain name → Web application access and add: name `keenetic-mcp`, open access, this Keenetic device, HTTP, TCP port 9584.

Update:

    cd /opt/keenetic-mcp
    git pull --ff-only
    /opt/etc/init.d/S99keenetic-mcp restart

The installed init script is not updated by `git pull`. After a release that changes `init.d/S99keenetic-mcp`, copy it again.

The installer refuses to touch a directory that contains `.git`.

## Switching from git

1. Save the two files that hold your settings:

       cp /opt/keenetic-mcp/.env /opt/keenetic-mcp/watch_rules.json /tmp/

   (`watch_rules.json` only if you have one.)
2. Move the git checkout aside:

       /opt/etc/init.d/S99keenetic-mcp stop
       mv /opt/keenetic-mcp /opt/keenetic-mcp.git-old

3. Run the installer command.
4. Put the two files back and restart:

       cp /tmp/.env /tmp/watch_rules.json /opt/keenetic-mcp/
       /opt/etc/init.d/S99keenetic-mcp restart

The installer's `.env` is replaced by yours in step 4, so its `MCP_SECRET` is gone and your existing connector URL keeps working. Delete `/opt/keenetic-mcp.git-old` once everything works.
