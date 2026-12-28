"""Typer entry point for the standalone eSCL producer."""

import signal
import threading
from pathlib import Path
from typing import Annotated

import typer

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.escl_protocol import parse_region, stop_signals_blocked
from iceshelf_capture.escl_pull import escl_pull_report, report_exit_code, stopped
from iceshelf_capture.escl_queue import QUEUE_LOCK_MESSAGE, result_line, run_queue
from iceshelf_capture.escl_stop import StopRequest
from iceshelf_capture.models_escl import EsclReport


def register(app: typer.Typer) -> None:
    from iceshelf_capture.cli import IsolationOption, _isolation, _json, _report, _run

    @app.command("escl-pull")
    def command(
        device_url: Annotated[
            str, typer.Argument(help="HTTPS device URL (configured pin required).")
        ],
        spool: Annotated[Path, typer.Argument(help="Existing intake spool directory.")],
        state: Annotated[
            Path, typer.Option("--state", help="Existing private adapter state directory.")
        ],
        pin: Annotated[str, typer.Option("--pin", help="SHA-256 certificate pin; no TOFU.")],
        duplex: Annotated[bool, typer.Option("--duplex/--simplex")] = False,
        resolution: Annotated[
            int, typer.Option(help="Resolution: 100, 200, 300 or 600 dpi.")
        ] = 300,
        color: Annotated[str, typer.Option(help="Color: grayscale, rgb or bw.")] = "grayscale",
        timeout: Annotated[float, typer.Option(help="Request timeout in seconds.")] = 10,
        document_timeout: Annotated[
            float, typer.Option(help="NextDocument timeout in seconds.")
        ] = 300,
        poll_interval: Annotated[
            float, typer.Option(help="Status polling interval in seconds.")
        ] = 1,
        max_attempts: Annotated[
            int, typer.Option(help="Maximum attempts for 503 responses (1–100).")
        ] = 4,
        region: Annotated[
            str,
            typer.Option(
                help="Scan region in 1/300 inch: a4 or WIDTHxHEIGHT[+X+Y] "
                "(for example 2480x7016 for a sheet twice as long as A4)."
            ),
        ] = "a4",
        isolation: IsolationOption = None,
    ) -> None:
        """Pull one scan job; publish only with positive completion evidence.

        Exit codes: 0 promoted, 2 quarantined, 3 no document/refused,
        4 transport/configuration failure, 5 state lock held.
        """
        mode = _isolation(isolation)
        stop = StopRequest()

        def action():
            # An invalid region is a configuration error before any device contact.
            try:
                scan_region = parse_region(region)
            except CaptureError as exc:
                return EsclReport(outcome="failed", reason="configuration_error", error=str(exc))
            return escl_pull_report(
                device_url,
                spool,
                state,
                pin=pin,
                duplex=duplex,
                resolution=resolution,
                color=color,
                timeout=timeout,
                document_timeout=document_timeout,
                poll_interval=poll_interval,
                max_attempts=max_attempts,
                mode=mode,
                region=scan_region,
                stop=stop,
            )

        previous = {
            number: signal.signal(number, stop.receive)
            for number in (signal.SIGINT, signal.SIGTERM)
        }

        def restore():
            for number, handler in previous.items():
                signal.signal(number, handler)

        try:
            report = _run(action)
        except BaseException:
            restore()
            raise
        # Every recorded signal is in the report. A later one waits for the output and then
        # ends the process as usual, so it never costs the report of a job.
        with stop_signals_blocked():
            restore()
            report = stopped(report, stop)
            _json(report.model_dump(mode="json"))
        raise typer.Exit(report_exit_code(report))

    @app.command("escl-queue")
    def queue_command(
        requests: Annotated[Path, typer.Argument(help="Directory of escl-request/1 files.")],
        results: Annotated[Path, typer.Argument(help="Directory for escl-result/1 files.")],
        spool: Annotated[Path, typer.Argument(help="Existing intake spool directory.")],
        state: Annotated[
            Path, typer.Option("--state", help="Existing private adapter state directory.")
        ],
        device_config: Annotated[
            Path,
            typer.Option("--device-config", help="escl-devices/1 or /2 JSON file."),
        ],
        once: Annotated[
            bool, typer.Option("--once", help="Process pending requests, then exit.")
        ] = False,
        interval: Annotated[
            float, typer.Option(help="Seconds between queue scans without --once.")
        ] = 2,
        poll_interval: Annotated[
            float, typer.Option(help="Status polling interval in seconds.")
        ] = 1,
        isolation: IsolationOption = None,
    ) -> None:
        """Run queued eSCL scan requests; one escl-result/1 JSON line per request on stdout.

        Device URL and pin come only from --device-config, never from a request.
        """
        mode = _isolation(isolation)
        stop = threading.Event()

        def request_stop(_number, _frame):
            stop.set()  # finish the current request; never interrupt a running job

        previous = {
            number: signal.signal(number, request_stop)
            for number in (signal.SIGINT, signal.SIGTERM)
        }

        def action():
            try:
                run_queue(
                    requests,
                    results,
                    spool,
                    state,
                    device_config,
                    once=once,
                    interval=interval,
                    stop=stop,
                    on_result=lambda result: typer.echo(result_line(result)),
                    pull_options={"mode": mode, "poll_interval": poll_interval},
                )
            except CaptureError as exc:
                if str(exc) != QUEUE_LOCK_MESSAGE:
                    raise
                _report(exc)
                return 5
            return 0

        try:
            code = _run(action)
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)
        raise typer.Exit(code)
