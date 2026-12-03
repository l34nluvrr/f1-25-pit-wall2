"""Command line entry point:  python -m f1engineer --help"""
from __future__ import annotations

import argparse
import logging
import signal
import socket
import sys
import threading
import webbrowser

from . import __version__
from . import datadir
from .dispatcher import PacketDispatcher
from .engineer import Engineer, EngineerConfig
from .dashboard import DashboardServer, Feed, build_map, build_standings, build_state
from .radio import Radio, RadioConsole
from .strategy import BoxConfig, PitAdvisor
from .tts import INCIDENT, RADIO, ROUTINE, Speaker, SpeechWorker, voice_command
from .stt import (
    SpeechError, VoiceInput, WorkerRecognizer, beep_cue, parse_key, windows_command,
    windows_key_reader,
)
from .printer import CATEGORIES, EngineerPrinter, StatePrinter, TerminalPrinter
from .protocol import PACKET_FORMAT
from .receiver import ReceiverError, TelemetryReceiver
from .tracker import RaceStateTracker

log = logging.getLogger("f1engineer")


def guess_lan_ips() -> list[str]:
    """Best-effort guess of this PC's LAN address(es). Sends no traffic."""
    ips: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # TEST-NET address; connect() on UDP only picks a route
            ips.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="python -m f1engineer",
        description=f"F1 25 UDP telemetry receiver (packet format {PACKET_FORMAT}).")
    p.add_argument("--game", choices=("f1", "gt7"), default="f1",
                   help="which game to listen to (default f1 = F1 25; gt7 = Gran Turismo 7)")
    p.add_argument("--ps-ip", default=None, metavar="IP",
                   help="GT7: the PlayStation's IP address (Settings > Network > View Connection Status). "
                        "With --game f1 and --dashboard it also feeds the page's GT7 view")
    p.add_argument("--gt7-port", type=int, default=33740, help=argparse.SUPPRESS)
    p.add_argument("--gt7-heartbeat-port", type=int, default=33739, help=argparse.SUPPRESS)
    p.add_argument("--bind", "--ip", dest="bind_ip", default="0.0.0.0",
                   help="local IP to listen on (default 0.0.0.0 = all interfaces)")
    p.add_argument("--port", type=int, default=20777,
                   help="UDP port to listen on (default 20777; must match the game)")
    p.add_argument("--source-ip", default=None,
                   help="only accept packets from this IP (e.g. your PS5's address)")
    p.add_argument("--show", default=None, metavar="LIST",
                   help="comma-separated output categories (default: all). "
                        f"Choices: {','.join(CATEGORIES)}")
    p.add_argument("--print-interval", type=float, default=1.0, metavar="SEC",
                   help="minimum seconds between telemetry/lap lines (default 1.0)")
    p.add_argument("--stats-interval", type=float, default=10.0, metavar="SEC",
                   help="seconds between receiver statistics lines (default 10)")
    p.add_argument("--data-dir", default=None, metavar="DIR",
                   help="where learned track maps and DRS zones are saved forever "
                        "(default: a permanent per-user folder that updates never touch)")
    p.add_argument("--no-learn", action="store_true",
                   help="do not learn or save DRS zones")
    p.add_argument("--snapshot-interval", type=float, default=10.0, metavar="SEC",
                   help="seconds between one-line race-state summaries; 0 = off (default 10)")
    p.add_argument("--no-state", action="store_true",
                   help="do not print race-state lines (flags, rules, DRS...)")
    p.add_argument("--show-buttons", action="store_true",
                   help="also print BUTN (button status) events, which can be noisy")
    p.add_argument("--all-overtakes", action="store_true",
                   help="print every OVTK (overtake) event, not just ones involving your car")
    p.add_argument("--no-engineer", action="store_true",
                   help="turn off the 15-second engineer")
    p.add_argument("--engineer-interval", type=float, default=15.0, metavar="SEC",
                   help="seconds of game time between engineer checks (default 15)")
    p.add_argument("--no-analysis", action="store_true",
                   help="hide the ANALYSIS measurement lines; show only ENGINEER lines")
    p.add_argument("--engineer-log", default=None, metavar="FILE",
                   help="also append the engineer's spoken lines to this text file")
    p.add_argument("--gap-any-session", action="store_true",
                   help="analyse the gap to the car behind in practice/qualifying too "
                        "(default: races and sprints only)")
    p.add_argument("--no-box", action="store_true",
                   help="turn off the box (pit stop) calls")
    p.add_argument("--box-any-session", action="store_true",
                   help="give box calls in practice and qualifying too (default: races and sprints only)")
    p.add_argument("--pit-loss", type=float, default=22.0, metavar="SEC",
                   help="seconds a pit stop costs at this track (default 22); no box call if staying out loses less")
    p.add_argument("--no-radio", action="store_true",
                   help="turn off the on-demand radio (typing questions into this window)")
    p.add_argument("--radio-log", default=None, metavar="FILE",
                   help="append radio questions and answers to this text file")
    p.add_argument("--voice", action="store_true",
                   help="ask the radio out loud: hold the push-to-talk key and speak (Windows)")
    p.add_argument("--push-to-talk", default="f9", metavar="KEY",
                   help="key to hold while speaking (default f9)")
    p.add_argument("--voice-culture", default="en-US", metavar="LANG",
                   help="speech recognition language (default en-US)")
    p.add_argument("--no-beep", action="store_true", help="no beeps when the mic opens/closes")
    p.add_argument("--speak", action="store_true",
                   help="the engineer talks through your speakers/headphones (Windows)")
    p.add_argument("--speak-what", default="engineer,incidents,radio,laps,box", metavar="LIST",
                   help="what to say out loud: any of engineer,incidents,radio,laps,box (default all). "
                        "laps = fastest-lap calls: yours ('good job'), or a driver within 3 places of you; "
                        "box = pit stop calls"),

    p.add_argument("--speak-voice", default="", metavar="NAME",
                   help="Windows voice to use (python -m f1engineer.tts --list-voices)")
    p.add_argument("--speak-rate", type=int, default=0, metavar="N",
                   help="speaking speed, -10 (slow) to 10 (fast), default 0")
    p.add_argument("--speak-volume", type=int, default=100, metavar="N",
                   help="speaking volume 0-100, default 100")
    p.add_argument("--dashboard", action="store_true",
                   help="show a live pit-wall web page (open the address it prints)")
    p.add_argument("--dashboard-port", type=int, default=8080, metavar="N",
                   help="port for the dashboard page (default 8080)")
    p.add_argument("--dashboard-lan", action="store_true",
                   help="let phones/tablets on your Wi-Fi open the dashboard too")
    p.add_argument("--open-dashboard", action="store_true",
                   help="open the dashboard in your browser automatically")
    p.add_argument("--quiet", action="store_true",
                   help="no telemetry lines; only status, warnings and statistics")
    p.add_argument("--debug", action="store_true", help="verbose logging")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = p.parse_args(argv)
    if not 0 <= args.port <= 65535:
        p.error("--port must be between 0 and 65535")
    if args.print_interval < 0 or args.stats_interval <= 0 or args.snapshot_interval < 0:
        p.error("intervals must be positive")
    if args.engineer_interval < 1:
        p.error("--engineer-interval must be at least 1 second")
    if args.game == "gt7" and not args.ps_ip:
        p.error("--game gt7 needs --ps-ip <your PlayStation's IP address>")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S", stream=sys.stdout)

    if args.game == "gt7":
        from .gt7app import run_gt7
        return run_gt7(args)

    dispatcher = PacketDispatcher()
    if not args.quiet:
        show = {s.strip() for s in args.show.split(",") if s.strip()} if args.show else None
        try:
            printer = TerminalPrinter(
                show=show, interval=args.print_interval,
                ignore_events=tuple(
                    ([] if args.show_buttons else ["BUTN"])
                    # penalties, retirements and collisions are announced in plain
                    # English by the race-state tracker, so skip the raw event line
                    + ([] if args.no_state else ["PENA", "RTMT", "COLL"])),
                all_overtakes=args.all_overtakes)
        except ValueError as exc:
            log.error("%s", exc)
            return 2
        printer.attach(dispatcher)

    args.data_dir = datadir.resolve(args.data_dir)
    if not args.no_learn:
        log.info("learned tracks are saved in %s (kept across updates)", args.data_dir)
    tracker = RaceStateTracker(args.data_dir, learn_drs=not args.no_learn,
                               snapshot_interval_s=args.snapshot_interval)
    tracker.attach(dispatcher)
    if not args.no_state:
        StatePrinter(show_snapshots=args.snapshot_interval > 0).attach(tracker)

    engineer = engineer_printer = None
    if not args.no_engineer:
        engineer = Engineer(tracker, EngineerConfig(
            interval_s=args.engineer_interval, gap_races_only=not args.gap_any_session))
        engineer.attach(dispatcher)   # after the tracker, so its state is already current
        try:
            engineer_printer = EngineerPrinter(show_analysis=not args.no_analysis,
                                               log_path=args.engineer_log)
        except OSError as exc:
            log.error("cannot open --engineer-log file: %s", exc)
            return 2
        engineer_printer.attach(engineer)

    advisor = None
    if not args.no_box:
        advisor = PitAdvisor(tracker, engineer, BoxConfig(races_only=not args.box_any_session,
                                                           pit_loss_s=args.pit_loss))
        advisor.attach(dispatcher)    # after the tracker and the engineer, so their state is current
        advisor.subscribe(lambda c: print(f"BOX       {c.text}", flush=True))

    radio = radio_console = None
    if not args.no_radio:
        radio = Radio(tracker, advisor)
        radio.attach(dispatcher)
        try:
            radio_console = RadioConsole(radio, sys.stdin, log_path=args.radio_log)
        except OSError as exc:
            log.error("cannot open --radio-log file: %s", exc)
            return 2
        radio_console.start()
        log.info("radio on: type a question here and press Enter (try: gap behind). "
                 "Type 'help' to see what you can ask.")

    voice = recognizer = None
    if args.voice:
        if radio_console is None:
            log.error("--voice needs the radio; remove --no-radio")
            return 2
        try:
            key_is_down = windows_key_reader(parse_key(args.push_to_talk))
            recognizer = WorkerRecognizer(windows_command(args.voice_culture))
        except SpeechError as exc:
            log.error("voice input: %s", exc)
            return 2
        voice = VoiceInput(recognizer, key_is_down, radio_console.ask,
                           driver_names=lambda: tracker.state.names,
                           on_status=lambda s: print(s, flush=True),
                           cue=None if args.no_beep else beep_cue)

        def _start_voice() -> None:      # loading the speech engine takes a few seconds
            try:
                culture = recognizer.open()
            except SpeechError as exc:
                log.error("voice input could not start: %s (typing still works)", exc)
                return
            voice.start()
            log.info("voice on (%s): hold %s, speak, release", culture, args.push_to_talk.upper())

        threading.Thread(target=_start_voice, name="voice-start", daemon=True).start()

    speaker = worker = None
    if args.speak:
        what = {w.strip() for w in args.speak_what.split(",") if w.strip()}
        unknown = what - {"engineer", "incidents", "radio", "laps", "box"}
        if unknown:
            log.error("--speak-what: unknown %s. Choose from engineer,incidents,radio,laps,box",
                      ", ".join(sorted(unknown)))
            return 2
        try:
            worker = SpeechWorker(voice_command(args.speak_voice, args.speak_rate, args.speak_volume))
        except SpeechError as exc:
            log.error("speech output: %s", exc)
            return 2
        speaker = Speaker(worker, on_status=lambda s: print(s, flush=True))
        if "engineer" in what and engineer is not None:
            engineer.subscribe(lambda r: [speaker.say(line, ROUTINE) for line in r.lines])
        if "incidents" in what:
            spoken_kinds = {"penalty", "penalty_other", "retirement", "disqualification",
                            "collision", "red_flag", "safety_car_event", "chequered_flag"}
            tracker.subscribe(lambda c: speaker.say(c.detail, INCIDENT) if c.kind in spoken_kinds
                              else None)
        if "laps" in what:      # your own fastest lap, or one by a driver within 3 places of you
            tracker.subscribe(lambda c: speaker.say(c.detail, INCIDENT)
                              if c.kind in ("fastest_lap", "fastest_lap_near") else None)
        if "box" in what and advisor is not None:
            advisor.subscribe(lambda c: speaker.say(c.text, INCIDENT))
        if "radio" in what and radio_console is not None:
            radio_console.on_answer = lambda q, a: speaker.say(a, RADIO)

        def _start_speaker() -> None:    # loading the voice takes a few seconds
            try:
                name = worker.open()
            except SpeechError as exc:
                log.error("speech output could not start: %s (text still prints)", exc)
                return
            speaker.start()
            log.info("speech on (voice: %s)", name)

        threading.Thread(target=_start_speaker, name="speaker-start", daemon=True).start()

    gt7_state = None
    gt7_client = None
    if args.ps_ip:                      # GT7 beside F1: the dashboard's Live tab switches between them
        from .gt7 import Gt7Client, Gt7Tracker
        gt7_tracker = Gt7Tracker()
        if not args.quiet:
            gt7_tracker.subscribe(lambda m: print(f"GT7       {m.text}", flush=True))
        if speaker is not None:
            gt7_tracker.subscribe(lambda m: speaker.say(m.text, ROUTINE))
        try:
            gt7_client = Gt7Client(args.ps_ip, gt7_tracker.handle, telemetry_port=args.gt7_port,
                                   heartbeat_port=args.gt7_heartbeat_port)
        except OSError as exc:
            log.error("GT7: could not listen on UDP %s (%s); continuing with F1 only", args.gt7_port, exc)
        else:
            threading.Thread(target=gt7_client.run, name="gt7", daemon=True).start()
            gt7_state = lambda: {**gt7_tracker.snapshot(), "enabled": True}      # noqa: E731
            log.info("GT7: asking %s for telemetry too. Click the Live tab twice to switch games.", args.ps_ip)

    dashboard = None
    if args.dashboard:
        if radio_console is None:
            log.error("--dashboard needs the radio; remove --no-radio")
            return 2
        feed = Feed()
        lap_now = lambda: tracker.state.player.lap_number  # noqa: E731
        if engineer is not None:
            engineer.subscribe(lambda r: [feed.add("engineer", line, lap_now()) for line in r.lines])
        incident_kinds = {"penalty", "penalty_other", "retirement", "disqualification", "collision"}
        flag_kinds = {"red_flag", "safety_car_event", "chequered_flag", "yellow_zones"}
        tracker.subscribe(lambda c: feed.add("incident" if c.kind in incident_kinds else "flag",
                                             c.detail, lap_now())
                          if c.kind in incident_kinds | flag_kinds else None)
        tracker.subscribe(lambda c: feed.add("best", c.detail, lap_now())
                          if c.kind in ("fastest_lap", "fastest_lap_near", "fastest_lap_other")
                          else None)
        if advisor is not None:
            advisor.subscribe(lambda c: feed.add("box", c.text, c.lap))
        radio_console.add_answer_hook(lambda q, a: (feed.add("you", q, lap_now()),
                                                    feed.add("radio", a, lap_now())))
        dashboard = DashboardServer(lambda since: build_state(tracker, radio, engineer, feed, since, advisor),
                                    radio_console.ask, get_map=lambda: build_map(tracker),
                                    get_standings=lambda: build_standings(tracker, radio),
                                    get_gt7=gt7_state,
                                    host="0.0.0.0" if args.dashboard_lan else "127.0.0.1",
                                    port=args.dashboard_port)
        try:
            dashboard.start()
        except OSError as exc:
            log.error("%s", exc)
            return 2
        log.info("dashboard: open %s in your browser", dashboard.url)
        if args.dashboard_lan:
            for ip in guess_lan_ips():
                log.info("dashboard on your Wi-Fi (phone/tablet): http://%s:%d", ip, dashboard.port)
        if args.open_dashboard:
            webbrowser.open(dashboard.url)

    receiver = TelemetryReceiver(args.bind_ip, args.port, dispatcher,
                                 source_ip=args.source_ip,
                                 stats_interval_s=args.stats_interval)

    def _shutdown(signum, _frame) -> None:
        log.info("shutting down (signal %s)...", signal.Signals(signum).name)
        receiver.stop()

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):  # SIGBREAK only exists on Windows
        sig = getattr(signal, name, None)
        if sig is not None:
            signal.signal(sig, _shutdown)

    ips = guess_lan_ips()
    if ips:
        log.info("this PC's LAN IP looks like: %s  <- enter this as the UDP IP in F1 25",
                 ", ".join(ips))
    else:
        log.info("could not guess this PC's LAN IP; find it with ipconfig / ip addr")

    try:
        receiver.run()
    except ReceiverError as exc:
        log.error("%s", exc)
        return 2
    finally:
        tracker.close()  # save learned DRS data
        if engineer_printer:
            engineer_printer.close()
        if dashboard:
            dashboard.stop()
        if gt7_client:
            gt7_client.stop()
        if speaker:
            speaker.stop()
        if worker:
            worker.close()
        if voice:
            voice.stop()
        if recognizer:
            recognizer.close()
        if radio_console:
            radio_console.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
