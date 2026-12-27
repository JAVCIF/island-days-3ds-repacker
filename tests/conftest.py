from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

COMMON_PATCHED = ROOT / "resources" / "common_patched.arc"

# The patched common.arc contains game data, so it is not part of the repository.
# Tests that need it run only when it has been placed in resources/.
needs_common = pytest.mark.skipif(
    not COMMON_PATCHED.exists(), reason="resources/common_patched.arc is not present (game data)"
)
