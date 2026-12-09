# 🐐 GoatFi

**Walk a venue with a Linux laptop and find out, AP by AP, whether the Wi-Fi actually works.**

GoatFi is a terminal app (TUI) for people who run Wi-Fi at conferences, offices, hotels and events. You give it
an SSID and password. It finds every access point broadcasting that network and connects to each one in turn,
locked to that exact radio. Then it checks the whole path from "the password works" to "a web page loads".
Every AP gets a clear **GOOD**, **GOOD\*** (works, with a warning) or **BAD**, plus the reason. Results go to a
table and to CSV/JSON files as you walk.

A goat does the thinking. It taps its head, sends Wi-Fi arcs up to the AP on the ceiling, and munches the signal
when the AP passes ("Yummy Wifi!"). When an AP fails it yells "BAAAAAaaaad", and the AP drops into a dumpster.

![GoatFi testing an AP: the goat beams Wi-Fi at the ceiling AP while the steps light up and the walk queue fills the right side](docs/img/goatfi-testing.svg)

<p align="center"><img src="docs/img/goatfi-dumpster.svg" width="70%" alt="A wrong password: the goat yells BAAAAAaaaad, the AP slams into the dumpster and the row turns red"><br><em>Wrong password? BAAAAAaaaad. Into the dumpster it goes.</em></p>

<sub>Screenshots are from <code>--mock</code> mode; regenerate them with <code>scripts/screenshot.py</code>.</sub>

## What it checks on every AP

| # | Step | Question it answers |
|---|------|---------------------|
| 1 | Visible | Is the AP still on the air? |
| 2 | Assoc/PSK | Does it accept the SSID and password? (WPA2, WPA3-SAE and transition mode) |
| 3 | DHCP | Do we get an IP address, gateway and DNS? |
| 4 | ARP GW | Can we reach the gateway at layer 2? |
| 5 | Ping GW | Does the gateway answer ping? (failure is only a warning; many gateways drop ICMP) |
| 6 | Ping 8.8.8.8 | Is there a path to the internet? |
| 7 | DNS (DHCP) | Does the venue's own DNS server resolve names? |
| 8 | DNS 1.1.1.1 | Does public DNS work? |
| 9 | HTTP 200 | Does `http://www.google.com/` return 200 OK, rather than a captive-portal redirect? |
| 10 | Portal | Optional captive-portal probe (warning only) |

If every step passes, the AP is **GOOD**. Any hard failure makes it **BAD**, and the reason names the step, e.g.
`Assoc/PSK: WRONG_KEY` or `DHCP: timeout`.

## Highlights

- **Tests every AP individually.** Each test is locked to one radio (BSSID) with roaming off, so you test that AP
  and not just whichever one is loudest. One radio per physical AP per band.
- **Knows the hardware.** It names the AP vendor from its MAC (built-in offline IEEE database) and from vendor tags
  in the beacon. It reads AP hostnames when Cisco, Aruba and Aerohive broadcast them, so you see `HALL-B-AP07`
  instead of a MAC address.
- **Walk mode.** Press `a` and start walking. GoatFi tests what's queued, rescans every few APs, and adds newly
  heard APs. Results you already have stay put.
- **CSV mode.** Hand it a two-column `ssid,psk` file. It tests the nearest AP for each network, and you can press
  `o` to try the next one.
- **Vendor and OUI filters.** Test only the Aruba gear, only one OUI, or everything.
- **Native Linux tools only.** It drives `iw`, `wpa_supplicant`, `dhclient`/`dhcpcd`/`udhcpc`, `ip`, `arping`,
  `ping`, `dig` and `curl` directly. No NetworkManager during a test: GoatFi borrows the card and hands it back
  when you quit.
- **Mock mode.** `--mock` runs a fake venue with planted failures, on any OS. Use it to try GoatFi out or to
  develop.

## Quick start

On Ubuntu or Debian (installs on the first run, needs internet once):

```bash
git clone https://github.com/klipperx/GoatFi.git
cd GoatFi
bash goatfi.sh --mock     # try the fake venue first (no root, no radio)
bash goatfi.sh            # the real thing (asks for sudo): pick your Wi-Fi card, the SSID, type the PSK, go
```

On any OS with Python 3.10+, mock only:

```bash
python3 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/goatfi --mock
```

👉 **The full walkthrough is in [docs/GUIDE.md](docs/GUIDE.md)**: the setup wizard, walk mode, CSV mode, keys,
config file, results and troubleshooting.

## Safety notes

- GoatFi runs as root because it drives the Wi-Fi card directly. It only touches the Wi-Fi interface you pick.
  It refuses wired interfaces, and it refuses the Wi-Fi interface your SSH session uses unless you pass
  `--force-iface`.
- On quit (including Ctrl-C, a kill, or a dropped SSH session) it stops its own `wpa_supplicant` and DHCP client,
  removes its routing rules and hands the card back to NetworkManager.
- PSKs are never written to result files. Configs saved by the wizard only include the PSK if you tick that box,
  and the file is created as 0600.
- Only test networks you're authorized to test.

## Contributing

GoatFi is MIT-licensed, and contributions are very welcome: new vendor fingerprints, new test steps, other
distros, better goat art, more quips. See [CONTRIBUTING.md](CONTRIBUTING.md) and
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Please send pull requests, open issues, and share what you find at
your venue.

## License

[MIT](LICENSE). The bundled vendor list (`goatfi/data/oui.csv`) comes from the public IEEE MA-L registry;
refresh it with `scripts/update_oui.py`.
