# GoatFi architecture

Python 3.10+, Textual TUI. Linux target; must also run on macOS in `--mock` mode.
Native tools only on Linux: `iw`, `wpa_supplicant`/`wpa_cli`, `ip`, dhcp client
(`dhcpcd`|`dhclient`|`udhcpc`), `arping` (iputils), `ping`, `dig`, `curl`. NO NetworkManager.

## Where things live

| Path | Area | What |
|---|---|---|
| `goatfi/models.py`, `goatfi/backend/base.py`, `goatfi/config.py`, `pyproject.toml`, `goatfi.example.yaml` | core contract | Shared data types, backend interface, config. Prefer additive, optional fields so older configs keep working. |
| `goatfi/backend/scanparse.py` | scan + identify | Parse `iw dev X scan` output (incl. `-u` unknown IEs hex) → ScanResult list |
| `goatfi/backend/identify.py`, `goatfi/data/oui.csv`, `scripts/update_oui.py` | scan + identify | OUI lookup, locally-administered → base MAC, vendor IE fingerprints, AP-name IE extraction (Cisco IE 133, Aruba vendor IE, etc.), wifi gen / width / streams |
| `goatfi/backend/select.py` | scan + identify | Filter (vendors, bands, min RSSI, configured SSIDs, skip 802.1X), group into APGroup by base MAC, pick one BSSID per (group, band, ssid) — strongest |
| `goatfi/backend/linux.py` | test engine | LinuxBackend(Backend): wpa_supplicant ctrl, BSSID pin, SAE/PMF, failure classification, DHCP clients, arping/ping/dig/curl parsing, preflight, teardown, optional MAC randomization |
| `goatfi/backend/mock.py` | test engine | MockBackend(Backend): fake venue of 16 APs across Cisco/Aruba/Ubiquiti/Ruckus/Meraki/Mist, 2.4+5(+6) GHz, realistic delays, a few seeded failures (wrong PSK, DHCP timeout, no internet, gw drops ICMP → warn, captive portal) |
| `goatfi/runner.py` | test engine | TestRunner: for each target run STEP_ORDER, honor retries/timeouts/config toggles, PING_GW fail→WARN when ARP ok and cfg says so, skip remaining after hard fail, always teardown; emits events via callback (see below) |
| `goatfi/export.py` | test engine | Append-as-you-go CSV + JSONL in output_dir, one file pair per session |
| `goatfi/tui/*`, `goatfi/__main__.py` | UI | Textual app, goat animation widget, tables, CLI |
| `tests/test_<module>.py` | tests | pytest, no root, no network |

## Runner event contract

```python
# goatfi/runner.py
class RunnerEvent: ...            # base
@dataclass class TargetStarted(RunnerEvent):  result: APTestResult; index: int; total: int
@dataclass class StepUpdate(RunnerEvent):     result: APTestResult; step: StepResult
@dataclass class TargetFinished(RunnerEvent): result: APTestResult
@dataclass class RunFinished(RunnerEvent):    results: list[APTestResult]; cancelled: bool
@dataclass class LogLine(RunnerEvent):        level: str; message: str

class TestRunner:
    def __init__(self, backend: Backend, cfg: Config, on_event: Callable[[RunnerEvent], None]): ...
    async def run(self, targets: list[ScanResult]) -> list[APTestResult]: ...
    def cancel(self) -> None: ...      # finish current step, teardown, stop
    def skip_current(self) -> None: ...  # abort current target -> verdict SKIPPED, move on
```

`goatfi/backend/select.py`:
```python
def group_aps(scan: list[ScanResult]) -> list[APGroup]: ...
def select_targets(scan: list[ScanResult], cfg: Config) -> list[ScanResult]: ...
def vendors_present(scan: list[ScanResult]) -> list[tuple[str, int]]: ...  # (vendor, count) for filter UI
```

