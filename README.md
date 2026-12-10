# 🐐 GoatFi

GoatFi checks whether the Wi-Fi at a venue actually works, one access point at a time.

I built it for a conference. The venue had a few hundred APs all broadcasting the same SSID, and "the Wi-Fi works"
really meant "the AP near me works." I wanted to walk the halls with a Linux laptop and get a straight answer for
every AP: does it take the password, hand out an address, and get you to the internet?

So you give GoatFi an SSID and a PSK. It scans, finds every AP broadcasting that network, and connects to each one
directly (pinned to that BSSID, no roaming). Then it runs the same checks every time. Each AP ends up GOOD, GOOD\*
(works, but something looked off) or BAD, and BAD always comes with a reason. Results are saved to CSV and JSON as
you go.

There's also a goat. It taps its head while it thinks and beams Wi-Fi at the AP on the ceiling. When an AP
passes it says something like "Yummy Wifi!" When one fails it yells "BAAAAAaaaad" and the AP falls into a dumpster.

![GoatFi testing an AP: the goat beams Wi-Fi at the ceiling AP while the steps light up and the walk queue fills the right side](docs/img/goatfi-testing.svg)

<p align="center"><img src="docs/img/goatfi-dumpster.svg" width="70%" alt="A wrong password: the goat yells BAAAAAaaaad, the AP slams into the dumpster and the row turns red"><br><em>Wrong password. Into the dumpster.</em></p>

If a goat isn't your thing, press Shift+D and it becomes a stegosaurus that knocks failed APs off the ceiling
with its spiked tail, or Shift+S for a sheep wearing an `l34n` name tag. Shift+G brings the goat back.

<p align="center"><img src="docs/img/goatfi-dino.svg" width="49%" alt="Dino mode: a stegosaurus swings its spiked tail, THWACK, and knocks the failed AP off the ceiling toward the dumpster"> <img src="docs/img/goatfi-sheep.svg" width="49%" alt="Sheep mode: a woolly sheep with an l34n name tag yells BAAAAAaaaad as the failed AP lands in the dumpster"></p>

<sub>All screenshots are from <code>--mock</code> mode. <code>scripts/screenshot.py</code> regenerates the goat ones.</sub>

## The checks

For each AP, in order:

1. Is it still visible in the scan?
2. Does it accept the SSID and PSK? (WPA2, WPA3-SAE, transition mode, and open networks with no PSK at all)
3. DHCP: do we get an address, a gateway and DNS servers?
4. ARP to the gateway
5. Ping the gateway. A failure here is only a warning, because plenty of gateways drop ICMP.
6. Is there a captive portal? If the portal is a plain "Accept" or "I agree" page, GoatFi clicks through it and
   keeps going. If it wants a login or an email address, GoatFi says so and stops there.
7. Ping 8.8.8.8
8. A DNS lookup using the DNS server DHCP handed out
9. A DNS lookup against 1.1.1.1
10. An HTTP GET of `http://www.google.com/` that has to come back 200

When something fails, the verdict says where, e.g. `Assoc/PSK: WRONG_KEY` or `DHCP: timeout`. An AP stuck behind
a portal GoatFi can't get through comes out GOOD\* with the reason (you can make that BAD in the config), since
the AP itself did its job.

## Other things it does

GoatFi tests one BSSID per physical AP per band, so 300 APs doesn't turn into 1,800 tests. It figures out each AP's
vendor from the MAC (there's an offline copy of the IEEE OUI list in the repo) and from vendor tags in the beacon.
Cisco, Aruba and Aerohive APs often broadcast their hostname, and when they do you'll see `HALL-B-AP07` instead of
a MAC address.

Walk mode (`a`) is what I use most. It works through the queue and rescans every few APs. Anything new it hears
gets added to the queue, and APs it has already tested keep their results.

If you only care about a handful of SSIDs, give it a CSV of `ssid,psk` pairs. It tests the closest AP for each
one, and `o` moves on to the next closest.

You can limit testing to certain vendors or OUIs.

It uses the normal Linux tools directly: `iw`, `wpa_supplicant`, a DHCP client, `ip`, `arping`, `ping`, `dig`,
`curl`. NetworkManager lets go of the card while you test and gets it back when you quit.

`--mock` runs a pretend venue with some broken APs planted in it. It runs anywhere, macOS included, without root.

## Trying it

On Ubuntu or Debian (the first run installs dependencies, so you need internet once):

```bash
git clone https://github.com/bhnoc/GoatFi.git
cd GoatFi
bash goatfi.sh --mock     # the pretend venue, no root or radio needed
bash goatfi.sh            # the real one; asks for sudo, then which Wi-Fi card, SSID and PSK
```

Anywhere else with Python 3.10+ (mock mode only):

```bash
python3 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/goatfi --mock
```

[docs/GUIDE.md](docs/GUIDE.md) has the rest: the setup wizard, walk mode, CSV mode, keys, the config file,
where results go, and what to do when something won't cooperate.

## Before you point it at a network

GoatFi needs root to drive the Wi-Fi card. It only touches the interface you choose, and it won't take a wired
interface at all. It also won't take the Wi-Fi interface your SSH session is running over, unless you pass
`--force-iface`.

When it exits it kills its own `wpa_supplicant` and DHCP client, removes the routes and rules it added, and gives
the card back to NetworkManager. That includes Ctrl-C, being killed, and losing the SSH session.

PSKs never go into the results files. The setup wizard only saves a PSK to `goatfi.yaml` if you ask it to, and it
writes that file as mode 0600.

Only test networks you have permission to test.

## Helping out

Pull requests are welcome, and so are bug reports and stories about how your venue's Wi-Fi did. Some places to
start: vendors GoatFi doesn't recognize yet, other distros, new checks, and goat improvements.
[CONTRIBUTING.md](CONTRIBUTING.md) explains the setup, and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) shows
how the pieces fit together.

## License

MIT, see [LICENSE](LICENSE). Use it, fork it, ship it at your own events. The vendor list in
`goatfi/data/oui.csv` comes from the public IEEE MA-L registry; `scripts/update_oui.py` refreshes it.
