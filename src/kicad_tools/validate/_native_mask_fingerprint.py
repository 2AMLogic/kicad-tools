"""Fingerprint the KiCad tools behind a readiness mask report, in their own runtime."""

import hashlib
import json
import shutil
import sys
from pathlib import Path


def digest(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def main() -> None:
    import pcbnew  # type: ignore[import-not-found]  # Provided by the selected KiCad runtime.

    cli = sys.argv[1] or shutil.which("kicad-cli")
    if not cli:
        raise RuntimeError("The native mask plotter could not be identified")
    print(
        json.dumps(
            {
                "cli": digest(cli),
                "python": digest(sys.executable),
                "pcbnew": digest(pcbnew.__file__),
                "pcbnew_extension": digest(pcbnew._pcbnew.__file__),
            }
        )
    )


if __name__ == "__main__":
    main()
