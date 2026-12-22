"""python -m migrations path/to/smart.db   -> apply pending migrations and print what happened."""
import sys

from . import run

if __name__ == '__main__':
    if len(sys.argv) != 2:
        raise SystemExit('usage: python -m migrations <smart.db>')
    print(run(sys.argv[1]))
