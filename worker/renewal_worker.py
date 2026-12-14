"""The Renewal worker: its own entry point and container, apart from the request API (the event plane, not the
request plane). Each tick runs the scheduled renewal scenario for every fixture in RENEWAL_FIXTURES against a database
file on a volume, so a restarted worker carries on from the rows. Running a tick again is safe: the schedule reuses its
run and each event is processed once (see renewal/workflow.py).

This is a demonstration worker, not a production one: the schedule is a timer, the approval event and the vendor reply
come from fixtures, and the notification and e-mail adapters are mocks (renewal/ports.py).

    python -m worker.renewal_worker            run until SIGTERM
    python -m worker.renewal_worker --once     one tick, then exit (what the tests and a smoke check use)
"""
import argparse
import logging
import os
import signal
import threading
import time
from pathlib import Path

from renewal.scenario import run_scenario

log = logging.getLogger("renewal-worker")

DATA_DIR = Path(os.environ.get("RENEWAL_DATA_DIR", "data/.renewal"))
INTERVAL = float(os.environ.get("RENEWAL_INTERVAL_SECONDS", "3600"))
HEARTBEAT = DATA_DIR / "heartbeat"


def fixtures() -> list[str]:
    return [f.strip() for f in os.environ.get("RENEWAL_FIXTURES", "webex_renewal_approved").split(",") if f.strip()]


def tick(run=run_scenario) -> dict[str, str]:
    """One pass over the fixtures. A fixture that fails is logged and reported; the others still run."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    outcomes = {}
    for fixture in fixtures():
        try:
            result = run(fixture, db_path=str(DATA_DIR / f"{fixture}.db"))
            outcomes[fixture] = f"{result['outcome']} (replay_safe={result['replay_safe']})"
        except Exception as exc:  # a model outage or a bad fixture must not stop the next one
            outcomes[fixture] = f"failed: {type(exc).__name__}: {str(exc)[:200]}"
            log.error("renewal %s failed: %s", fixture, outcomes[fixture])
    HEARTBEAT.write_text(str(time.time()))  # the container health check reads this file's age
    return outcomes


def healthy(max_age: float | None = None) -> bool:
    """True if a tick finished within two intervals. A worker stuck inside a hung call goes unhealthy and is restarted."""
    max_age = max_age if max_age is not None else 2 * INTERVAL + 60
    try:
        return time.time() - float(HEARTBEAT.read_text()) < max_age
    except (OSError, ValueError):
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--healthcheck", action="store_true", help="exit 0 if a tick finished recently")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    if args.healthcheck:
        return 0 if healthy() else 1
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())  # finish the tick in progress, then leave
    while not stop.is_set():
        for fixture, outcome in tick().items():
            log.info("%s -> %s", fixture, outcome)
        if args.once:
            return 0
        stop.wait(INTERVAL)
    log.info("stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
