"""Module entry point for ``python -m teamtrafficlight``.

Delegates to :func:`teamtrafficlight.cli.main` and exits with its
return code. See ``specs/001-teams-traffic-light/plan.md`` §7 for the
full orchestrator flow.
"""

from __future__ import annotations

import sys

from .cli import main

if __name__ == "__main__":  # pragma: no cover - exercised via subprocess / -m
    sys.exit(main())
