"""GoatFi CLI: `goatfi [-c cfg.yaml] [--mock] [--headless] ...`"""
from __future__ import annotations

import argparse
import asyncio
import csv
import os
import sys
from typing import Optional

from goatfi.config import Config, apply_creds_csv, load_config, normalize_oui


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="goatfi",
        description="GoatFi: walk a venue and validate SSID/PSK + connectivity on every AP, with a goat.",
    )
    p.add_argument("-c", "--config", help="YAML config (see goatfi.example.yaml)")
    p.add_argument("--mock", action="store_true", help="fake venue, no radio needed (works on macOS)")
    p.add_argument("--iface", help="wireless interface (overrides config)")
    p.add_argument("--vendor", action="append", default=[],
                   help="only test these vendors; repeatable or comma list (overrides config)")
    p.add_argument("--oui", action="append", default=[],
                   help="only test APs whose base-MAC OUI is one of these (aa:bb:cc); repeatable or comma list")
    p.add_argument("--location", help="location label recorded with each result")
    p.add_argument("--wizard", action="store_true",
                   help="run the interactive setup (SSID, vendors/OUIs, PSK) even with a config; "
                        "it is automatic when no networks are configured")
    p.add_argument("--all", action="store_true", help="scan and run all targets immediately")
    p.add_argument("--seed", type=int, default=None, help="mock venue random seed")
    p.add_argument("--headless", action="store_true",
                   help="no TUI: scan, select, run, print a summary table and exit")
    p.add_argument("--csv", metavar="PATH",
                   help="ssid,psk CSV of networks to test; implies --mode nearest (strongest AP per SSID)")
    p.add_argument("--mode", choices=["survey", "nearest"],
                   help="survey: every AP (one per AP/band); nearest: only the strongest AP per SSID")
    p.add_argument("--rescan-every", type=int, metavar="N",
                   help="walk mode: rescan after every N targets (0 = only when the queue is empty)")
    p.add_argument("--try-others", type=int, metavar="N", default=0,
                   help="nearest mode: also test up to N more APs per SSID (next strongest)")
    p.add_argument("--theme", choices=["goat", "dino", "sheep"], default=None,
                   help="start as a stegosaurus (dino) or a sheep; in the TUI shift+D / shift+S / shift+G "
                        "switch any time")
    p.add_argument("--force-iface", action="store_true",
                   help="take over the Wi-Fi interface even if your SSH session runs over it")
    return p


def build_config(args: argparse.Namespace) -> Config:
    cfg = load_config(args.config)
    for c in cfg.networks:           # YAML `psk: 12345678` loads as int; PSKs/SSIDs are always text
        c.ssid = str(c.ssid)
        if c.psk is not None and not isinstance(c.psk, str):
            c.psk = str(c.psk)
    if args.iface:
        cfg.iface = args.iface
    vendors = [v.strip() for item in args.vendor for v in item.split(",") if v.strip()]
    if vendors:
        cfg.vendors = vendors
    ouis = [normalize_oui(o) for item in args.oui for o in item.split(",") if o.strip()]
    if ouis:
        cfg.ouis = ouis
    if args.location is not None:
        cfg.location = args.location
    csv_path = getattr(args, "csv", None)
    if csv_path:
        apply_creds_csv(cfg, csv_path)
    mode = getattr(args, "mode", None)
    if mode:
        cfg.mode = mode
    elif csv_path or (cfg.creds_csv and not _yaml_has_key(args.config, "mode")):
        cfg.mode = "nearest"           # a CSV of credentials means: nearest AP per SSID
    if getattr(args, "rescan_every", None) is not None:
        cfg.rescan_every = max(0, args.rescan_every)
    return cfg


def _yaml_has_key(path: Optional[str], key: str) -> bool:
    if not path:
        return False
    try:
        import yaml
        from pathlib import Path
        return key in (yaml.safe_load(Path(path).read_text()) or {})
    except Exception:  # noqa: BLE001
        return False


def networks_missing_psk(path: Optional[str]) -> list[str]:
    """SSIDs listed in the YAML without a 'psk' key (the wizard saved them without the PSK)."""
    if not path:
        return []
    try:
        import yaml
        from pathlib import Path
        data = yaml.safe_load(Path(path).read_text()) or {}
        return [n.get("ssid", "?") for n in data.get("networks") or [] if isinstance(n, dict) and "psk" not in n]
    except Exception:  # noqa: BLE001
        return []


