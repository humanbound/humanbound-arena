import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]  # agents/helpdesk
_HERE = pathlib.Path(__file__).resolve().parent       # tests/ (for the _docbuild helper); lab/ for probe
for _p in (_ROOT / "services" / "agent", _ROOT / "lab", _HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
