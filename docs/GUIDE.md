# GoatFi how-to guide

## Contents

1. [What you need](#1-what-you-need)
2. [Install](#2-install)
3. [Try it with the fake venue first](#3-try-it-with-the-fake-venue-first)
4. [Your first real run](#4-your-first-real-run)
5. [Walk mode: testing while you move](#5-walk-mode-testing-while-you-move)
6. [CSV mode: many SSIDs, nearest AP each](#6-csv-mode-many-ssids-nearest-ap-each)
7. [Filtering by vendor or OUI](#7-filtering-by-vendor-or-oui)
8. [Keys](#8-keys)
9. [Reading the results](#9-reading-the-results)
10. [Config file](#10-config-file)
11. [Command-line options](#11-command-line-options)
12. [Headless mode (over SSH)](#12-headless-mode-over-ssh)
13. [Troubleshooting](#13-troubleshooting)

---

## 1. What you need

- **A Linux laptop.** Tested on Ubuntu 24.04. Any distro with the tools below should work.
- **A Wi-Fi card that supports WPA3 (SAE)** if your venue uses WPA3. Intel AX2xx and MediaTek MT7921 work well.
  A spare **USB Wi-Fi adapter** is handy: GoatFi uses it while the built-in card keeps you online.
- **Root** (via sudo), because GoatFi drives the card directly.
- **These tools:** `iw`, `wpa_supplicant`, `ip`, a DHCP client (`dhclient`, `dhcpcd` or `udhcpc`), `arping`
  (iputils), `ping`, `dig`, `curl`. `goatfi.sh` installs them on Ubuntu or Debian.
- **Python 3.10+.**

Install everything **before** you get to the venue. GoatFi works offline (the vendor database is built in), but
installing needs internet.

## 2. Install

### Ubuntu / Debian (recommended)

```bash
git clone https://github.com/klipperx/GoatFi.git
cd GoatFi
bash goatfi.sh --mock
```

The first run installs the system packages (it asks for your sudo password) and creates a Python virtual
environment in `.venv`. Later runs start straight away. Run `goatfi.sh` as your normal user; it calls sudo
itself when it needs to.

### Other distros / manual

Install the tools from section 1 with your package manager, then:

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
sudo .venv/bin/goatfi
```

## 3. Try it with the fake venue first

```bash
bash goatfi.sh --mock          # or: .venv/bin/goatfi --mock   (works on macOS too, no root)
```

Mock mode builds a pretend conference center of 16 APs from Cisco, Aruba, Ubiquiti, Ruckus, Meraki and Mist.
Some APs have planted problems: a wrong PSK, a DHCP timeout, no internet, broken venue DNS, a gateway that ignores
ping, and a captive portal. Use it to learn the keys and see what each failure looks like before doing it for real.

## 4. Your first real run

```bash
bash goatfi.sh
```

1. **Pick your Wi-Fi card.** GoatFi lists every wireless interface with its chipset, USB or built-in, bands, WPA3
   support, and what it's connected to. It warns you if that card is currently your internet connection. Press
   `enter`, then confirm. GoatFi shows exactly what it will change, e.g. "release wlan1 from NetworkManager", and
   undoes it all when you quit.
2. **Pick the SSID.** GoatFi scans and lists the networks it hears, with how many APs broadcast each one, their
   bands, signal and security. `r` rescans. Enterprise (802.1X) networks are greyed out, because a PSK can't test
   them.
3. **Pick vendors / OUIs** (optional). Everything starts selected. A counter shows how many radios will be tested.
4. **Type the PSK.** It's hidden as you type; `ctrl+t` shows it. Add a location label like "Hall B" if you like.
5. **Start.** You can also save these choices to `goatfi.yaml`. The PSK is only saved if you tick that box too.

`Tab` / `Shift+Tab` move between fields on every screen.

## 5. Walk mode: testing while you move

Press **`a`** (or Start in the wizard) to begin a walk session:

- GoatFi tests the queued APs, strongest signal first.
- Every few APs (`rescan_every`, default 3), and whenever the queue runs dry, it rescans. **New APs that match your
  filters join the queue.**
- Tested APs **stay in the list** with their verdict, the time tested and the location. They're never re-tested
  by accident.
- With nothing left to test, it rescans every ~12 s and shows "walking… rescan in Ns". Keep walking and new APs
  get picked up.
- Press **`l`** to change the location label as you move ("Hall A" → "Lobby"). Each result records the label that
  was set when it was tested.
- Press **`x`** to stop the walk at any time. **`q`** quits.

The Targets table reads top to bottom: tested APs in the order they finished, then the one being tested now,
then the queue.

Need to redo something? **`t`** retests the highlighted AP; **`T`** retests every BAD one.

Want just one pass with no rescans? Tick APs with `space` and press **`r`**.

## 6. CSV mode: many SSIDs, nearest AP each

Sometimes you don't need every AP. You just want to know whether each network works from where you're standing.
Write a two-column CSV:

```csv
ssid,psk
ConfCenter,correct-horse-battery
ConfCenter-Staff,another-secret
ConfCenter-Guest,
```

- The header row is optional. A blank PSK means an open network. Lines starting with `#` are ignored.
- Extra columns, such as a notes column or trailing commas from a spreadsheet export, are ignored.
- If a PSK contains a comma, put it in double quotes: `MyNet,"pa,ss,word"`. Spaces around unquoted values are
  trimmed; spaces inside quotes are kept.

Run it:

```bash
bash goatfi.sh creds.csv          # same as: --csv creds.csv
```

Or press `c` (Load CSV…) on the wizard's SSID screen.

For each SSID, GoatFi tests **only the nearest (strongest) AP**. SSIDs in your file that aren't on the air show as
**not visible**. SSIDs that are on the air but filtered out, e.g. too weak, show as **filtered**. Press **`o`** on
a row to try the next-nearest AP for that SSID, or pass `--try-others N` to do that automatically for up to N more
APs per SSID. Walk mode works here too: as you move, SSIDs that come into range are picked up.

## 7. Filtering by vendor or OUI

- In the wizard: untick vendors or individual OUIs.
- In the app: the **Vendors** tab (`v`).
- From the command line: `--vendor aruba,cisco` or `--oui 00:0b:86` (both repeatable).
- In the config: `vendors: ["Aruba"]` or `ouis: ["00:0b:86"]`.

Vendors come from the AP's MAC address (the IEEE OUI registry, built in) and from vendor tags in the beacon. APs
that GoatFi can't identify show as "Unknown" and can still be picked by OUI.

## 8. Keys

| Key | Does |
|-----|------|
| `s` | Scan |
| `a` | Start walk mode |
| `r` | Single pass over the ticked APs |
| `space` | Tick / untick the highlighted AP |
| `t` / `T` | Retest the highlighted AP / every BAD AP |
| `o` | CSV mode: try the next-nearest AP for this SSID |
| `k` | Skip the AP being tested |
| `x` | Stop the walk |
| `l` | Set the location label |
| `v` | Vendors tab |
| `e` | Show where results are being saved |
| `q`, `ctrl+c`, `ctrl+q` | Quit (asks first if a test is running) |
| `Tab` / `Shift+Tab` | Move between fields |

Wizard: `r` rescan, `c` load CSV, `space` toggle, `a` / `n` all / none, `ctrl+t` show or hide the PSK,
`escape` back.

## 9. Reading the results

| Verdict | Meaning |
|---------|---------|
| **GOOD** | Every step passed |
| **GOOD\*** | Works, but something is off, e.g. "Ping GW: 0/2 replies" (the gateway ignores ping) |
| **BAD** | A step failed; the reason names it, e.g. `Assoc/PSK: WRONG_KEY (reason 15)`, `DHCP: timeout`, `HTTP 200: redirect → http://portal…` |
| **SKIPPED** | Not tested (802.1X, no PSK for that SSID, or you skipped it) |

Common reasons:

- `WRONG_KEY`: the PSK is wrong for this AP (WPA2 or WPA3).
- `ASSOC_REJECT(17)`: the AP is full. GoatFi retries this once before marking the AP BAD.
- `TIMEOUT` / `NOT_FOUND`: the AP went quiet or out of range.
- `DHCP: timeout`: associated fine but got no IP address.
- `DNS (DHCP): …` failing while `DNS 1.1.1.1` passes means only the venue's DNS server is broken.

**Files.** Every result is written immediately to `goatfi-results/goatfi-<date>-<time>.csv` and `.jsonl`. The files
include per-step status, timing and detail, plus IP, gateway, DNS servers, vendor, AP name, band, channel and
signal. PSKs are never written. When you run under sudo, the files are owned by you, not root.

## 10. Config file

Copy `goatfi.example.yaml` to `goatfi.yaml` and edit it. Every key is commented. The most useful ones:

```yaml
iface: wlan1
networks:
  - ssid: "ConfCenter"
    psk: "correct-horse-battery"
# creds_csv: creds.csv        # use a CSV instead of `networks`
mode: survey                  # survey: every AP | nearest: strongest AP per SSID
rescan_every: 3               # walk mode
vendors: []                   # [] = all
min_signal_dbm: -75           # ignore APs weaker than this
gateway_ping_fail_is_warn: true
http_url: http://www.google.com/
dhcp_client: auto             # auto | dhcpcd | dhclient | udhcpc
```

With no networks in the config, GoatFi starts the setup wizard.

## 11. Command-line options

```
goatfi [-c CONFIG] [--mock] [--iface IFACE] [--vendor V] [--oui OUI]
       [--location LABEL] [--wizard] [--all] [--headless] [--csv PATH]
       [--mode survey|nearest] [--rescan-every N] [--try-others N]
       [--force-iface] [--seed N]
```

| Option | Does |
|--------|------|
| `-c FILE` | Use a YAML config |
| `--mock` | Fake venue: no radio, no root, any OS |
| `--iface IF` | Use this Wi-Fi interface and skip the picker |
| `--vendor`, `--oui` | Filter targets (repeatable or comma list) |
| `--location` | Starting location label |
| `--wizard` | Run the setup wizard even if the config has networks |
| `--all` | Scan and start testing immediately |
| `--headless` | No TUI; print a table and exit (see below) |
| `--csv FILE` | `ssid,psk` file; implies `--mode nearest` |
| `--mode` | `survey` (every AP) or `nearest` (strongest AP per SSID) |
| `--rescan-every N` | Walk mode rescan interval in APs |
| `--try-others N` | Nearest mode: also test up to N more APs per SSID |
| `--force-iface` | Use the interface even if your SSH session runs over it |
| `--seed N` | Mock venue random seed |

## 12. Headless mode (over SSH)

```bash
sudo .venv/bin/goatfi -c goatfi.yaml --iface wlan1 --headless
sudo .venv/bin/goatfi --csv creds.csv --iface wlan1 --headless
```

This scans, runs one pass, prints a results table and exits. The exit code is 0 if nothing is BAD, 1 if any AP is
BAD, and 2 for a setup or config error. That makes it easy to script or schedule. Headless mode needs networks
from `-c` or `--csv`; without them, it asks interactively if there's a terminal.

## 13. Troubleshooting

**"NetworkManager is managing wlan1" / the card won't let go.** GoatFi releases the card itself once you confirm.
If something else still holds it, run `sudo nmcli dev set wlan1 managed no`. GoatFi hands it back on quit; to do
that manually, run `sudo nmcli dev set wlan1 managed yes`.

**"X is not a wireless interface".** You pointed `--iface` at a wired card. GoatFi never touches wired interfaces.

**"X carries your SSH session".** GoatFi won't take the card you're connected through, because that would cut you
off. SSH in over another interface, or pass `--force-iface` if you really mean it.

**DHCP fails on Ubuntu with permission errors.** Ubuntu confines `dhclient` with AppArmor. GoatFi uses only the
paths that profile allows, so this should just work. If you've customized the profile, check
`journalctl -k | grep DENIED`.

**WPA3 networks fail with every PSK.** Check the card supports SAE: `iw phy | grep -i sae`. The interface picker
shows "WPA3 yes/no" per card.

**Everything is slow to scan.** Some drivers report "busy" while connected elsewhere. A dedicated USB adapter for
GoatFi helps a lot.

**Something left behind after a crash?** GoatFi cleans up on exit, Ctrl-C, kill and SSH hangup. If the machine lost
power mid-test, run `sudo nmcli dev set <iface> managed yes` and `sudo ip rule del priority 4242`.
