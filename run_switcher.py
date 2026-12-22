# Codex Account Switcher — entry point (run with python or pythonw)
# Language: Python 3.14, Windows 11

import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.manager import main

if __name__ == "__main__":
    sys.exit(main())
