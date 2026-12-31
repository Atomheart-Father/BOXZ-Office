"""The daemon's own log: what went wrong and when, by this Mac's clock. It goes to stderr, never into the ledger or a letter."""
import sys
import time


def log(message):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), "officed:", str(message).rstrip(), file=sys.stderr, flush=True)
