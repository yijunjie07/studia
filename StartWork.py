# -*- coding: utf-8 -*-
# Original entry point author: Melon.
"""Entry point: the local web page by default (only this computer can open it); `--serve` runs the multi-user server."""
import sys


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if "--serve" in argv:
        from web.hosting import main as hosted
        return hosted([arg for arg in argv if arg != "--serve"])
    from web.server import serve  # `--web` (the old switch for this) is still accepted and changes nothing
    serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
