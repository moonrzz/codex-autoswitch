"""CLI entrypoint for `python -m codex_autoswitch`."""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Optional, Sequence

from .cockpit import CockpitClient, CockpitError, detect_cockpit_mode, mask_email
from .codex_monitor import CodexMonitor
from .config import AppConfig, load_config
from .daemon import AutoSwitchDaemon, configure_logging, run_doctor
from .degradation import (
    CockpitAccessLogAttributor,
    CodexFingerprintProber,
    FingerprintAssetManager,
    ModelDialStatusClient,
)
from .discovery import find_cockpit_cli, find_codex_cli, resolve_codex_home
from .native_continue import NativeContinuer, validate_thread_uuid
from .state import AlreadyRunningError, StateStore


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _fmt_ts(ts: Optional[float]) -> str:
    if not ts:
        return "-"
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%m-%d %H:%M")
    except Exception:
        return str(ts)


def _fmt_pct(val: Optional[float]) -> str:
    if val is None:
        return "-"
    return f"{val:.0f}%"


def _load_app_config(config_arg: Optional[str]) -> AppConfig:
    if config_arg:
        return load_config(Path(config_arg))
    default_path = Path("config.json")
    if default_path.exists():
        return load_config(default_path)
    return load_config(None)


def _print_doctor(report: dict[str, Any], as_json: bool) -> int:
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report.get("ok") else 1

    print("=== codex_autoswitch Doctor (Read-Only) ===")
    for chk in report.get("checks", []):
        mark = "[OK]" if chk.get("ok") else "[FAIL]"
        print(f"  {mark:<6} {chk.get('name')}: {chk.get('detail')}")

    accounts = report.get("accounts", [])
    if accounts:
        print("\nAccounts (cached quotas):")
        print(f"  {'Active':<6} {'Account ID':<40} {'Email':<22} {'Plan':<8} {'5h Rem':<8} {'7d Rem':<8} {'5h Reset'}")
        for acc in accounts:
            q = acc.get("quota") or {}
            active_mark = "*" if acc.get("active") else ""
            print(
                f"  {active_mark:<6} {str(acc.get('id', '')):<40} {str(acc.get('email', '')):<22} "
                f"{str(acc.get('plan') or '-'):<8} {_fmt_pct(q.get('hourly_remaining')):<8} "
                f"{_fmt_pct(q.get('weekly_remaining')):<8} {_fmt_ts(q.get('hourly_reset_at'))}"
            )

    threads = report.get("recent_threads", [])
    if threads:
        latest = threads[0]
        print("\nLatest user thread:")
        print(
            f"  id={latest.get('thread_id')} running={latest.get('is_running')} "
            f"5h_used={_fmt_pct(latest.get('primary_used_percent'))} cwd={latest.get('cwd')}"
        )

    pids = report.get("pids") or {}
    print(
        f"\nRunning Codex PIDs: desktop={pids.get('desktop_pids', [])}, "
        f"app_server={pids.get('app_server_pids', [])}"
    )
    print(f"Overall: {'READY' if report.get('ok') else 'NEEDS ATTENTION'}")
    return 0 if report.get("ok") else 1


def _cmd_doctor(args: argparse.Namespace) -> int:
    config = _load_app_config(args.config)
    report = run_doctor(config)
    return _print_doctor(report, as_json=bool(args.json))


