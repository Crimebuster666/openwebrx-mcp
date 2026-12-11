"""Write the frequency windows of all profiles to profiles.json. Read-only on the server.

Reads OpenWebRX's settings.json, over SSH if OPENWEBRX_SSH is set, else from this machine.
Run it again after changing profiles, then restart the MCP server.
"""
import json
import subprocess
import sys
from pathlib import Path

from owrx import HERE, SETTINGS_PATH, SSH_TARGET, host_command


def windows(config):
    """Only name, ids and frequency window are kept, nothing else from the settings."""
    out = []
    for sid, s in config["sdrs"].items():
        for pid, p in s.get("profiles", {}).items():
            if "center_freq" not in p:
                continue
            # An HF window without direct sampling cannot receive; OpenWebRX may even drop the group.
            hf = p["center_freq"] < 24000000
            sampling = str(p.get("direct_sampling", s.get("direct_sampling", "0")))
            name = p.get("name", pid)
            rtl = s.get("type", "rtl_sdr") == "rtl_sdr"
            out.append({"sdr": sid, "profile": pid, "name": name,
                        "tunable": not (rtl and hf and sampling in ("0", "None")),
                        "center": p["center_freq"],
                        "rate": p.get("samp_rate", s.get("samp_rate", 2400000))})
    return out


def read_settings():
    if not SSH_TARGET:
        return Path(SETTINGS_PATH).read_text(encoding="utf-8")
    return subprocess.run(host_command("cat", SETTINGS_PATH), capture_output=True, text=True,
                          encoding="utf-8", timeout=60, check=True).stdout


if __name__ == "__main__":
    try:
        profiles = windows(json.loads(read_settings()))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as e:
        sys.exit(f"Could not read {SETTINGS_PATH}: {e}")
    (HERE / "profiles.json").write_text(json.dumps(profiles, indent=1), encoding="utf-8")
    print(f"{len(profiles)} profiles saved")
