# Internals

How the server is put together, and the traps specific to this codebase.

## Module layout

The server is a set of flat modules in the repository root. It is not a Python package: `init.d` runs `python server.py` directly, so the script's directory is on `sys.path` and plain imports resolve.

| Module | Contents |
|---|---|
| `core.py` | `.env` loading, router authentication, the RCI client, and all mutable state (session cookie, the "no login needed" flag, protected-object sets) |
| `backup.py` | The config-backup scheduler and rsync, plus the backup of the server's own unversioned files |
| `helpers.py` | running-config parsing, secret masking, log formatting, `_save_config` |
| `tools_network.py` | Read tools for clients, WiFi, interfaces, logs, VPN, DNS proxy, mesh |
| `tools_system.py` | System info, client management, ping, media/opkg, reboot, schedules |
| `tools_config.py` | running-config readers and the write tools, with the protection guards |
| `registry.py` | The tool table and dispatcher |
| `toolmeta.py` | `meta()`: the tool title and MCP annotations. Must stay free of imports — `registry.py` and `watcher.py` both import it |
| `http_tools.py` | The plain-HTTP access policy and query-string argument coercion, kept out of the registry and the tool modules |
| `watcher.py` | The event watcher: rule loading, log and RCI polling, deduplication, templating and the outbound call |
| `server.py` | The HTTP / MCP transport and entry point |
| `install.sh` | Installer bootstrap, POSIX `sh` for busybox ash: checks Entware, installs `python3`, stages a release (or `--from-dir`) in `/opt/<name>.new` and starts `installer.py` from it |
| `installer.py` | Install, update, uninstall, `--show-url`, `--publish`. Uses `core` for RCI and `tools_config.keendns_entry()` for the KeenDNS mapping, so its request body is the one `set_keendns_mapping` writes |
| `init.d/S99keenetic-mcp` | Entware init script. `NAME` and `PORT` at the top are the only per-copy lines; the installer rewrites them |
| `tools/scan_repo_secrets.py` | Repository secret scan, run by the `scan.yml` GitHub Actions workflow |
| `tests/` | `unittest` tests for the tool annotations, the MCP transport (including the request body limit, on a real socket on `127.0.0.1`), router login, the log window, the watcher, the Entware state and release check, and the installer, run by the `tests.yml` workflow, which also runs `shellcheck` and `sh -n` on the two shell scripts. The tests need no router and no network: `python -m unittest discover -s tests -v` |

`install.sh` is always taken from `main`, `installer.py` from the release being installed. The interface between them is fixed: `--mode install|update|uninstall|show-url|publish`, `--target`, `--staged`, `--name`, `--port`, `--yes`, `--local`. `tests/` and `.github/` are `export-ignore` and are not in release archives.

## Adding a tool

A tool is a function in the relevant `tools_*` module, registered in `registry.py`.

`watcher.py` is the exception: it registers its own tools instead of appearing in `registry.py`, so a change to the watcher touches neither the registry nor the tool modules.

Every tool entry carries `**meta(title, read_only=..., destructive=..., idempotent=..., open_world=...)` from `toolmeta.py`, with all four hints given explicitly. The rules for choosing them are in [tools.md](tools.md#tool-annotations).

A tool that changes state must also be added to `MUTATING_TOOLS` in `http_tools.py`. A tool absent from that set is served over the plain-HTTP route as read-only. The set is written out by hand, not derived from the annotations.

`tests/test_annotations.py` checks both: every tool has a title and four boolean hints matching the expected table, and `readOnlyHint: false` holds for exactly the tools in `MUTATING_TOOLS`. A new tool fails the test until it is added to that table too.

## The RCI envelope

`rci()` returns the whole RCI envelope. A POST for `{"show": {"x": {}}}` answers `{"show": {"x": ...}}`, and the payload sits one level down:

```python
result.get("show", {}).get("x", {})
```

`_rci_get()` does not wrap: `GET /rci/show/x` returns the payload bare.

A tool that reads the wrong shape does not raise. It finds nothing and reports an empty result, which is indistinguishable from a router that has none of the objects asked for.

## Lint trap: `urllib` submodule imports

`import urllib.request` and `import urllib.error` in the same file bind the same name, `urllib`. If either submodule is used anywhere in the file, both imports look used to `pyflakes` and to `ruff check --select F`, even when only one is referenced.

The two imports have to be checked separately:

```
grep -n 'urllib\.request\.' <file>
grep -n 'urllib\.error\.' <file>
```

Each import line is then compared against what its own grep found.