def wants_wizard(args: argparse.Namespace, cfg: Config) -> bool:
    """Setup wizard: forced with --wizard; automatic when no networks are configured (also in
    --mock, so it can be rehearsed) or when the config left a PSK out."""
    return bool(args.wizard or not cfg.networks or networks_missing_psk(args.config))


def make_backend(cfg: Config, mock: bool, seed: Optional[int]):
    if mock:
        from goatfi.backend.mock import MockBackend
        return MockBackend(cfg, seed=seed)
    from goatfi.backend.linux import LinuxBackend
    return LinuxBackend(cfg)


# ── headless ──────────────────────────────────────────────────────────────
async def run_headless(cfg: Config, backend, mock: bool, wizard: bool = False,
                       pick_iface: bool = False, try_others: int = 0, theme: str = "goat") -> int:
    from rich.console import Console
    from rich.table import Table
    from rich.text import Text

    from goatfi.backend.select import select_targets
    from goatfi.models import STEP_ORDER, Verdict
    from goatfi.runner import LogLine, StepUpdate, TargetFinished, TargetStarted, TestRunner
    from goatfi.tui.app import exporter_paths, exporter_write, make_exporter
    from goatfi.tui.goat import creature
    from goatfi.tui.quips import QuipPicker
    from goatfi.tui.widgets import band_text, signal_bars, status_icon, step_short, verdict_badge

    import shutil
    con = Console(width=max(shutil.get_terminal_size((160, 40)).columns, 200))
    quips = QuipPicker(theme=theme)
    emoji = creature(theme).emoji
    taken = False
    if wizard and not sys.stdin.isatty():       # fail before touching the interface
        con.print("[bold red]Setup needs a terminal (stdin is not one): pass -c goatfi.yaml with "
                  "networks and PSKs (see goatfi.example.yaml), or --csv creds.csv, and drop --wizard.[/]")
        return 2
    try:
        name = backend.iface
        if pick_iface:
            from goatfi.tui.ifaces import preferred_index, prompt_iface
            ifaces = await backend.list_interfaces()
            if not ifaces:
                con.print("[bold red]No Wi-Fi interfaces found.[/]")
                return 2
            if sys.stdin.isatty():
                w = prompt_iface(ifaces, con)
                if w is None:
                    return 1
            else:
                w = next((i for i in ifaces if i.name == cfg.iface), None)
                if w is None and ifaces:
                    w = ifaces[preferred_index(ifaces)]
                if w is None or w.default_route:
                    con.print("[bold red]No terminal to ask which Wi-Fi interface to use: pass --iface IF.[/]")
                    return 2
                con.print(f"[dim]no terminal to ask: using {w.name} (pass --iface to choose)[/]")
            name = w.name
        for ln in await backend.take_over(name):
            con.print(Text(f"takeover: {ln}", style="dim"))
        taken = True
        con.print(Text.assemble((f" {emoji} GoatFi ", "bold black on #ffd54f"), "  ",
                                (" MOCK " if mock else " LIVE ", "bold white on #7c4dff" if mock else "bold white on red"),
                                f"  iface {backend.iface}  location {cfg.location or '-'}"))
        issues = await backend.preflight()
        for i in issues:
            style = "bold red" if i.severity == "error" else "yellow"
            con.print(f"[{style}]{i.severity.upper()}[/] {i.message}" + (f"  [cyan]↳ {i.fix_hint}[/]" if i.fix_hint else ""))
        if any(i.severity == "error" for i in issues) and not mock:
            con.print("[bold red]Preflight failed; fix the errors above (or use --mock).[/]")
            return 2

        # in wizard mode the PSKs aren't known yet: create the exporter after setup so it redacts them
        exporter = None if wizard else make_exporter(cfg)
        if exporter is not None:
            con.print(f"[dim]export → {', '.join(exporter_paths(exporter)) or cfg.output_dir}[/]")
        elif not wizard:
            con.print("[yellow]export module unavailable: results will not be saved[/]")

        with con.status("[cyan]scanning… " + quips.pick("scanning")):
            scan = await backend.scan()
        if wizard:
            from goatfi.tui.wizard import apply_result, prompt_wizard, save_config
            res = prompt_wizard(cfg, scan, con)
            if res is None:
                con.print("[yellow]Setup cancelled.[/]")
                return 1
            apply_result(cfg, res)
            if res.save_path:
                p = save_config(cfg, res.save_path, res.include_psk)
                con.print(f"[dim]config saved to {p} (0600)[/]")
        if exporter is None and wizard:
            exporter = make_exporter(cfg)
            if exporter is not None:
                con.print(f"[dim]export → {', '.join(exporter_paths(exporter))}[/]")
        nearest = cfg.mode == "nearest"
        if nearest:
            from goatfi.tui.app import nearest_candidates
            targets = nearest_candidates(scan, cfg, {}, try_others)
        else:
            targets = select_targets(scan, cfg)
        con.print(f"scan: {len(scan)} BSSIDs → [bold]{len(targets)}[/] targets"
                  + (" (nearest AP per SSID" + (f" + up to {try_others} more" if try_others else "") + ")"
                     if nearest else ""))
        if not targets and not nearest:
            con.print("[yellow]No targets matched (check networks / vendors / bands / min_signal_dbm).[/]")
            return 1

        def on_event(ev) -> None:
            if isinstance(ev, TargetStarted):
                t = ev.result.target
                con.print(f"[bold cyan][{ev.index + 1}/{ev.total}][/] {t.label} "
                          f"[dim]{t.vendor or '?'} {t.band.value}G ch{t.channel} {t.signal_dbm:.0f}dBm[/]")
            elif isinstance(ev, StepUpdate):
                pass
            elif isinstance(ev, TargetFinished):
                r = ev.result
                if exporter is not None:
                    try:
                        exporter_write(exporter, r)
                    except Exception as e:  # noqa: BLE001
                        con.print(f"[red]export failed: {e!r}[/]")
                q = {Verdict.GOOD: "pass", Verdict.WARN: "warn", Verdict.BAD: "fail"}.get(r.verdict, "idle")
                line = Text("    ")
                line.append_text(verdict_badge(r.verdict))
                if r.failure_reason:
                    line.append(f" {r.failure_reason}", style="#ff8a80")
                line.append(f"  {emoji} {quips.pick(q)}", style="italic #ffd54f")
                con.print(line)
            elif isinstance(ev, LogLine) and ev.level in ("warn", "warning", "error"):
                con.print(f"[dim]{ev.level}: {ev.message}[/]")

        runner = TestRunner(backend, cfg, on_event)
        results = await runner.run(targets, last_scan=scan) if targets else []

        if nearest:
            con.print(nearest_table(cfg, scan, results))
        tbl = Table(title="GoatFi results", header_style="bold #ffd54f", border_style="#30363d")
        for col in ("Location", "SSID", "AP", "Vendor", "Band", "Ch", "Signal"):
            tbl.add_column(col, no_wrap=True)
        for sid in STEP_ORDER:
            tbl.add_column(step_short(sid), justify="center", no_wrap=True, min_width=3)
        tbl.add_column("Verdict", no_wrap=True)
        tbl.add_column("Reason", overflow="fold", min_width=36)
        for r in results:
            t = r.target
            tbl.add_row(r.location or "-", Text(t.ssid), t.label, t.vendor or "?", band_text(t.band), str(t.channel),
                        signal_bars(t.signal_dbm),
                        *[status_icon(r.steps[s].status if s in r.steps else None) for s in STEP_ORDER],
                        verdict_badge(r.verdict), r.failure_reason or "")
        if results:
            con.print(tbl)
        counts = {v: sum(1 for r in results if r.verdict == v) for v in Verdict}
        con.print(Text.assemble(
            (f" GOOD {counts[Verdict.GOOD]} ", "bold black on #00e676"), " ",
            (f" GOOD* {counts[Verdict.WARN]} ", "bold black on #ffd600"), " ",
            (f" BAD {counts[Verdict.BAD]} ", "bold white on #d50000"), " ",
            (f" SKIPPED {counts[Verdict.SKIPPED]} ", "bold white on #616161"),
            (f"   {emoji} " + quips.pick("done"), "italic #ffd54f")))
        if exporter is not None and callable(getattr(exporter, "close", None)):
            exporter.close()
        return 1 if counts[Verdict.BAD] else 0
    finally:
        if taken:
            await backend.close()
        for ln in await backend.release():
            con.print(Text(f"release: {ln}", style="dim"))


