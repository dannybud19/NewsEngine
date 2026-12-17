"""``python -m newsengine`` -> :func:`newsengine.cli.main`."""

import sys

from newsengine.cli import main

if __name__ == "__main__":
    sys.exit(main())