def _cmd_status(args: argparse.Namespace) -> int:
    config = _load_app_config(args.config)
    report = run_doctor(config)

    state_file = Path(config.state_path) if config.state_path else Path("data/state.json")
    state_summary: dict[str, Any] = {}
    if state_file.exists():
        try:
            state_summary = StateStore(state_file).get_summary()
        except Exception as exc:
            state_summary = {"error": str(exc)}

    payload = {
        "cockpit": report.get("cockpit", {}),
        "accounts": report.get("accounts", []),
        "recent_threads": report.get("recent_threads", []),
        "pids": report.get("pids", {}),
        "state": state_summary,
    }

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    ck = payload["cockpit"]
    print("=== codex_autoswitch Status (Read-Only) ===")
    print(
        f"Codex Desktop: running={ck.get('running')} "
        f"bound={ck.get('bound_account_id') or '-'} mode={ck.get('launch_mode') or '-'}"
    )

    accounts = payload["accounts"]
    if accounts:
        print("\nAccount Pool (cached):")
        print(f"  {'Cur':<4} {'Account ID':<40} {'Email':<22} {'5h Rem':<8} {'7d Rem':<8} {'Status'}")
        for acc in accounts:
            q = acc.get("quota") or {}
            cur = "*" if acc.get("active") else ""
            print(
                f"  {cur:<4} {str(acc.get('id', '')):<40} {str(acc.get('email', '')):<22} "
                f"{_fmt_pct(q.get('hourly_remaining')):<8} {_fmt_pct(q.get('weekly_remaining')):<8} "
                f"{q.get('status', '-')}"
            )

    threads = payload["recent_threads"]
    if threads:
        print("\nRecent User Threads:")
        for th in threads[:3]:
            print(
                f"  {th.get('thread_id')} | running={th.get('is_running')} | "
                f"5h_used={_fmt_pct(th.get('primary_used_percent'))} | updated={_fmt_ts(th.get('updated_at'))}"
            )

    print("\nDaemon State:")
    if not state_summary:
        print("  (no switch history recorded yet)")
    else:
        for key, value in state_summary.items():
            if key in ("processed_turn_keys", "processed_turns"):
                print(f"  {key}: {len(value) if isinstance(value, (list, set, dict)) else value}")
            else:
                print(f"  {key}: {value}")
    return 0


def _cmd_watch(args: argparse.Namespace) -> int:
    config = _load_app_config(args.config)
    logger = configure_logging(Path(config.log_path) if config.log_path else None, verbose=bool(args.verbose))
    daemon = AutoSwitchDaemon(config, logger=logger)
    if args.once:
        res = daemon.run_once(dry_run=bool(args.dry_run))
        if res is not None:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            logger.info("Single scan complete: no action needed.")
        return 0
    try:
        daemon.run_forever(dry_run=bool(args.dry_run))
        return 0
    except AlreadyRunningError:
        return 2


