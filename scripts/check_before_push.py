"""Local pre-push qualification gate for clintrAI.

Verifies the clean current HEAD against the locked uv workflow, Ruff lint and
formatting, verification-integrity policy, cold strict mypy (core and all-extras),
deterministic + coverage pytest, seeded randomized pytest, and clean installed-wheel
execution outside the checkout.

Note: This qualifies the clean current HEAD, not arbitrary refs in a multi-ref push.
"""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET


def command(*argv: str) -> str:
    return subprocess.check_output(argv, text=True, stderr=subprocess.STDOUT).strip()


def run(*argv: str) -> None:
    print("+", " ".join(argv), flush=True)
    subprocess.run(argv, check=True)


def require_clean(root: Path, original_sha: str) -> None:
    if command("git", "rev-parse", "HEAD") != original_sha:
        raise RuntimeError("HEAD changed while qualifying; rerun on the new commit")
    if command("git", "status", "--porcelain", "--untracked-files=normal"):
        raise RuntimeError(
            "Checkout is dirty or has untracked files; commit or use an isolated, "
            "clean worktree at the intended pushed SHA. Do not delete user changes."
        )
    if Path(command("git", "rev-parse", "--show-toplevel")).resolve() != root:
        raise RuntimeError("Run from the Git repository root")


def check_junit(path: Path) -> tuple[int, int]:
    if not path.is_file():
        raise RuntimeError("pytest returned success without producing its JUnit report")
    suite = ET.parse(path).getroot()
    cases = suite.findall(".//testcase")
    total = len(cases)
    skipped = sum(case.find("skipped") is not None for case in cases)
    failed = sum(
        case.find("failure") is not None or case.find("error") is not None
        for case in cases
    )
    executed = total - skipped
    if total == 0 or executed == 0 or failed:
        raise RuntimeError(
            f"Vacuous/failed pytest run: collected={total}, "
            f"executed={executed}, skipped={skipped}, failed={failed}"
        )
    return executed, skipped


def main() -> int:
    try:
        root = Path.cwd().resolve()
        if shutil.which("uv") is None:
            raise RuntimeError(
                "uv executable is missing; install the pinned project toolchain"
            )
        if not (root / "uv.lock").is_file() or not (root / "pyproject.toml").is_file():
            raise RuntimeError(
                "Expected pyproject.toml and uv.lock; qualify project lock first"
            )
        sha = command("git", "rev-parse", "HEAD")
        require_clean(root, sha)
        print(f"Qualifying clean checkout HEAD={sha}", flush=True)

        run("uv", "--version")
        run("uv", "lock", "--check")
        run("uv", "sync", "--locked")
        run("uv", "run", "--locked", "ruff", "check", "--no-fix", ".")
        run("uv", "run", "--locked", "ruff", "format", "--check", ".")
        run(
            "uv",
            "run",
            "--locked",
            "python",
            "scripts/check_verification_integrity.py",
        )
        run("uv", "run", "--locked", "mypy", "--no-incremental")
        run("uv", "run", "--locked", "--all-extras", "mypy", "--no-incremental")
        # Restore exact locked core+dev environment before core test execution.
        run("uv", "sync", "--locked")

        with tempfile.TemporaryDirectory(prefix="clintrai-local-gate-") as temp:
            temp_path = Path(temp)
            det_xml = temp_path / "pytest-deterministic.xml"
            rand_xml = temp_path / "pytest-randomized.xml"
            run(
                "uv",
                "run",
                "--locked",
                "pytest",
                "-p",
                "no:randomly",
                "--cov=clintrai",
                "--cov-branch",
                "--cov-report=term-missing",
                f"--junitxml={det_xml}",
            )
            det_executed, det_skipped = check_junit(det_xml)

            run(
                "uv",
                "run",
                "--locked",
                "pytest",
                "--randomly-seed=20261202",
                f"--junitxml={rand_xml}",
            )
            rand_executed, rand_skipped = check_junit(rand_xml)

        run("uv", "run", "--locked", "python", "scripts/verify_wheel.py")
        require_clean(root, sha)
        print(
            f"PASS HEAD={sha}, deterministic={det_executed} (skipped={det_skipped}), "
            f"randomized={rand_executed} (skipped={rand_skipped})",
            flush=True,
        )
        return 0
    except (OSError, RuntimeError, subprocess.CalledProcessError, ET.ParseError) as exc:
        print(f"FAIL local pre-push gate: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