`goatfi/backend/identify.py`:
```python
def identify(results: list[ScanResult]) -> list[ScanResult]: ...  # fills vendor, vendor_source, ap_name, base_mac, wifi_gen...
```
`goatfi/backend/scanparse.py`:
```python
def parse_iw_scan(text: str) -> list[ScanResult]: ...
```
LinuxBackend.scan = run `iw dev <if> scan -u` → parse_iw_scan → identify. MockBackend.scan builds ScanResults directly then calls identify too.

## Verdict rules
GOOD = all enabled steps PASS. GOOD* = no FAIL, at least one WARN. BAD = any FAIL. SKIPPED = 802.1X / user-skip.
PING_GW fail with ARP_GW pass → WARN (configurable). PORTAL failure → WARN (informational).
v2: DNS_DHCP failure → FAIL (WARN if cfg.dhcp_dns_fail_is_warn); HTTP (200 only) failure → FAIL. DNS_DHCP, DNS and HTTP
never stop each other; HTTP/PORTAL are SKIP "no working DNS" only when both DNS steps failed.
Pings: cfg.ping_count (2) requests, cfg.ping_interval_s apart, cfg.ping_wait_s per reply, deadline
count*interval + wait + 0.5 s (capped by timeouts.ping_s). 0 replies → FAIL at once; some lost → WARN. ARP: 2 probes, 2 s.
cfg.retries does not apply to ping/ARP loss; a probe that *errored* (ProbeOutcome.error) gets one quick retry.

## Runner walk mode + nearest mode (WA, v2)

```python
# goatfi/runner.py
class TestRunner:
    async def run(self, targets: list[ScanResult],
                  last_scan: Optional[list[ScanResult]] = None,
                  between_targets: Optional[Callable[[int], Awaitable[None]]] = None,
                  ) -> list[APTestResult]: ...
    def update_visible(self, scan: list[ScanResult]) -> None: ...  # refresh the SCAN-step "still visible" set
```
- `targets` may GROW while the run is in progress: the runner iterates by index
  (`while i < len(targets)`), so the TUI can `targets.append(...)` at any time (keep the same list object).
  `TargetStarted.total` is `len(targets)` at the moment that target starts.
- `between_targets(done_count)` is awaited after EVERY finished target (including the last one, before the
  runner checks whether more targets exist) unless the run was cancelled. `done_count` = targets finished so far.
  The TUI does walk-mode rescans in it: `if cfg.rescan_every and done_count % cfg.rescan_every == 0:
  scan = await backend.scan(); runner.update_visible(scan); targets.extend(new picks)`.
  Exceptions raised by the callback are logged (LogLine "error") and the run continues.
  The callback runs with the radio torn down (between targets), so `backend.scan()` is safe there.
  Cancel during the callback: the callback is not interrupted by the runner; the run stops right after it returns.
- `run(targets)` with no callback behaves exactly as before.

```python
# goatfi/backend/select.py
def nearest_per_ssid(scan, cfg) -> list[ScanResult]          # strongest BSSID per cfg.networks SSID (bands/min_signal/vendors filters, no 802.1X), in cfg.networks order
def others_for_ssid(scan, cfg, ssid, exclude_bssids=()) -> list[ScanResult]  # remaining candidates for that SSID, one per (AP, band), strongest first
def missing_ssids(scan, cfg) -> list[str]                     # cfg.networks SSIDs with no visible BSSID at all (shown as "not visible")
def select_targets(scan, cfg)                                 # == nearest_per_ssid when cfg.mode == "nearest"
```
```python
# goatfi/config.py
def load_creds_csv(path) -> list[Credential]
def apply_creds_csv(cfg, path) -> Config   # cfg.creds_csv = path; cfg.networks = CSV creds (replaces yaml networks); returns cfg
# load_config(): a `creds_csv:` key in the yaml is resolved relative to the yaml file and applied.
```
New step StepId.HTTP (between DNS and PORTAL): Backend.http_get(url, timeout_s) -> ProbeOutcome; PASS only on 200,
30x => FAIL "redirect → <url>". DNS_DHCP now runs before DNS and is a FAIL (unless cfg.dhcp_dns_fail_is_warn) that does
not stop DNS/HTTP from running.