def _cmd_switch(args: argparse.Namespace) -> int:
    config = _load_app_config(args.config)
    logger = configure_logging(Path(config.log_path) if config.log_path else None, verbose=bool(args.verbose))
    daemon = AutoSwitchDaemon(config, logger=logger)
    result = daemon.manual_switch_and_continue(
        thread_id=args.thread,
        target_account_id=args.to,
        dry_run=bool(args.dry_run),
        send_continue=not bool(args.no_continue),
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    cont = result.get("continue_result")
    if isinstance(cont, dict) and not cont.get("success", True):
        return 1
    return 0


def _cmd_wake(args: argparse.Namespace) -> int:
    config = _load_app_config(args.config)
    logger = configure_logging(None, verbose=bool(args.verbose))
    thread_id = validate_thread_uuid(args.thread)

    codex_cli = find_codex_cli(config.codex_cli_path)
    if codex_cli is None:
        raise FileNotFoundError("Could not locate codex.exe; install Codex Desktop or set codex_cli_path")

    monitor = CodexMonitor(resolve_codex_home(config.codex_home))
    continuer = NativeContinuer(
        codex_cli=codex_cli,
        monitor=monitor,
        config=config,
        logger=logger,
    )

    rollout_path: Optional[Path] = None
    previous_turn_id: Optional[str] = None
    for th in monitor.list_recent_user_threads(limit=20):
        if th.thread_id.lower() == thread_id:
            rollout_path = th.rollout_path
            previous_turn_id = th.last_turn_id
            break

    res = continuer.continue_thread(
        thread_id=thread_id,
        rollout_path=rollout_path,
        previous_turn_id=previous_turn_id,
        since_epoch=time.time(),
        dry_run=bool(args.dry_run),
        prompt=args.message,
        focus=bool(args.focus) if args.focus else None,
    )
    print(json.dumps(asdict(res), ensure_ascii=False, indent=2))
    return 0 if res.success else 1


def _cmd_probe(args: argparse.Namespace) -> int:
    config = _load_app_config(args.config)
    logger = configure_logging(None, verbose=bool(args.verbose))
    codex_cli = find_codex_cli(config.codex_cli_path)
    if codex_cli is None:
        raise FileNotFoundError("Could not locate codex.exe; install Codex Desktop or set codex_cli_path")

    state_file = Path(config.state_path) if config.state_path else Path("data/state.json")
    cache_dir = state_file.parent / "fingerprint"
    asset_mgr = FingerprintAssetManager(cache_dir, logger=logger)
    prober = CodexFingerprintProber(
        codex_cli=codex_cli,
        asset_manager=asset_mgr,
        codex_home=resolve_codex_home(config.codex_home),
        logger=logger,
    )
    target_model = str(args.model or config.degradation_target_model or "gpt-6.3-astra").strip()
    effort = str(args.effort or config.degradation_reasoning_effort or "low").strip().lower()

    mode_st = detect_cockpit_mode(resolve_codex_home(config.codex_home))
    use_gateway = bool(args.via_gateway) or (mode_st.mode == "api_gateway")

    if use_gateway:
        attributor = CockpitAccessLogAttributor(logger=logger)
        max_rounds = max(2, int(args.max_rounds or 6))
        goal = None if args.sweep else 1
        evicted_ids: list[str] = []
        cockpit_cli = find_cockpit_cli(config.cockpit_cli_path)
        cockpit_client = CockpitClient(cockpit_cli) if (cockpit_cli is not None and cockpit_cli.exists()) else None

        def _on_scored(aid: str, rec: dict[str, Any]) -> None:
            if not args.no_save:
                try:
                    StateStore(state_file).record_account_health(aid, rec)
                except Exception as exc:
                    logger.warning("Failed to persist account health: %s", exc)
            if (
                rec.get("verdict") == "mismatch"
                and cockpit_client is not None
                and config.api_pool_auto_sync
                and config.api_pool_remove_excluded
                and not args.no_save
            ):
                try:
                    members = cockpit_client.list_api_service_members()
                    if aid in set(members):
                        cockpit_client.remove_api_service_members([aid])
                        evicted_ids.append(aid)
                except Exception as exc:
                    logger.warning("Failed to auto-evict %s from API pool: %s", aid, exc)

        sweep_res = prober.probe_via_api_gateway(
            attributor,
            target_model=target_model,
            reasoning_effort=effort,
            source="cli_api_gateway",
            max_rounds=max_rounds,
            target_accounts_goal=goal,
            on_account_scored=_on_scored,
        )
        scored_map = sweep_res.get("scored_accounts") or {}
        if args.json:
            print(
                json.dumps(
                    {"mode": "api_gateway", "evicted_from_api_pool": evicted_ids, **sweep_res},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"=== Codex API Gateway Degradation Probe ({target_model}) ===")
            print(
                f"  Rounds:    {sweep_res.get('rounds_sent', 0)} sent | "
                f"attributed={sweep_res.get('attributed_turns', 0)} | "
                f"scored={len(scored_map)}"
            )
            for aid, rec in scored_map.items():
                print(
                    f"  - {aid}: verdict={rec.get('verdict')} top1={rec.get('predicted_label') or '-'} "
                    f"rank={rec.get('target_rank')} upstream={rec.get('gateway_upstream_model') or '-'} "
                    f"probes={rec.get('probes_used')}/{rec.get('probes_sent')}"
                )
            if evicted_ids:
                print(f"  Auto-Evicted from API Pool: {', '.join(evicted_ids)}")
            if sweep_res.get("stop_reason"):
                print(f"  Note:      {sweep_res.get('stop_reason')}")
        if not scored_map:
            return 1
        if any(r.get("verdict") == "mismatch" for r in scored_map.values()):
            return 2
        return 0

    bound_id: Optional[str] = None
    cockpit_cli = find_cockpit_cli(config.cockpit_cli_path)
    if cockpit_cli is not None and cockpit_cli.exists():
        try:
            bound_id = CockpitClient(cockpit_cli).codex_status().bound_account_id
        except Exception:
            bound_id = None

    result = prober.probe_current_account(
        target_model=target_model,
        reasoning_effort=effort,
        source="cli_manual",
    )
    if bound_id and not args.no_save:
        try:
            StateStore(state_file).record_account_health(bound_id, result)
        except Exception as exc:
            logger.warning("Failed to persist account health: %s", exc)

    if args.json:
        print(json.dumps({"account_id": bound_id, "health": result}, ensure_ascii=False, indent=2))
    else:
        print(f"=== Codex Degradation Fingerprint Check ({target_model}) ===")
        print(f"  Account:   {bound_id or '(unknown)'}")
        print(f"  Verdict:   {result.get('verdict')} (target_rank={result.get('target_rank')})")
        print(f"  Top-1:     {result.get('predicted_label') or '-'} (margin={result.get('margin')})")
        print(
            f"  Probes:    {result.get('probes_used')}/{result.get('probes_sent')} valid | "
            f"tokens={result.get('output_tokens')} | elapsed={result.get('elapsed_sec')}s"
        )
        top = result.get("top_candidates") or []
        if top:
            print("  Top-3:")
            for idx, item in enumerate(top[:3], 1):
                print(f"    #{idx} {item.get('label')} (score={item.get('score')}, p={item.get('probability')})")
        if result.get("error"):
            print(f"  Note:      {result.get('error')}")
    return 0 if result.get("verdict") in ("match", "near") else (2 if result.get("verdict") == "mismatch" else 1)


def _cmd_gui(args: argparse.Namespace) -> int:
    from .gui.app import run_desktop_app

    cfg_path = Path(args.config) if args.config else Path("config.json")
    return run_desktop_app(config_path=cfg_path, debug=bool(args.debug))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m codex_autoswitch",
        description="Zero-proxy Codex Desktop auto-switch and native continuation tool (Plan B).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--config", default=None, help="Path to config.json")
        p.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")

    p_doc = sub.add_parser("doctor", help="Read-only environment & account diagnostics")
    _add_common(p_doc)
    p_doc.add_argument("--json", action="store_true", help="Output JSON")
    p_doc.set_defaults(func=_cmd_doctor)

    p_status = sub.add_parser("status", help="Read-only live status of accounts, threads, and daemon state")
    _add_common(p_status)
    p_status.add_argument("--json", action="store_true", help="Output JSON")
    p_status.set_defaults(func=_cmd_status)

    p_watch = sub.add_parser("watch", help="Start passive watcher daemon")
    _add_common(p_watch)
    p_watch.add_argument("--dry-run", action="store_true", help="Simulate switch & continuation without modifying state")
    p_watch.add_argument("--once", action="store_true", help="Run a single scan cycle and exit")
    p_watch.set_defaults(func=_cmd_watch)

    p_switch = sub.add_parser("switch", help="Manual one-shot account switch + optional native continue")
    _add_common(p_switch)
    p_switch.add_argument("--thread", default=None, help="Target thread UUID (defaults to latest user thread)")
    p_switch.add_argument("--to", default=None, help="Target Cockpit account ID (defaults to best candidate)")
    p_switch.add_argument("--dry-run", action="store_true", help="Simulate without switching or queueing")
    p_switch.add_argument("--no-continue", action="store_true", help="Switch account only without sending continue")
    p_switch.set_defaults(func=_cmd_switch)

    p_wake = sub.add_parser("wake", help="Standalone test of native codex queue + codex://threads/wake/<UUID>")
    _add_common(p_wake)
    p_wake.add_argument("--thread", required=True, help="Target thread UUID")
    p_wake.add_argument("--message", default=None, help="Message to enqueue (defaults to config.continue_prompt)")
    p_wake.add_argument("--focus", action="store_true", help="Also open codex://threads/<UUID> to focus window")
    p_wake.add_argument("--dry-run", action="store_true", help="Simulate without writing queue or opening URI")
    p_wake.set_defaults(func=_cmd_wake)

    p_probe = sub.add_parser("probe", help="Run local offline degradation fingerprint probe (auto-supports API gateway mode)")
    _add_common(p_probe)
    p_probe.add_argument("--model", default=None, help="Target model slug (defaults to config.degradation_target_model)")
    p_probe.add_argument("--effort", default=None, help="Reasoning effort for probe (default: low)")
    p_probe.add_argument("--via-gateway", action="store_true", help="Force non-disruptive probe via Cockpit local API gateway + SQLite attribution")
    p_probe.add_argument("--sweep", action="store_true", help="In API gateway mode, sweep multiple accounts up to --max-rounds")
    p_probe.add_argument("--max-rounds", type=int, default=6, help="Max probe rounds in API gateway mode (default: 6)")
    p_probe.add_argument("--no-save", action="store_true", help="Do not persist result to state.json")
    p_probe.add_argument("--json", action="store_true", help="Output JSON")
    p_probe.set_defaults(func=_cmd_probe)

    p_gui = sub.add_parser("gui", help="Launch Windows Desktop Application (WebView2 + System Tray)")
    _add_common(p_gui)
    p_gui.add_argument("--debug", action="store_true", help="Enable WebView2 developer tools")
    p_gui.set_defaults(func=_cmd_gui)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    _ensure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ValueError, FileNotFoundError, CockpitError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
