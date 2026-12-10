# Using GoatFi

1. [What you need](#what-you-need)
2. [Installing](#installing)
3. [The fake venue](#the-fake-venue)
4. [A real run](#a-real-run)
5. [Walk mode](#walk-mode)
6. [CSV mode](#csv-mode)
7. [Open networks and captive portals](#open-networks-and-captive-portals)
8. [Vendor and OUI filters](#vendor-and-oui-filters)
9. [Keys](#keys)
10. [Results](#results)
11. [Config file](#config-file)
12. [Command-line options](#command-line-options)
13. [Headless mode](#headless-mode)
14. [When things go wrong](#when-things-go-wrong)

## What you need

A Linux laptop. I've run it on Ubuntu 24.04; other distros should be fine as long as they have the tools below.

If the venue runs WPA3, your Wi-Fi card has to support SAE. Intel AX2xx and MediaTek MT7921 cards both work. A
USB Wi-Fi adapter is worth bringing: let GoatFi have it and keep your built-in card for your own connection.

You'll need sudo, plus `iw`, `wpa_supplicant`, `ip`, a DHCP client (`dhclient`, `dhcpcd` or `udhcpc`), iputils
`arping`, `ping`, `dig`, `curl` and Python 3.10 or newer. On Ubuntu and Debian, `goatfi.sh` installs all of it
for you.

Install before you get to the venue. GoatFi runs fine offline once it's set up (the vendor list ships with it),
but installing needs internet.

## Installing

On Ubuntu or Debian:

```bash
git clone https://github.com/bhnoc/GoatFi.git
cd GoatFi
bash goatfi.sh --mock
```

The first run installs packages (you'll get a sudo prompt) and sets up a Python venv in `.venv`. After that it
starts straight away. Run `goatfi.sh` as yourself, not with sudo; it calls sudo when it needs to.

On anything else, install the tools above with your package manager and then:

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
sudo .venv/bin/goatfi
```

## The fake venue

```bash
bash goatfi.sh --mock          # or .venv/bin/goatfi --mock, which also works on macOS without root
```

This makes up a conference center with 16 APs from Cisco, Aruba, Ubiquiti, Ruckus, Meraki and Mist. Some of
them are broken on purpose: a wrong PSK, a DHCP timeout, no internet, broken venue DNS, a gateway that ignores
ping, a captive portal. It's a good way to learn the keys and see what each kind of failure looks like.

## A real run

```bash
bash goatfi.sh
```

The first screen lists your wireless cards with their chipset, whether they're USB or built in, the bands they
support, whether they can do WPA3, and what they're connected to right now. If a card is your current internet
connection, GoatFi tells you. Pick one and press `enter`. GoatFi then shows what it's about to change (for example
"release wlan1 from NetworkManager") and asks you to confirm. All of that gets undone when you quit.

Next it scans and lists the networks it can hear. Each one shows how many APs broadcast it, plus the bands,
signal and security. `r` rescans. Enterprise (802.1X) networks are greyed out, since a PSK can't test them.

After that you can narrow things down by vendor or OUI. Everything is selected to start with, and a counter shows
how many radios that adds up to.

Then type the PSK. It's hidden while you type, and `ctrl+t` shows it. You can also set a location label like
"Hall B".

Finally, start. You can save your choices to `goatfi.yaml` if you want to skip this next time. The PSK only goes
in that file if you tick the box for it.

`Tab` and `Shift+Tab` move between fields everywhere.

## Walk mode

Press `a` (or Start at the end of setup) to start walking.

GoatFi tests the queue in order, strongest signal first. Every few APs (3 by default, set with `rescan_every`),
and whenever the queue empties, it rescans and adds any new matching APs to the queue. APs it has already tested
stay in the list with their verdict, the time and the location, and they don't get retested unless you ask.

When there's nothing left in the queue, it rescans about every 12 seconds and shows "walking… rescan in Ns".
Keep moving and it'll pick up whatever comes into range.

Press `l` to change the location label as you go, say from "Hall A" to "Lobby". Each result keeps whatever
label was set when it was tested.

`x` stops the walk and `q` quits.

The Targets table reads top to bottom: finished APs in the order they finished, then the one being tested, then
the queue.

`t` retests the highlighted AP and `T` retests everything marked BAD. For one pass with no rescanning, tick APs
with `space` and press `r`.

## CSV mode

Sometimes you don't care about every AP. You just want to know whether each network works from where you're
standing. Make a CSV with an SSID and a PSK on each line:

```csv
ssid,psk
ConfCenter,correct-horse-battery
ConfCenter-Staff,another-secret
ConfCenter-Guest,
```

You don't need the header. Leave the PSK empty for an open network. Lines starting with `#` are skipped, and so
are extra columns, so a spreadsheet export with a notes column is fine. If a PSK has a comma in it, wrap it in
double quotes: `MyNet,"pa,ss,word"`. Spaces around unquoted values are trimmed; spaces inside quotes are kept.

```bash
bash goatfi.sh creds.csv          # same as --csv creds.csv
```

You can also load a CSV from the SSID screen in setup with `c`.

GoatFi tests only the closest (strongest) AP for each SSID. An SSID from your file that isn't on the air shows
as "not visible". One that's on the air but filtered out, for example because it's too weak, shows as "filtered".
Press `o` on a row to try the next closest AP for that SSID. `--try-others N` does that automatically for up to N
extra APs per SSID. Walk mode works here as well, so SSIDs get picked up as you come into range of them.

## Open networks and captive portals

Guest networks are usually open, with a captive portal in front of the internet. To test one, list it without a
PSK: leave `psk` out in `goatfi.yaml`, leave the PSK column empty in a CSV, or just pick the open SSID during
setup.

After the gateway checks, GoatFi asks `http://connectivitycheck.gstatic.com/generate_204` for its usual empty
204 answer. If something else answers instead, that's a portal. GoatFi loads the portal page and looks for exactly
one way through: a single "Accept", "I agree", "Continue" or "Connect" button or link, on a page that doesn't want
anything typed in. If it finds one, it clicks it. Hidden form fields go along, a terms-of-use checkbox gets ticked,
and a "send me offers" box gets left alone. It follows the portal through as many as five pages (a welcome page,
then a terms page, say) and checks again. Once the 204 comes back, the Portal step passes with what it clicked,
e.g. `accepted 'Get online' → 'Accept and connect' at portal.venue.example (1.4s)`, and the internet checks run as
normal.

GoatFi won't guess. If the portal wants an email address, a room number, a voucher code or a password, or offers
two buttons that both look like the way in, or only works with JavaScript, the Portal step says what it found
(`captive portal at portal.venue.example: asks for an email address`). The internet checks are then marked
"behind captive portal" instead of failing. The AP comes out GOOD\*, because it got you as far as the portal. If
you'd rather call that BAD, set `portal_login_is_warn: false`. To never click anything, set
`portal_auto_accept: false`.

Most portals remember your MAC address across the whole venue once you've accepted. So the first AP shows you the
portal, and later APs on the same SSID go straight through, with "(MAC already accepted on an earlier AP)" in the
Portal detail. To see the portal on every AP, set `randomize_mac: true`, which gives each AP a fresh MAC.

## Vendor and OUI filters

You can filter in a few places:

- the setup screens, by unticking vendors or OUIs
- the Vendors tab (`v`) in the main screen
- the command line: `--vendor aruba,cisco` or `--oui 00:0b:86` (either can be repeated)
- the config file: `vendors: ["Aruba"]` or `ouis: ["00:0b:86"]`

The vendor comes from the AP's MAC (via the IEEE OUI list bundled with GoatFi) and from vendor tags in its
beacons. APs GoatFi can't place show as "Unknown", and you can still pick them by OUI.

## Keys

| Key | What it does |
|-----|------|
| `s` | Scan |
| `a` | Start walk mode |
| `r` | One pass over the ticked APs |
| `space` | Tick or untick the highlighted AP |
| `t` / `T` | Retest the highlighted AP / every BAD AP |
| `o` | CSV mode: try the next closest AP for this SSID |
| `k` | Skip the AP being tested |
| `x` | Stop the walk |
| `l` | Change the location label |
| `v` | Vendors tab |
| `e` | Show where results are being saved |
| `q`, `ctrl+c`, `ctrl+q` | Quit (asks first if a test is running) |
| `Tab` / `Shift+Tab` | Move between fields |
| `D` (Shift+D) | Dino mode: a stegosaurus that tail-slaps failed APs into the dumpster. Press again for the goat. |
| `S` (Shift+S) | Sheep mode: a sheep with an `l34n` name tag. Press again for the goat. |
| `G` (Shift+G) | Back to the goat |

In setup: `r` rescans, `c` loads a CSV, `space` toggles, `a` and `n` select all or none, `ctrl+t` shows or hides
the PSK, and `escape` goes back.

The theme keys work on every screen, setup included, and the theme sticks until you quit. They don't fire while
you're typing in a text box, so a capital D in a PSK is just a D. The theme changes the animal, its jokes and a
few labels; results and saved files are the same whichever animal you're watching. `--theme dino` or
`--theme sheep` starts GoatFi that way.

## Results

| Verdict | Meaning |
|---------|---------|
| GOOD | Every check passed |
| GOOD\* | It works, but something's off. Usually "Ping GW: 0/2 replies", meaning the gateway ignores ping, or a captive portal GoatFi couldn't get past. |
| BAD | A check failed, and the reason says which, e.g. `Assoc/PSK: WRONG_KEY (reason 15)`, `DHCP: timeout`, `HTTP 200: redirect → http://portal…` |
| SKIPPED | Not tested: 802.1X, no PSK for that SSID, or you skipped it |

Reasons you'll see a lot:

- `WRONG_KEY`: wrong PSK for this AP (WPA2 or WPA3).
- `ASSOC_REJECT(17)`: the AP is full. GoatFi tries once more before calling it BAD.
- `TIMEOUT` or `NOT_FOUND`: the AP went quiet, or you walked out of range.
- `DHCP: timeout`: it associated but never got an address.
- `DNS (DHCP)` failing while `DNS 1.1.1.1` passes: the venue's own DNS server is the problem.
- `Portal: captive portal at …: asks for an email address`: a portal that needs a person. See
  [Open networks and captive portals](#open-networks-and-captive-portals).
- `HTTP 200: 302 redirect → …` with the Portal step passing: something between you and the internet still
  redirects web traffic. Usually a portal that only kicks in for some sites, or a transparent proxy.

Each result is written as soon as it's done, to `goatfi-results/goatfi-<date>-<time>.csv` and a matching
`.jsonl`. They include every check's status, timing and details, plus the IP, gateway, DNS servers, vendor, AP
name, band, channel and signal. PSKs are never written. If you ran under sudo, the files belong to your user,
not root.

## Config file

Copy `goatfi.example.yaml` to `goatfi.yaml` and edit it. Every setting has a comment. The ones you'll probably
change:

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
portal_auto_accept: true      # click through a simple "Accept" portal
portal_login_is_warn: true    # a portal GoatFi can't get past: GOOD* (true) or BAD (false)
randomize_mac: false          # true: new MAC per AP, so each AP shows its portal
http_url: http://www.google.com/
dhcp_client: auto             # auto | dhcpcd | dhclient | udhcpc
```

If the config has no networks in it, GoatFi starts the setup screens.

## Command-line options

```
goatfi [-c CONFIG] [--mock] [--iface IFACE] [--vendor V] [--oui OUI]
       [--location LABEL] [--wizard] [--all] [--headless] [--csv PATH]
       [--mode survey|nearest] [--rescan-every N] [--try-others N]
       [--force-iface] [--theme goat|dino|sheep] [--seed N]
```

| Option | What it does |
|--------|------|
| `-c FILE` | Use this YAML config |
| `--mock` | The fake venue. No radio or root, runs on any OS. |
| `--iface IF` | Use this Wi-Fi interface and skip the card picker |
| `--vendor`, `--oui` | Only test these (repeat the flag or use a comma list) |
| `--location` | Starting location label |
| `--wizard` | Show the setup screens even if the config has networks |
| `--all` | Scan and start testing straight away |
| `--headless` | No TUI: print a table and exit (see below) |
| `--csv FILE` | `ssid,psk` file. Implies `--mode nearest`. |
| `--mode` | `survey` tests every AP, `nearest` only the strongest per SSID |
| `--rescan-every N` | Walk mode: rescan after every N APs |
| `--try-others N` | Nearest mode: test up to N more APs per SSID |
| `--force-iface` | Take the interface even if your SSH session runs over it |
| `--theme` | Start as `goat` (default), `dino` or `sheep` |
| `--seed N` | Random seed for the fake venue |

## Headless mode

```bash
sudo .venv/bin/goatfi -c goatfi.yaml --iface wlan1 --headless
sudo .venv/bin/goatfi --csv creds.csv --iface wlan1 --headless
```

This does one scan and one pass, prints a table and exits. The exit code is 0 if nothing came back BAD, 1 if
something did, and 2 if setup or the config was wrong, so you can script it or run it from cron. It needs
networks from `-c` or `--csv`. Without them it'll ask, but only if there's a terminal.

## When things go wrong

"NetworkManager is managing wlan1", or the card won't let go: GoatFi releases the card itself after you confirm.
If something still has hold of it, run `sudo nmcli dev set wlan1 managed no`. GoatFi gives it back when you quit;
to do that by hand, run `sudo nmcli dev set wlan1 managed yes`.

"X is not a wireless interface": you passed a wired card to `--iface`. GoatFi won't touch wired interfaces.

"X carries your SSH session": GoatFi won't take the card you're logged in over, since that would cut you off.
SSH in some other way, or use `--force-iface` if you really mean it.

DHCP fails on Ubuntu with permission errors: Ubuntu restricts `dhclient` with AppArmor. GoatFi sticks to the paths
the stock profile allows, so this shouldn't happen. If you've changed the profile, `journalctl -k | grep DENIED`
will show what it blocked.

WPA3 fails no matter which PSK you use: your card might not do SAE. Check with `iw phy | grep -i sae`, or look at
the WPA3 column in the card picker.

Scans are really slow: some drivers say they're busy while connected to something else. A separate USB adapter
just for GoatFi fixes this.

Something was left behind after a crash: GoatFi cleans up when it exits normally, on Ctrl-C, when it's killed,
and when the SSH session drops. If the machine lost power mid-test, run `sudo nmcli dev set <iface> managed yes`
and `sudo ip rule del priority 4242`.
