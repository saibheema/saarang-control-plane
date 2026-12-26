"""Bound the lifetime of a lock-holding CLI even if the host process dies."""
import subprocess
import sys


def main():
    timeout, descriptor = float(sys.argv[1]), int(sys.argv[2])
    try:
        result = subprocess.run(sys.argv[3:], timeout=timeout, pass_fds=(descriptor,))
    except subprocess.TimeoutExpired:
        return 124
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
