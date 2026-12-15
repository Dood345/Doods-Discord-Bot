"""Offline switch: while `data/offline` exists the bot starts but never connects to Discord.

The server account can restart the service without a password but can't stop it, so this is how the bot
is taken down for a while:

    touch data/offline && sudo systemctl restart discordBot.service   # offline
    rm data/offline                                                   # back within POLL_SECONDS

The process stays alive (systemd sees it as running, deploys still pass their health check) and exits
once the file is gone; `Restart=always` then starts the bot normally.
"""
import logging
import os
import time

logger = logging.getLogger(__name__)

OFFLINE_FILE = os.path.join("data", "offline")
POLL_SECONDS = 15


def is_offline(path: str = OFFLINE_FILE) -> bool:
    return os.path.exists(path)


def wait_while_offline(path: str = OFFLINE_FILE, poll: float = POLL_SECONDS, sleep=time.sleep, on_start=None) -> bool:
    """Block while the switch file exists. Returns True if it waited (the caller should then exit so the
    service manager starts a fresh process), False if the switch was never on."""
    if not is_offline(path):
        return False
    logger.warning(f"Offline switch is on ({path} exists): not connecting to Discord until it is removed")
    if on_start:
        on_start()
    while is_offline(path):
        sleep(poll)
    logger.info("Offline switch removed: exiting so the service starts the bot")
    return True
