import os
import sys

if not __package__:
    _root = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    if _root not in sys.path:
        sys.path.insert(0, _root)
    from musex.cli import main
else:
    from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
