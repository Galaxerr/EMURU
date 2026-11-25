"""Run the read-only GitHub App verifier from the source checkout."""

import runpy
from pathlib import Path

if __name__ == "__main__":
    runpy.run_path(
        str(Path(__file__).resolve().parents[2] / "src/emuru/projects/github_app.py"),
        run_name="__main__",
    )
