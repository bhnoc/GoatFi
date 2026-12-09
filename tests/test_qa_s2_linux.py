"""QA sweep 2 regressions: linux-01 (single retry layer), linux-02 (no resolv.conf DNS), linux-03 (goatfi.sh args)."""
import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

from goatfi.backend import linux as L
from goatfi.backend.base import ProbeOutcome
from goatfi.config import Config
from goatfi.models import Credential
from tests.test_qa_linux import Recorder, rec, _target  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent


def test_timeout_not_retried_by_backend(rec, monkeypatch):
    """The runner owns TIMEOUT retries (cfg.retries); the backend must not stack another one."""
    assert not L.is_transient_assoc_failure("TIMEOUT 15s 2437MHz")
    assert L.is_transient_assoc_failure("ASSOC_REJECT(1) timeout 0.3s")
    b = L.LinuxBackend(Config(iface="wlan0"))
    asyncio.run(b.take_over("wlan0", plan=[]))
    n = []

    async def once(target, cred, timeout_s):
        n.append(1)
        return ProbeOutcome(False, "TIMEOUT 15s 2437MHz")
    monkeypatch.setattr(b, "_associate_once", once)
    o = asyncio.run(b.associate(_target(), Credential("x", "pw"), 15))
    assert len(n) == 1 and "after retry" not in o.detail


def test_fallback_dns_ignores_resolv_conf(rec, monkeypatch, tmp_path):
    rc = tmp_path / "resolv.conf"
    rc.write_text("nameserver 192.168.1.1\n")      # another interface's resolver
    monkeypatch.setattr(L, "RESOLV_CONF", rc)
    monkeypatch.setattr(L.shutil, "which", lambda n: None)
    b = L.LinuxBackend(Config(iface="wlan0"))
    assert asyncio.run(b._fallback_dns()) == []


@pytest.fixture
def sh(tmp_path):
    for n in ("x.csv", "y.csv", "foo.csv"):
        (tmp_path / n).write_text("a,b\n")
    repo = tmp_path / "repo"
    (repo / ".venv/bin").mkdir(parents=True)
    (repo / "goatfi.sh").write_text((ROOT / "goatfi.sh").read_text())
    stub = repo / ".venv/bin/goatfi"
    stub.write_text('#!/bin/sh\nfor a in "$@"; do echo "ARG:$a"; done\n')
    stub.chmod(0o755)
    env = dict(os.environ, PATH=f"{Path(sys.executable).parent}:{os.environ['PATH']}")

    def run(*a):
        r = subprocess.run(["bash", str(repo / "goatfi.sh"), "--mock", *a], cwd=tmp_path, env=env,
                           capture_output=True, text=True)
        return r, [x[4:] for x in r.stdout.splitlines() if x.startswith("ARG:")], tmp_path
    return run


def test_sh_value_flag_with_csv_name_untouched(sh):
    r, args, _ = sh("--location", "foo.csv")
    assert r.returncode == 0 and args == ["--mock", "--location", "foo.csv"]


def test_sh_only_first_bare_csv_is_creds(sh):
    r, args, p = sh("x.csv", "y.csv")
    assert r.returncode == 0
    assert args.count("--csv") == 1 and f"{p}/x.csv" in args


def test_sh_short_config_forms_made_absolute(sh):
    _, a1, p = sh("-c=y.yaml")
    _, a2, _ = sh("-cy.yaml")
    assert a1[-2:] == ["-c", f"{p}/y.yaml"] and a2[-2:] == ["-c", f"{p}/y.yaml"]
