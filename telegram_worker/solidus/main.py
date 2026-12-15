"""Start hook for the Solidus package, called once from worker_fixed.main().

start() never raises: with SOLIDUS_ENABLED unset it logs [SOLIDUS OFF] and returns; otherwise it opens the
ledger and starts the relay (and, with SOLIDUS_SCHEDULE=1, the scheduler) as supervised tasks. Every
Solidus import happens in here, so a broken module only logs [SOLIDUS START FAILED] (and, once the switch
is on, sends the owner a Saved Messages alert through solidus.alerts). When on, the destination and intake
chat ids it will use are logged once as [SOLIDUS CHAT IDS].
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Callable

RELAY_TASK_ATTR = "SOLIDUS_RELAY_TASK"
SCHEDULE_TASK_ATTR = "SOLIDUS_SCHEDULE_TASK"
LEDGER_ATTR = "SOLIDUS_LEDGER"
LEDGER_FILENAME = "solidus_ledger.sqlite3"


def _data_dir(owner_module: Any) -> Path:
    value = Path(getattr(owner_module, "DATA_DIR", Path("./data")))
    value.mkdir(parents=True, exist_ok=True)
    return value


def _alert(owner_module: Any, log: logging.Logger, part: str, exc: BaseException) -> None:
    """Tell the owner a Solidus part did not start. Never raises."""
    try:
        from telegram_worker.solidus import alerts

        alerts.notify_soon(
            getattr(owner_module, "client", None),
            log,
            f"start_failed:{part}",
            f"Solidus {part} did not start: {type(exc).__name__}: {exc}",
        )
    except Exception as alert_exc:
        log.warning("[SOLIDUS ALERT FAILED] key=start_failed:%s %s", part, type(alert_exc).__name__)


def start(
    owner_module: Any, log: logging.Logger, supervised: Callable[[str, Callable[[], Any]], Any]
) -> None:
    """Start the Solidus relay and scheduler under the worker's supervisor. Never raises."""
    try:
        from telegram_worker.solidus import config

        if not config.enabled():
            log.warning("[SOLIDUS OFF] SOLIDUS_ENABLED is not 1; nothing started")
            return
    except Exception as exc:
        log.warning("[SOLIDUS START FAILED] part=relay %s: %s", type(exc).__name__, exc)
        return
    try:
        log.warning(
            "[SOLIDUS CHAT IDS] dest=%s dest_from_env=%s source=%s",
            config.dest_chat(),
            os.environ.get("SOLIDUS_DEST_CHAT", "").strip().lstrip("-").isdigit(),
            config.source_chat(),
        )
        try:
            from telegram_worker.solidus import alerts

            alerts.configure(_data_dir(owner_module))
        except Exception as exc:  # alerts fall back to DATA_DIR from the environment
            log.warning("[SOLIDUS ALERTS UNCONFIGURED] %s: %s", type(exc).__name__, exc)
        from telegram_worker.solidus.ledger import Ledger
        from telegram_worker.solidus.relay import run_relay

        ledger = Ledger(_data_dir(owner_module) / LEDGER_FILENAME)
        setattr(owner_module, LEDGER_ATTR, ledger)
        setattr(
            owner_module,
            RELAY_TASK_ATTR,
            supervised("solidus_relay", lambda: run_relay(owner_module, log, ledger)),
        )
        log.warning(
            "[SOLIDUS STARTED] relay=True source=%s dest=%s schedule=%s",
            config.source_chat(),
            config.dest_chat(),
            config.schedule_enabled(),
        )
    except Exception as exc:
        log.warning("[SOLIDUS START FAILED] part=relay %s: %s", type(exc).__name__, exc)
        _alert(owner_module, log, "relay", exc)
        return
    if not config.schedule_enabled():
        return
    try:  # the relay keeps running even if the scheduler cannot start
        from telegram_worker.solidus.schedule import run_schedule

        client = getattr(owner_module, "client", None)
        setattr(
            owner_module,
            SCHEDULE_TASK_ATTR,
            supervised("solidus_schedule", lambda: run_schedule(client, log, ledger)),
        )
    except Exception as exc:
        log.warning("[SOLIDUS START FAILED] part=schedule %s: %s", type(exc).__name__, exc)
        _alert(owner_module, log, "schedule", exc)
