"""Refreshes the Tesla token when it has not been refreshed for a while, so it does not expire unused.

The web interface runs this every few hours; it can also be run by hand or from cron.
Only contacts Tesla's login server, never MTC. TESLA_REFRESH_DAYS sets the interval
(default 7, 0 switches it off).
"""
import logging
import os
import sys
import time

import requests

import main
import token_store

OK, FAILED, REJECTED = 0, 1, 2  # exit codes, read by web/runner.py


def refresh_days():
    try:
        return max(int(os.getenv("TESLA_REFRESH_DAYS", "7")), 0)
    except ValueError:
        return 7


def refresh_if_due():
    env_token, days = os.getenv("TESLA_REFRESH_TOKEN"), refresh_days()
    if not env_token or not days:
        return OK
    if 0 <= time.time() - token_store.last_refresh(env_token) < days * 86400:
        return OK
    # Tesla may replace the token: never ask for a new one that cannot be kept
    if not token_store.can_save():
        logging.error("Tesla token not refreshed: the folder for the saved token is not writable")
        return FAILED
    try:
        main.TeslaAuth().get_new_access_token()
    except requests.HTTPError as e:
        return REJECTED if e.response is not None and e.response.status_code == 401 else FAILED
    except (requests.RequestException, KeyError, ValueError) as e:
        logging.error(f"Tesla token not refreshed: {type(e).__name__}")
        return FAILED
    logging.info(f"Tesla token refreshed; next refresh in {days} days")
    return OK


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    sys.exit(refresh_if_due())
