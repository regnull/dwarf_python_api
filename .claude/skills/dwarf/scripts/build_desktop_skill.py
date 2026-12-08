"""Build the Claude Desktop (chat) version of this skill as an uploadable zip.

Chat skills run in a cloud sandbox that can't reach a telescope on the home
network, so the Desktop version carries only SKILL.md and tells Claude to run
every command on this computer through Desktop Commander. The command
reference is copied from SKILL.md; only "Running it" is replaced.

    python build_desktop_skill.py [--out FILE] [--dwarf /path/to/dwarf]

Then upload the zip in Claude Desktop: Settings → Capabilities → Skills.
"""

from __future__ import annotations

import argparse
import re
import shutil
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent / "SKILL.md"

RUNNING = """## Running it (Claude Desktop)

The telescope is on the user's home network, which this chat's sandbox can't
reach, and the CLI with its Python environment is installed on the user's
computer. So run every command there with Desktop Commander's `start_process`,
never in the sandbox (no copy of the scripts is bundled here):

```
{dwarf} ping 2>/dev/null
```

Always use that full path: Desktop Commander's shell may not load the user's
shell profile. `2>/dev/null` keeps the output to the one JSON object; drop it
when a command fails and you need the library's log to see why.

Most commands finish in seconds. These run for minutes: start them with
`start_process` (timeout_ms about 30000), then call `read_process_output` on
the returned PID every so often until the JSON arrives, and tell the user
what's happening meanwhile:

| Command | Typical time |
|---|---|
| `sky-scan` | 3–6 min (plus calibration, up to 5) |
| `observe` | 5–15 min; longer with `--minutes` |
| `calibrate`, `goto` | up to 5 min |
| `autofocus --astro` | 1–3 min |
| `measure-turn` | about 2 min |
| `stack start --minutes M`, `watch --seconds S` | M minutes / S seconds |

Photos and downloads land in `~/Pictures/DWARF` on the user's computer; show
one with Desktop Commander's `read_file`. `stream` opens a live-view window on
the user's screen, not in chat.

If `ping` shows every port closed while the user says the telescope is on,
first check it's on the same Wi-Fi. If it is, macOS may be blocking Claude
from the local network: System Settings → Privacy & Security → Local Network →
turn on Claude, then quit and reopen Claude Desktop.

Settings live in `~/.dwarf-cli/settings.json` on the user's computer (`{dwarf}
show`); `setup` changes them, e.g. `setup --ip 192.168.1.42` when the
telescope moves to another network.
"""


def build(out: Path, dwarf: str) -> Path:
    text = SKILL.read_text()
    m = re.search(r"^## Running it\n.*?(?=^## )", text, re.M | re.S)
    if not m:
        raise SystemExit("SKILL.md has no '## Running it' section")
    text = text[:m.start()] + RUNNING.format(dwarf=dwarf) + "\n" + text[m.end():]
    text = text.replace("# DWARF telescope CLI\n",
                        "# DWARF telescope CLI\n\nIn the examples below, `dwarf` means "
                        f"`{dwarf}`, run through Desktop Commander.\n", 1)
    # Chat skills cap the description at 1024 characters.
    fm = re.match(r"---\nname: (.+)\ndescription: (.+)\n---\n", text)
    if fm and len(fm.group(2)) > 1024:
        short = fm.group(2)[:1021].rsplit(" ", 1)[0] + "..."
        text = text.replace(fm.group(2), short, 1)
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("dwarf/SKILL.md", text)
    return out


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--out", default="~/.dwarf-cli/dwarf-skill-desktop.zip")
    p.add_argument("--dwarf", default=shutil.which("dwarf") or str(Path.home() / ".local/bin/dwarf"),
                   help="absolute path of the dwarf command on this computer")
    a = p.parse_args()
    print(build(Path(a.out).expanduser(), a.dwarf))


if __name__ == "__main__":
    main()
