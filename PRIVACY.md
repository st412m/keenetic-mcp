# Privacy Policy

Last updated: 2026-12-21

keenetic-mcp collects no data for its author. It has no telemetry, no analytics and no account. It runs on your own router, and what it reads from the router goes only to the AI client you connect and to the destinations you set up yourself.

## What your AI client receives

Tool results go to the MCP client you connected, such as Claude or ChatGPT. They can include the names, MAC and IP addresses of devices in your network, their traffic and connection times, router logs, Wi-Fi networks nearby, your external IP address and the router configuration. `get_config` masks passwords and keys unless `include_secrets: true` is passed. What the client does with the results is governed by its own privacy policy.

The plain HTTP route (`GET /<MCP_SECRET>/tool/<name>`) gives the same results to whoever holds the secret from the URL. `MCP_HTTP_TOOLS=false` turns it off.

## What it sends over the network

- **Your router and mesh extenders:** the router's local management interface, and the extenders in your network when `get_extender_log` is called or when the installer checks the password you entered for them.
- **GitHub:** once a day the server asks `api.github.com` for the number of the latest release. The request carries the server version in the User-Agent, and GitHub sees your external IP address. `MCP_RELEASE_CHECK=false` turns it off. The installer downloads releases from `github.com` and packages from the Entware feed set up on your router. [GitHub's privacy statement](https://docs.github.com/en/site-policy/privacy-policies/github-general-privacy-statement) applies to those requests.
- **Notifications, only if you set them up:** the watcher sends router events to the URLs in your `watch_rules.json`, such as Home Assistant or Telegram. An event can contain a device name, an address or a login name. Without that file nothing is sent.
- **Backups, only if you set them up:** the router configuration, router logs and the server's own settings go to the rsync destination in your `.env`. The files hold secrets and are stored there unencrypted. With `BACKUP_RSYNC_KEY` set the transfer goes over SSH; without it rsync picks its own default.
- **`run_ping`:** pings the host you name.

## What it keeps on the router

- **Settings:** `.env` in the installation directory, with the URL secret and, if you entered it, the router password; the installer creates it readable only by the user that runs it, normally root. `watch_rules.json` if you made one.
- **After an update or removal:** the previous version stays in `/opt/keenetic-mcp.prev` after an update, and `--uninstall` moves `.env` and `watch_rules.json` to `/opt/keenetic-mcp-config-<date>/`. A copy installed under another name uses that name in these paths. Delete them by hand when you no longer need them.
- **Backups on the router,** when backups are on and no rsync destination is set: the router configuration, in the folder set by `BACKUP_PATH`.
- **Working files, in `/tmp` by default:** the server log, the watcher state (which can include device names and addresses) and files on their way to a backup. The router clears `/tmp` when it reboots; `MCP_WATCH_STATE` can put the state file elsewhere.
- **Messages in the router's system log:** start-up, backups, notifications, failed requests and the address of a client whose request was refused.

The server does not see your conversations and does not keep tool results. The one exception is the router log, which `dump_log` and a reboot through the plain HTTP route copy to your backup destination, if you set one.

## Contact

Questions about this policy: [GitHub issues](https://github.com/st412m/keenetic-mcp/issues).
