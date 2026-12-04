"""`python -m media_transcribe` — так службу запускает LaunchAgent."""

import sys

from .cli import main

sys.exit(main())
