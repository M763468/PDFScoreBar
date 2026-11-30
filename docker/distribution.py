#!/usr/bin/env python3
"""Operate the Linux/NVIDIA Docker distribution without development tooling."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from docker.runtime_contract import (
    runtime_fingerprint,
    source_fingerprint,
    validate_distribution_provenance,
)


def capture(command: list[str]) -> str:
    return subprocess.check_output(command, cwd=ROOT, text=True).strip()


def source_identity() -> dict:
    provenance = ROOT / "DISTRIBUTION_PROVENANCE.json"
    if provenance.is_file():
        identity = validate_distribution_provenance(ROOT)
        expected = set(identity["files"]) | {"DISTRIBUTION_PROVENANCE.json"}
        if (ROOT / ".git").exists():
            git_root = subprocess.check_output(
                ["git", "-C", str(ROOT), "rev-parse", "--show-toplevel"], text=True
            ).strip()
            if Path(git_root).resolve() != ROOT.resolve():
                raise ValueError("Distribution provenance must be checked at the checkout root")
            tracked = subprocess.check_output(["git", "-C", str(ROOT), "ls-files", "-z"]).split(
                b"\0"
            )
            if {item.decode("utf-8") for item in tracked if item} != expected:
                raise ValueError("Tracked checkout inventory differs from distribution provenance")
            status = subprocess.check_output(
                ["git", "-C", str(ROOT), "status", "--porcelain", "--untracked-files=all"],
                text=True,
            )
            if status:
                raise ValueError(
                    "Distribution checkout is dirty; refusing to trust frozen provenance"
                )
        else:
            actual = set()
            for directory, dirs, files in os.walk(ROOT, followlinks=False):
                parent = Path(directory)
                dirs[:] = [name for name in dirs if name != "__pycache__"]
                actual.update((parent / name).relative_to(ROOT).as_posix() for name in files)
                actual.update(
                    (parent / name).relative_to(ROOT).as_posix()
                    for name in dirs
                    if (parent / name).is_symlink()
                )
            if actual != expected:
                raise ValueError("Extracted distribution inventory differs from provenance")
        return identity
    return {
        "source_commit": capture(["git", "rev-parse", "HEAD"]),
        "source_branch": capture(["git", "branch", "--show-current"]) or "detached",
    }


def is_ignored_development_output(output: Path) -> bool:
    """Allow Git-ignored output in a development checkout, never in a frozen distribution."""
    root = ROOT.resolve()
    if (
        output == root
        or (root / "DISTRIBUTION_PROVENANCE.json").exists()
        or not (root / ".git").exists()
    ):
        return False
    relative = output.relative_to(root)
    if relative.parts[0] == ".git":
        return False
    git = ["git", "-C", str(root)]
    try:
        tracked = subprocess.run(
            [*git, "ls-files", "--", str(relative)], capture_output=True, text=True
        )
        ignored = subprocess.run(
            [*git, "check-ignore", "-q", "--", str(relative)], capture_output=True
        )
    except OSError:
        return False
    return tracked.returncode == 0 and not tracked.stdout and ignored.returncode == 0


def uses_docker_desktop() -> bool:
    return "Docker Desktop" in capture(["docker", "info", "--format", "{{.OperatingSystem}}"])


def require_owned_results(output: Path) -> None:
    """Refuse results that a container running as the launching user cannot use.

    Earlier versions ran the container as root, which left private job files behind.
    """
    if not hasattr(os, "getuid") or os.getuid() == 0 or not output.is_dir():
        return
    candidates = [output / ".browser-jobs", output / ".browser-jobs.lock", *output.glob("job-*")]
    foreign = sorted(
        path.name
        for path in candidates
        if os.path.lexists(path) and path.lstat().st_uid != os.getuid()
    )
    if foreign or not os.access(output, os.R_OK | os.W_OK | os.X_OK):
        found = ", ".join(foreign[:3]) if foreign else "the folder itself"
        raise ValueError(
            f"Results are not owned by the launching user ({found}). Earlier versions saved "
            "them as root. Stop PDFScoreBar, check the path, then run:\n"
            f"  sudo chown -R {os.getuid()}:{os.getgid()} {shlex.quote(str(output))}\n"
            "See the user guide section on result ownership."
        )


def container_user_arguments() -> list[str]:
    """Run the container as the launching user so that saved results belong to them."""
    if not hasattr(os, "getuid"):
        # A Windows host: Docker Desktop maps ownership of mounted folders itself.
        return []
    if "name=rootless" in capture(["docker", "info", "--format", "{{json .SecurityOptions}}"]):
        # Rootless Docker already maps the container's root to the launching user.
        return []
    # The numeric user has no account in the image: libraries need a name and writable HOME.
    return [
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "-e",
        "HOME=/tmp",
        "-e",
        "USER=pdfscore",
        "-e",
        "LOGNAME=pdfscore",
    ]


def published_review_arguments(port: int) -> tuple[list[str], int]:
    """Return Docker's loopback publish arguments and the container relay port.

    Docker Desktop's host network belongs to its VM rather than to WSL or Windows.
    The host side keeps the application's port so Host/Origin validation is unchanged.
    """
    if not 1 <= port <= 65535:
        raise ValueError("Docker Desktop review requires --port between 1 and 65535")
    relay_port = port + 1 if port < 65535 else port - 1
    return ["-p", f"127.0.0.1:{port}:{relay_port}"], relay_port


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="pdfscore_pipeline_gpu")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("build")
    commands.add_parser("preflight")
    run = commands.add_parser("run")
    run.add_argument("pdf", type=Path)
    run.add_argument(
        "--output", type=Path, required=True, help="Output root outside this distribution"
    )
    run.add_argument("--pages", type=int, nargs="+")
    review = commands.add_parser("review")
    review.add_argument("--output", type=Path, required=True, help="Same output root as run")
    review.add_argument("--handoff", type=Path, required=True)
    review.add_argument("--port", type=int, default=8010)
    serve = commands.add_parser("serve")
    serve.add_argument("--output", type=Path, required=True, help="Persistent local job root")
    serve.add_argument("--port", type=int, default=8010)
    args = parser.parse_args()
    output = None
    if args.command in {"run", "review", "serve"}:
        output = args.output.resolve()
        if output.is_relative_to(ROOT.resolve()) and not is_ignored_development_output(output):
            raise ValueError(
                "Output directory must be outside the distribution root "
                "(a development checkout may also use a Git-ignored directory)"
            )
        require_owned_results(output)
    identity = source_identity()
    commit = identity["source_commit"]
    branch = identity["source_branch"]
    if args.command == "build":
        return subprocess.call(
            [
                "docker",
                "build",
                "--build-arg",
                f"PDFSCORE_SOURCE_COMMIT={commit}",
                "--build-arg",
                f"PDFSCORE_SOURCE_BRANCH={branch}",
                "--build-arg",
                f"PDFSCORE_SOURCE_FINGERPRINT={source_fingerprint(ROOT)}",
                "-t",
                args.image,
                ".",
            ],
            cwd=ROOT,
        )
    info = json.loads(capture(["docker", "image", "inspect", args.image]))[0]
    labels = info["Config"].get("Labels") or {}
    if labels.get("pdfscore.runtime.asset_contract") != "v1" or not labels.get(
        "pdfscore.runtime.source_fingerprint"
    ):
        raise ValueError(
            "Image lacks production asset/source provenance; build this distribution first"
        )
    image_id = info["Id"]
    embedded = capture(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--entrypoint",
            "/opt/venv_pipeline/bin/python",
            image_id,
            "/opt/pdfscore-runtime/runtime_contract.py",
            "runtime-fingerprint",
            "/workspace",
        ]
    )
    fingerprint = runtime_fingerprint(ROOT)
    if embedded != fingerprint:
        raise ValueError(
            "Image runtime contract differs from distribution; build this distribution first"
        )
    common = [
        "docker",
        "run",
        "--rm",
        "--gpus",
        "all",
        "--network",
        "none",
        *container_user_arguments(),
        "-v",
        f"{ROOT}:/workspace:ro",
        "-w",
        "/workspace",
        "-e",
        "PYTHONPATH=/workspace",
        "-e",
        f"PDFSCORE_HOST_SOURCE_COMMIT={commit}",
        "-e",
        f"PDFSCORE_HOST_SOURCE_BRANCH={branch}",
        "-e",
        f"PDFSCORE_HOST_SOURCE_ROOT={ROOT}",
        "-e",
        f"PDFSCORE_DOCKER_IMAGE_ID={image_id}",
        "-e",
        f"PDFSCORE_DOCKER_IMAGE_REF={args.image}",
    ]
    status = subprocess.call(
        common
        + [
            image_id,
            "/opt/venv_pipeline/bin/python",
            "docker/runtime_contract.py",
            "preflight",
            "--config",
            "configs/dense_full_pipeline.yaml",
            "--expected-fingerprint-value",
            fingerprint,
        ],
        cwd=ROOT,
    )
    if status or args.command == "preflight":
        return status
    assert output is not None
    output.mkdir(parents=True, exist_ok=True, mode=0o700 if args.command == "serve" else 0o777)
    common += ["-v", f"{output}:/results"]
    if args.command == "run":
        pdf = args.pdf.resolve(strict=True)
        common += ["-v", f"{pdf.parent}:/input:ro"]
        command = [
            "/opt/venv_pipeline/bin/python",
            "-m",
            "docker.distribution_job",
            f"/input/{pdf.name}",
            "--output",
            "/results",
        ]
        if args.pages:
            command += ["--pages", *map(str, args.pages)]
    elif args.command == "serve":
        command = [
            "/opt/venv_pipeline/bin/python",
            "-m",
            "tools.browser_jobs.server",
            "--output",
            "/results",
            "--port",
            str(args.port),
        ]
        if uses_docker_desktop():
            publish, relay_port = published_review_arguments(args.port)
            common[common.index("none")] = "bridge"
            common += publish
            command += ["--relay-port", str(relay_port)]
        else:
            common[common.index("none")] = "host"
    else:
        handoff = args.handoff.resolve(strict=True).relative_to(output)
        docker_desktop = uses_docker_desktop()
        if docker_desktop:
            publish, relay_port = published_review_arguments(args.port)
        status = subprocess.call(
            common
            + [
                image_id,
                "/opt/venv_pipeline/bin/python",
                "-m",
                "docker.distribution_job",
                "--prepare-review",
                f"/results/{handoff.parent.parent.as_posix()}",
            ],
            cwd=ROOT,
        )
        if status:
            return status
        command = [
            "/opt/venv_pipeline/bin/python",
            "-m",
            "tools.review_correction.server",
            "--handoff",
            f"/results/{handoff.as_posix()}",
            "--port",
            str(args.port),
        ]
        if docker_desktop:
            common[common.index("none")] = "bridge"
            common += publish
            command[2] = "docker.review_relay"
            command += ["--relay-port", str(relay_port)]
        else:
            # The existing user server binds container loopback. Linux host networking
            # preserves its loopback/same-origin contract without widening that bind.
            common[common.index("none")] = "host"
    print(
        json.dumps(
            {"source": identity, "image_id": image_id, "runtime_fingerprint": fingerprint}, indent=2
        ),
        flush=True,
    )
    return subprocess.call(common + [image_id, *command], cwd=ROOT)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2)
