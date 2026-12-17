"""``python -m newsengine.feed [URL]`` -> the terminal feed (same as ``newsengine feed``)."""

import sys

from newsengine.feed import DEFAULT_URL, main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else DEFAULT_URL))
