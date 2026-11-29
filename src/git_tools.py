
import subprocess
import json
from pathlib import Path


def git_status(repo_path: str) -> dict:
    repository = Path(repo_path).resolve()

    try:
        root = subprocess.run(
            [
                "git", "-C", str(repository),
                "rev-parse", "--show-toplevel"
            ],
            capture_output=True,
            text=True,
            timeout=10
        )

        if (
            root.returncode != 0
            or Path(root.stdout.strip()).resolve() != repository
        ):
            return {
                "success": False,
                "error": "Invalid Git repository root"
            }

        result = subprocess.run(
            [
                "git", "--no-optional-locks",
                "-C", str(repository),
                "status", "--short", "--branch"
            ],
            capture_output=True,
            text=True,
            timeout=10
        )

        return {
            "success": result.returncode == 0,
            "command": "git status --short --branch",
            "repository": str(repository),
            "returncode": result.returncode,
            "stdout": result.stdout.strip(),
            "stderr": result.stderr.strip()
        }

    except (OSError, subprocess.TimeoutExpired) as error:
        return {
            "success": False,
            "error": str(error)
        }


if __name__ == "__main__":
    repo = Path(__file__).resolve().parents[1]

    result = git_status(str(repo))

    print(json.dumps(result, indent=2))
