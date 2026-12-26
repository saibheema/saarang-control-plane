"""Bound the lifetime of a lock-holding CLI even if the host process dies."""
import subprocess
import sys
import time


def main():
    deadline, descriptor = float(sys.argv[1]), int(sys.argv[2])
    timeout = deadline - time.monotonic()
    if timeout <= 0:
        return 124
    try:
        result = subprocess.run(sys.argv[3:], timeout=timeout, pass_fds=(descriptor,))
    except subprocess.TimeoutExpired:
        return 124
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
