# openwebrx-mcp

A local [MCP](https://modelcontextprotocol.io) server (stdio) that lets an AI assistant tune an
[OpenWebRX+](https://fms.komkon.org/OWRX/) receiver and read what its decoders produce.

Example: "Tune to 144.800 MHz, switch to APRS and listen for a minute."

This is an independent project, not affiliated with OpenWebRX or OpenWebRX+.

## Tools

| Tool | Purpose |
|---|---|
| `set_frequency(frequency_hz)` | Tune, switching the profile if needed |
| `set_modulation(mode)` | nfm/fm, wfm, am, usb, lsb, cw, ft8, packet/aprs, page/pocsag ... |
| `get_receiver_status()` | Frequency, mode, S-meter (dBFS), profile, other users |
| `list_profiles()` | Frequency windows offered by the receiver |
| `select_profile(profile)` | Switch by profile id or name |
| `read_decoded_messages(seconds=5)` | Decoded messages and metadata (max. 120 s) |

## Install

Needs Python 3.10 or newer.

```sh
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt     # Windows: .venv\\Scripts\\python
cp config.example.json config.json                      # then edit it
.venv/bin/python sync_profiles.py                       # optional, see below
```

Register it with your MCP client, for example in `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "openwebrx": {
      "command": "/path/to/openwebrx-mcp/.venv/bin/python",
      "args": ["/path/to/openwebrx-mcp/server.py"]
    }
  }
}
```

On Windows use `.venv\\\\Scripts\\\\python.exe` and double the backslashes in JSON.

## Configuration

Set values in `config.json` or as environment variables (which win).

| config.json | Environment | Default | Meaning |
|---|---|---|---|
| `url` | `OPENWEBRX_URL` | `http://localhost:8073/` | Web address of the receiver |
| `ssh` | `OPENWEBRX_SSH` | none | `user@host` of the receiver, for the optional features |
| `ssh_key` | `OPENWEBRX_SSH_KEY` | SSH default | Private key; login must work without a prompt |
| `settings` | `OPENWEBRX_SETTINGS` | `/var/lib/openwebrx/settings.json` | OpenWebRX settings file |
| `idle` | `OPENWEBRX_IDLE` | `300` | Seconds without a call before disconnecting |

### With or without access to the host

Without SSH or local access you can tune inside the running profile, change modes, read
decoders and switch profiles by name.

To switch profiles **by frequency**, the server needs their frequency ranges in `profiles.json`.
`sync_profiles.py` creates it from the settings file, over SSH or on the same machine. Only ids,
names and frequency windows are stored. Host access is also used to find out which SDR group is
running (`pgrep`).

## Good to know

- The server is **its own client**. It does not move the dial in your browser, and it plays no audio.
- Profile switches affect **every user** of that SDR group.
- If groups share one stick, switching to another group is refused while other clients are
  connected. With one stick per group this is stricter than necessary.
- At least 11 seconds pass between profile switches and reconnects, because the OpenWebRX+ bot
  protection can ban clients that are faster.
- After 5 idle minutes the server disconnects and releases the hardware.

## Legal notice

A decoder showing something does not mean you may receive it. In many countries, Germany among
them, listening to or recording non-public transmissions (for example commercial pagers, public
safety, aviation or marine traffic) is restricted or forbidden. You are responsible for what you
receive and what you pass to an AI service: decoded messages are sent to the model you use.

## Tested

OpenWebRX+ v1.2.133 with a single RTL-SDR stick. Other versions and setups with several receivers
or locked profiles are untested. Reports are welcome.

```sh
.venv/bin/python -m unittest -v
```

## License

MIT, see [LICENSE](LICENSE).
