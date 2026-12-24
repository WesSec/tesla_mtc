import os


class AnsiColors:
    """
    A class to hold ANSI color codes for terminal output.
    """
    HEADER = '\033[95m'
    OKBLUE = '\033[94m'
    OKCYAN = '\033[96m'
    OKGREEN = '\033[92m'
    WARNING = '\033[93m'
    FAIL = '\033[91m'
    ENDC = '\033[0m'
    BOLD = '\033[1m'
    UNDERLINE = '\033[4m'

# Create instances for easier access
Colors = AnsiColors()

# (connect, read) timeout in seconds for every call to Tesla and MTC, so a server that
# stops answering ends the run with an error instead of leaving it running forever
HTTP_TIMEOUT = (10, 60)


def live_mode():
    """Claims are only submitted with MODE=LIVE; anything else, also a typo or no value, is a test run."""
    return os.getenv("MODE", "").strip().upper() == "LIVE"
