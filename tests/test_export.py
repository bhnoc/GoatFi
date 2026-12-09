import csv
import json
from datetime import datetime, timezone

from goatfi.export import SessionExporter
from goatfi.models import (
    STEP_ORDER, APTestResult, Band, ScanResult, Security, StepId, StepResult, StepStatus, Verdict,
)

PSK = "correct-horse-battery"


def result(verdict=Verdict.GOOD, detail="rtt 3.2ms", bssid="f8:4f:57:11:3c:50"):
    t = ScanResult(bssid=bssid, ssid="ConfCenter", freq_mhz=5180, channel=36, band=Band.GHZ_5,
                   signal_dbm=-51.0, security=Security.WPA2_PSK, vendor="Cisco", ap_name="HALL-A-AP01")
    r = APTestResult(target=t, location="Hall A", verdict=verdict, ip="10.20.0.5", gateway="10.20.0.1",
                     dns_servers=["10.20.0.53"], finished=datetime.now(timezone.utc))
    r.steps = {s: StepResult(s, StepStatus.PASS, detail, 12.34, 1) for s in STEP_ORDER}
    return r


def test_csv_and_jsonl_written_incrementally(tmp_path):
    out = tmp_path / "res" / "nested"
    ex = SessionExporter(out)
    assert ex.csv_path.name.startswith("goatfi-") and ex.csv_path.suffix == ".csv"
    assert ex.jsonl_path.suffix == ".jsonl"
    # header exists before any result
    header = ex.csv_path.read_text().splitlines()[0].split(",")
    assert header == list(result().to_flat_dict().keys())

    ex.write(result())
    # flushed without close
    rows = list(csv.DictReader(ex.csv_path.open()))
    assert len(rows) == 1 and rows[0]["verdict"] == "GOOD" and rows[0]["ap_name"] == "HALL-A-AP01"
    assert rows[0]["assoc_ms"] == "12.3"
    assert "mode" in header and "http_status" in header and "http_detail" in header
    assert header.index("dns_dhcp_status") < header.index("dns_status") < header.index("http_status")

    bad = result(Verdict.BAD)
    bad.failure_reason = "Assoc/PSK: WRONG_KEY"
    ex.write(bad)
    ex.write(result(Verdict.WARN))
    ex.write(result(Verdict.SKIPPED))
    ex.write(result(Verdict.GOOD))
    lines = ex.jsonl_path.read_text().splitlines()
    assert len(lines) == 5
    j = json.loads(lines[1])
    assert j["failure_reason"] == "Assoc/PSK: WRONG_KEY" and j["bssid"] == "f8:4f:57:11:3c:50"
    assert ex.summary() == {"GOOD": 2, "GOOD*": 1, "BAD": 1, "SKIPPED": 1}
    ex.close()


def test_session_name_and_no_psk(tmp_path):
    with SessionExporter(tmp_path, session_name="walk1", redact=[PSK, None]) as ex:
        ex.write(result(detail=f"oops {PSK} leaked"))
    for p in (tmp_path / "walk1.csv", tmp_path / "walk1.jsonl"):
        txt = p.read_text()
        assert PSK not in txt
        assert "***" in txt
    header = (tmp_path / "walk1.csv").read_text().splitlines()[0].lower().split(",")
    assert not any("psk" in h or "password" in h for h in header)


def test_reopen_appends_without_second_header(tmp_path):
    with SessionExporter(tmp_path, session_name="s") as ex:
        ex.write(result())
    with SessionExporter(tmp_path, session_name="s") as ex:
        ex.write(result())
    lines = (tmp_path / "s.csv").read_text().splitlines()
    assert len(lines) == 3 and lines[0].startswith("started,")


def test_partial_steps(tmp_path):
    r = result()
    r.steps = {StepId.SCAN: StepResult(StepId.SCAN, StepStatus.PASS, "-51 dBm")}
    with SessionExporter(tmp_path, session_name="p") as ex:
        ex.write(r)
    row = next(csv.DictReader((tmp_path / "p.csv").open()))
    assert row["scan_status"] == "pass" and row["dhcp_status"] == ""
