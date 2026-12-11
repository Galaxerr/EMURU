import subprocess
import sys
from pathlib import Path

CHECK = Path(__file__).resolve().parents[1] / "scripts/ci/check-comments.py"


def test_comment_ratchet(tmp_path):
    def run(*args, check=True):
        return subprocess.run(
            args, cwd=tmp_path, check=check, text=True, capture_output=True
        )

    def scan():
        return run(sys.executable, CHECK, "--base", baseline, check=False)

    run("git", "init")
    python = tmp_path / "example.py"
    python.write_text(
        '# Old comment\nvalue = "# literal"  # noqa: F841 -- Old reason\n'
    )
    run("git", "add", ".")
    baseline = run("git", "write-tree").stdout.strip()

    python.write_text('\n# Old comment\nvalue = "# literal"  # noqa: F841\n')
    assert scan().returncode == 0

    python.write_text('# Old comment\n# Old comment\nvalue = "# literal"\n')
    result = scan()
    assert result.returncode == 1
    assert result.stdout.splitlines() == ["example.py:2: # Old comment"]

    python.write_text('value = "# literal"\n')
    assert scan().returncode == 0

    actions = tmp_path / ".github/workflows"
    actions.mkdir(parents=True)
    (actions / "ci.yml").write_text(
        """name: "Literal # hash"
jobs:
  check:
    steps:
      - run: |
          python3 - <<'PY'
          data = "# literal"
          # Python comment
          PY
          echo "${data#prefix}" # Shell comment
      - run: echo "# literal"
        name: Example # YAML comment
"""
    )
    result = scan()
    assert result.returncode == 1
    assert result.stdout.splitlines() == [
        ".github/workflows/ci.yml:8: # Python comment",
        ".github/workflows/ci.yml:10: # Shell comment",
        ".github/workflows/ci.yml:12: # YAML comment",
    ]