def nearest_table(cfg: Config, scan, results):
    """Per-SSID summary for nearest mode: SSID, AP tested, signal, verdict, reason."""
    from rich.table import Table
    from rich.text import Text

    from goatfi.backend.select import missing_ssids
    from goatfi.tui.widgets import signal_bars, verdict_badge

    by: dict[str, list] = {}
    for r in results:
        by.setdefault(r.target.ssid, []).append(r)
    missing = set(missing_ssids(scan, cfg))
    tbl = Table(title="GoatFi — nearest AP per SSID", header_style="bold #ffd54f", border_style="#30363d")
    for col in ("SSID", "Nearest AP", "Signal", "Verdict", "Reason"):
        tbl.add_column(col, no_wrap=col != "Reason", overflow="fold")
    for ssid in dict.fromkeys(c.ssid for c in cfg.networks):
        rs = by.get(ssid, [])
        if not rs:
            why = "not visible" if ssid in missing else "no AP passed the filters (band / min signal / vendor)"
            tbl.add_row(Text(ssid, style="bold"), Text("—", style="#757575"), Text("—", style="#757575"),
                        Text(" NOT VISIBLE " if ssid in missing else " — ", style="bold #ffffff on #424242"),
                        Text(why, style="#ff8a80"))
            continue
        for i, r in enumerate(rs):
            t = r.target
            tbl.add_row(Text(ssid if i == 0 else "", style="bold"),
                        Text(f"{t.label} {t.band.value}G ch{t.channel}", style="#69f0ae" if i == 0 else "#b0bec5"),
                        signal_bars(t.signal_dbm), verdict_badge(r.verdict),
                        Text(r.failure_reason or "", style="#ff8a80"))
    return tbl


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.mock and not sys.platform.startswith("linux"):
        print(f"GoatFi drives real Wi-Fi hardware with Linux tools (iw, wpa_supplicant), "
              f"and this is {sys.platform}.\nTry the fake venue instead:  goatfi --mock"
              + (f" -c {args.config}" if args.config else ""), file=sys.stderr)
        return 2
    try:
        cfg = build_config(args)
    except KeyError as e:
        print(f"config error: a network entry is missing {e} (each needs 'ssid')", file=sys.stderr)
        return 2
    except (OSError, ValueError, TypeError, csv.Error) as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001  (yaml.YAMLError and friends)
        if type(e).__module__.split(".")[0] != "yaml":
            raise
        print(f"config error: invalid YAML in {args.config}: {e}", file=sys.stderr)
        return 2
    wizard = wants_wizard(args, cfg)
    if not args.headless and not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("GoatFi's TUI needs a terminal (stdin and stdout must be a tty): "
              "use --headless, or ssh with -t.", file=sys.stderr)
        return 2
    pick_iface = not args.iface          # step 0 unless --iface was given on the command line
    backend = make_backend(cfg, args.mock, args.seed)
    if args.force_iface and hasattr(backend, "allow_ssh_iface"):
        backend.allow_ssh_iface = True
    _install_release_handlers(backend)

    if args.headless:
        try:
            return asyncio.run(run_headless(cfg, backend, args.mock, wizard=wizard, pick_iface=pick_iface,
                                            try_others=args.try_others, theme=args.theme or "goat"))
        except KeyboardInterrupt:
            backend.release_sync()
            return 130

    from goatfi.tui.app import GoatFiApp
    app = GoatFiApp(cfg, backend, mock=args.mock, auto_all=args.all, wizard=wizard, pick_iface=pick_iface,
                    try_others=args.try_others, creature=args.theme or "goat")
    try:
        app.run()
    finally:
        if not app.closed:
            if app.iface_ready:
                try:
                    asyncio.run(backend.close())
                except Exception:
                    pass
        for ln in backend.release_sync():     # no-op if the app already released
            print(f"release: {ln}")
    return 0


def _install_release_handlers(backend) -> None:
    """Terminal closed / killed: give the interface back before dying."""
    import signal

    def handler(signum, _frame):
        try:
            backend.release_sync()
        finally:
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)

    for sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass


if __name__ == "__main__":
    sys.exit(main())
