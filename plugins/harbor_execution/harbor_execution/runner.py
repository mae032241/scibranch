"""Compatibility import for the shared standalone Docker receipt writer."""
import sys

from docker_execution import runner as _shared

if __name__ == "__main__":
    raise SystemExit(_shared.main())

# __file__ must identify the standalone source copied into original containers.
sys.modules[__name__] = _shared
