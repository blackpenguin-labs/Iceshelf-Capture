"""Typer entry point for the scan-to-email receiver; aiosmtpd is imported only on use."""

import json
import logging
import signal
import threading
from pathlib import Path
from typing import Annotated

import typer

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.mail_message import DEFAULT_MAX_PDF_BYTES

MISSING_EXTRA = "mail-receive needs the optional extra: install iceshelf-capture[mail]."


def register(app: typer.Typer) -> None:
    from iceshelf_capture.cli import _report, _run

    @app.command("mail-receive")
    def command(
        staging: Annotated[
            Path, typer.Option("--staging", help="Promoter staging directory (existing).")
        ],
        state: Annotated[
            Path, typer.Option("--state", help="Existing private receiver state directory.")
        ],
        listen: Annotated[str, typer.Option("--listen", help="HOST:PORT to listen on.")],
        tls_cert: Annotated[Path, typer.Option("--tls-cert", help="PEM certificate chain.")],
        tls_key: Annotated[Path, typer.Option("--tls-key", help="PEM private key.")],
        allow_client: Annotated[
            list[str], typer.Option("--allow-client", help="Allowed device IP (repeatable).")
        ],
        recipient: Annotated[
            str, typer.Option("--recipient", help="The single accepted recipient address.")
        ],
        account_file: Annotated[
            Path, typer.Option("--account-file", help="Secret file with `login:password`.")
        ],
        max_bytes: Annotated[
            int,
            typer.Option(
                "--max-bytes", min=1, help="Largest accepted PDF attachment (decoded bytes)."
            ),
        ] = DEFAULT_MAX_PDF_BYTES,
    ) -> None:
        """Receive scanner mail over SMTP (STARTTLS + AUTH) and stage each PDF for promote.

        Receipts for handled messages and for mail recovered at startup go to stdout as
        mail-receipt/1 JSON lines.
        Logs carry reasons, sizes, and hashes, never mail content.
        Stops on SIGINT or SIGTERM.
        """
        try:
            from iceshelf_capture import mail_receive
        except ImportError:
            _report(CaptureError(MISSING_EXTRA))
            raise typer.Exit(1) from None
        from iceshelf_capture.mail_message import MessageLimits

        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
        stop = threading.Event()

        def receipt_line(receipt) -> None:
            line = json.dumps(receipt.model_dump(mode="json"), ensure_ascii=False)
            typer.echo(line)

        def ready(address, recovered) -> None:
            for receipt in recovered:
                receipt_line(receipt)
            typer.echo(f"Listening on {address[0]}:{address[1]}", err=True)

        def action() -> None:
            config = mail_receive.ReceiverConfig(
                allowed_clients=mail_receive.parse_clients(allow_client),
                recipient=recipient,
                account=mail_receive.load_account(account_file),
                limits=MessageLimits(max_pdf_bytes=max_bytes),
            )
            mail_receive.serve(
                staging,
                state,
                listen=listen,
                certificate=tls_cert,
                key=tls_key,
                config=config,
                stop=stop,
                on_receipt=receipt_line,
                on_ready=ready,
            )

        previous = {
            number: signal.signal(number, lambda *_: stop.set())
            for number in (signal.SIGINT, signal.SIGTERM)
        }
        try:
            _run(action)
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)
