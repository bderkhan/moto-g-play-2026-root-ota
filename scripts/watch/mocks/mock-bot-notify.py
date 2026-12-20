#!/usr/bin/env python3
"""Mock bot-notify for moto-update-watch tests. Appends the message to the
file at $MOCK_NOTIFY_LOG and exits with $MOCK_NOTIFY_RC (default 0).
Usage: mock-bot-notify RECIPIENT --from SENDER --message MSG"""
import os
import sys

def main():
    log = os.environ.get("MOCK_NOTIFY_LOG")
    if log:
        with open(log, "a") as f:
            f.write(" | ".join(sys.argv[1:]) + "\n")
    rc = int(os.environ.get("MOCK_NOTIFY_RC", "0"))
    if rc == 0:
        print("dispatched mock-delivery-id")
    else:
        print("notify failed", file=sys.stderr)
    return rc

if __name__ == "__main__":
    sys.exit(main())
