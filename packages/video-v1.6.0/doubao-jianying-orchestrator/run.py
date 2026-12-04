#!/usr/bin/env python3
from __future__ import annotations

import os
import sys


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from orchestrator.cli import main

    raise SystemExit(main(sys.argv[1:]))
