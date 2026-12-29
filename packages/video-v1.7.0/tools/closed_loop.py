#!/usr/bin/env python3
from __future__ import annotations

from pathlib import Path
import sys

_PACKAGE_ROOT = Path(__file__).resolve().parents[1]
if str(_PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(_PACKAGE_ROOT))

from tools.workflow import closed_loop as _implementation

if __name__ == "__main__":
    raise SystemExit(_implementation.main())
elif __name__ in sys.modules:
    sys.modules[__name__] = _implementation
else:
    __file__ = _implementation.__file__
    exec(compile(Path(__file__).read_text(encoding="utf-8"), __file__, "exec"), globals())
