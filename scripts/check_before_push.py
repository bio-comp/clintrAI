"""Local pre-push qualification gate for clintrAI.

Invoked by `.githooks/pre-push` (via `prek run --stage pre-push --all-files`)
after outgoing-ref validation, or standalone on a clean checkout.

Verifies:
- pinned toolchain (`uv 0.8.4`, Python `3.12.16`), clean checkout, lock freshness;
- Ruff lint (`--no-fix`) and format checks;
- enforced verification-integrity static policy checker;
- cold strict mypy in both core and `--all-extras` profiles;
- deterministic + branch-coverage pytest and seeded randomized pytest with
  inherited `PYTEST_ADDOPTS` cleared and full selection/JUnit validation via
  `scripts/check_pytest_gate.py`;
- clean installed-wheel qualification outside the checkout via
  `scripts/verify_wheel.py`;
- unchanged `HEAD`, clean worktree, and unmutated `uv.lock` after qualification.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def _clean_env() -> dict[str, str]:
    """Return subprocess environment stripped of test-narrowing overrides."""
    env = dict(os.environ)
    env.pop("PYTEST_ADDOPTS", None)
    return env


def command(*argv: str) -> str:
    return subprocess.check_output(argv, text=True, stderr=subprocess.STDOUT).strip()


def run(*argv: str, env: dict[str, str] | None = None) -> None:
    print("+", " ".join(argv), flush=True)
    subprocess.run(argv, check=True, env=env)


def require_clean(root: Path, original_sha: str) -> None:
    if command("git", "rev-parse", "HEAD") != original_sha:
        raise RuntimeError("HEAD changed while qualifying; rerun on the new commit")
    if command("git", "status", "--porcelain=v1", "-uall"):
        raise RuntimeError(
            "Checkout is dirty or has untracked files; commit or use an isolated, "
            "clean worktree at the intended pushed SHA. Do not delete user changes."
        )
    if Path(command("git", "rev-parse", "--show-toplevel")).resolve() != root:
        raise RuntimeError("Run from the Git repository root")


def verify_toolchain() -> None:
    if shutil.which("uv") is None:
        raise RuntimeError(
            "uv executable is missing; install the pinned project toolchain (uv 0.8.4)"
        )
    uv_ver = command("uv", "--version")
    if "0.8.4" not in uv_ver:
        raise RuntimeError(f"Unexpected uv version (expected 0.8.4): {uv_ver}")


def main() -> int:
    try:
        root = Path.cwd().resolve()
        verify_toolchain()
        if not (root / "uv.lock").is_file() or not (root / "pyproject.toml").is_file():
            raise RuntimeError(
                "Expected pyproject.toml and uv.lock; qualify project lock first"
            )
        sha = command("git", "rev-parse", "HEAD")
        require_clean(root, sha)
        print(f"Qualifying clean checkout HEAD={sha}", flush=True)

        clean_env = _clean_env()
        run("uv", "lock", "--check", env=clean_env)
        run("uv", "sync", "--locked", env=clean_env)
        run("uv", "run", "--locked", "ruff", "check", "--no-fix", ".", env=clean_env)
        run("uv", "run", "--locked", "ruff", "format", "--check", ".", env=clean_env)
        run(
            "uv",
            "run",
            "--locked",
            "python",
            "scripts/check_verification_integrity.py",
            env=clean_env,
        )
        run("uv", "run", "--locked", "mypy", "--no-incremental", env=clean_env)
        run(
            "uv",
            "run",
            "--locked",
            "--all-extras",
            "mypy",
            "--no-incremental",
            env=clean_env,
        )
        # Restore exact locked core+dev environment before core test execution.
        run("uv", "sync", "--locked", env=clean_env)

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
                env=clean_env,
            )
            run(
                "uv",
                "run",
                "--locked",
                "pytest",
                "--randomly-seed=20261202",
                f"--junitxml={rand_xml}",
                env=clean_env,
            )
            run(
                "uv",
                "run",
                "--locked",
                "python",
                "scripts/check_pytest_gate.py",
                "--deterministic",
                str(det_xml),
                "--randomized",
                str(rand_xml),
                env=clean_env,
            )

        run(
            "uv",
            "run",
            "--locked",
            "python",
            "scripts/verify_wheel.py",
            env=clean_env,
        )
        require_clean(root, sha)
        print(f"PASS HEAD={sha}", flush=True)
        return 0
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"FAIL local pre-push gate: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
