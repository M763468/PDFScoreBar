from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools.materialize_distribution import PROVENANCE, check_tree, materialize, selected_files

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def candidate(tmp_path):
    destination = tmp_path / "candidate"
    materialize(ROOT, destination)
    return destination


def test_isolated_candidate_and_user_app_assets(candidate):
    assert check_tree(candidate) == []
    assert not (candidate / ".git").exists()
    assert not (candidate / "data").exists()
    assert not (candidate / "tests").exists()
    assert not (candidate / "tools/gt_relabel_gui").exists()
    assert not (candidate / "tools/review_correction/acceptance.py").exists()
    assert not (candidate / "src/common/barline_evaluation.py").exists()
    for path in (
        "src/pipeline/probe_detector/debug.py",
        "src/pipeline/utils/wide_split_utils.py",
        "src/measure_numbering/cli.py",
    ):
        assert not (candidate / path).exists()
    assert not (candidate / "src/pipeline/detection/current_sr_worker.py").exists()
    assert not (candidate / "src/common/preprocessing.py").exists()
    result = subprocess.run(
        [
            "python3",
            "-I",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from src.common import Box, barline_iou; "
            "assert 'src.common.barline_evaluation' not in sys.modules; "
            "from src.pipeline.core import load_json, load_yaml, run_with_logging; "
            "from src.measure_numbering.types import BBox, score_to_dict; "
            "from src.pipeline.steps.numbering_phases import NumberingPhaseServices; "
            "assert BBox(0, 0, 2, 3).height == 3; "
            "assert not any(name in sys.modules for name in ('cv2', 'numpy', 'torch', 'homr'))",
            str(candidate),
        ],
        cwd=candidate,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "path", ["tools/review_correction/strings.js", "src/common/barline_geometry.py"]
)
def test_candidate_rejects_missing_dependency(candidate, path):
    (candidate / path).unlink()
    assert any(path in error for error in check_tree(candidate))


def test_candidate_rejects_launcher_module_absent_from_manifest(candidate):
    # The launcher starts this module by name inside its container, so no import reveals it.
    manifest_path = candidate / "docs/MINIMAL_MAINLINE_SURFACE.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["distribution_support_patterns"] = [
        entry
        for entry in manifest["distribution_support_patterns"]
        if entry["pattern"] != "docker/review_relay.py"
    ]
    manifest_path.write_text(json.dumps(manifest))
    (candidate / "docker/review_relay.py").unlink()
    errors = check_tree(candidate, verify_provenance=False)
    assert any("docker/distribution.py" in error and "review_relay" in error for error in errors), (
        errors
    )


def test_candidate_runs_review_relay_entrypoint(candidate):
    result = subprocess.run(
        [sys.executable, "-m", "docker.review_relay", "--help"],
        cwd=candidate,
        env={**os.environ, "PYTHONPATH": str(candidate)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "--relay-port" in result.stdout


def test_candidate_rejects_corrupt_or_extra_content(candidate):
    (candidate / "README.md").write_text("modified")
    (candidate / "evaluation.json").write_text("{}")
    errors = check_tree(candidate)
    assert any("hash mismatch: README.md" in error for error in errors)
    assert any("Unexpected candidate files" in error for error in errors)


def test_distribution_source_identity_verifies_complete_provenance(candidate, monkeypatch):
    from docker import distribution

    _init_candidate_git(candidate)
    monkeypatch.setattr(distribution, "ROOT", candidate)
    identity = distribution.source_identity()
    assert (
        identity["source_dirty"] is json.loads((candidate / PROVENANCE).read_text())["source_dirty"]
    )
    assert len(identity["files"]) == len(
        selected_files(json.loads((candidate / "docs/MINIMAL_MAINLINE_SURFACE.json").read_text()))
    )


def test_distribution_source_identity_accepts_extracted_candidate(candidate, monkeypatch):
    from docker import distribution

    monkeypatch.setattr(distribution, "ROOT", candidate)

    identity = distribution.source_identity()

    assert identity["files"]


def test_distribution_source_identity_ignores_python_cache_in_extracted_candidate(
    candidate, monkeypatch
):
    from docker import distribution

    cache = candidate / "src/common/__pycache__"
    cache.mkdir()
    (cache / "local.cpython-312.pyc").write_bytes(b"runtime cache")
    monkeypatch.setattr(distribution, "ROOT", candidate)

    identity = distribution.source_identity()

    assert identity["files"]


def test_distribution_source_identity_rejects_unexpected_extracted_file(candidate, monkeypatch):
    from docker import distribution

    (candidate / "unlisted.txt").write_text("not part of this release\n")
    monkeypatch.setattr(distribution, "ROOT", candidate)

    with pytest.raises(ValueError, match="Extracted distribution inventory differs"):
        distribution.source_identity()


@pytest.mark.parametrize(
    "path",
    [
        "src/pipeline/main.py",
        "configs/dense_full_pipeline.yaml",
        "models/mmr/mmr_classifier_best.pth",
    ],
)
def test_distribution_source_identity_rejects_tampered_runtime_bytes(candidate, monkeypatch, path):
    from docker import distribution

    _init_candidate_git(candidate)
    target = candidate / path
    target.write_bytes(target.read_bytes() + b"\nchanged")
    monkeypatch.setattr(distribution, "ROOT", candidate)
    with pytest.raises(ValueError, match=f"distribution content hash mismatch: {path}"):
        distribution.source_identity()


def test_distribution_source_identity_rejects_missing_and_unexpected_files(candidate, monkeypatch):
    from docker import distribution

    _init_candidate_git(candidate)
    monkeypatch.setattr(distribution, "ROOT", candidate)
    (candidate / "README.md").unlink()
    with pytest.raises(ValueError, match="missing or unsafe distributed file: README.md"):
        distribution.source_identity()


def test_distribution_source_identity_rejects_unexpected_file(candidate, monkeypatch):
    from docker import distribution

    _init_candidate_git(candidate)
    (candidate / "unlisted.txt").write_text("not part of this release\n")
    monkeypatch.setattr(distribution, "ROOT", candidate)
    with pytest.raises(ValueError, match="checkout is dirty"):
        distribution.source_identity()


def test_distribution_source_identity_rejects_provenance_inventory_mismatch(candidate, monkeypatch):
    from docker import distribution

    _init_candidate_git(candidate)
    provenance_path = candidate / PROVENANCE
    provenance = json.loads(provenance_path.read_text())
    provenance["files"].pop("README.md")
    provenance_path.write_text(json.dumps(provenance))
    monkeypatch.setattr(distribution, "ROOT", candidate)
    with pytest.raises(ValueError, match="file selection differs from manifest"):
        distribution.source_identity()


def test_candidate_gitignore_keeps_supported_help_command_checkout_clean(candidate):
    _init_candidate_git(candidate)

    result = subprocess.run(
        ["python3", "docker/distribution.py", "--help"],
        cwd=candidate,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert (
        subprocess.check_output(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            cwd=candidate,
            text=True,
        )
        == ""
    )


def _init_candidate_git(candidate: Path) -> None:
    for command in (
        ["git", "init", "-q"],
        ["git", "config", "user.name", "Distribution test"],
        ["git", "config", "user.email", "distribution-test@example.invalid"],
        ["git", "add", "-f", "-A"],
        ["git", "commit", "-qm", "fixture candidate"],
    ):
        subprocess.run(command, cwd=candidate, capture_output=True, text=True, check=True)


def test_materializer_rejects_existing_output_and_symlink(tmp_path):
    with pytest.raises(ValueError, match="already exists"):
        materialize(ROOT, tmp_path)
    source = tmp_path / "source"
    source.mkdir()
    (source / "docs").mkdir()
    data = json.loads((ROOT / "docs/MINIMAL_MAINLINE_SURFACE.json").read_text())
    (source / "docs/MINIMAL_MAINLINE_SURFACE.json").write_text(json.dumps(data))
    (source / "Dockerfile").symlink_to(ROOT / "Dockerfile")
    with pytest.raises(ValueError, match="unsafe source"):
        materialize(source, tmp_path / "isolated")


@pytest.mark.parametrize(
    "path",
    ["../secret", "/absolute", "src/**", "a/../b", "a//b", ".git/config", PROVENANCE],
)
def test_manifest_rejects_non_exact_or_unsafe_paths(path):
    data = {
        k: []
        for k in (
            "runtime_bundle_patterns",
            "distribution_support_patterns",
            "distribution_metadata_patterns",
        )
    }
    data["runtime_bundle_patterns"] = [{"pattern": path, "role": "fixture"}]
    with pytest.raises(ValueError):
        selected_files(data)


def test_geometry_compatibility_exports_and_numerical_contract():
    from src.common import barline_evaluation, barline_geometry

    for name in ("expand_barline_box", "barline_iou", "barline_vertical_overlap"):
        assert getattr(barline_evaluation, name) is getattr(barline_geometry, name)
    assert barline_geometry.BARLINE_DEFAULT_MIN_WIDTH == 12
    assert barline_geometry.BARLINE_X_MARGIN == 3
    assert barline_geometry.BARLINE_Y_MARGIN == 3
    assert barline_geometry.expand_barline_box((10, 20, 11, 40)) == (1, 17, 19, 43)
    assert barline_geometry.expand_barline_box((11, 40, 10, 20)) == (1, 17, 19, 43)
    assert barline_geometry.barline_iou((10, 20, 11, 40), (12, 20, 13, 40)) == 0.8
    assert barline_geometry.barline_vertical_overlap((10, 20, 11, 40), (12, 30, 13, 50)) == 0.5
    with pytest.raises(ValueError, match="min_width"):
        barline_geometry.expand_barline_box((1, 2, 3, 4), min_width=0)


def test_release_launcher_uses_pinned_image_and_isolated_paths(tmp_path, monkeypatch):
    from docker import distribution

    image_id = "sha256:fixture"
    captures = []
    calls = []

    def capture(command):
        captures.append(command)
        if command[:3] == ["docker", "image", "inspect"]:
            return json.dumps(
                [
                    {
                        "Id": image_id,
                        "Config": {
                            "Labels": {
                                "pdfscore.runtime.asset_contract": "v1",
                                "pdfscore.runtime.source_fingerprint": "fixture-source",
                            }
                        },
                    }
                ]
            )
        return "runtime"

    monkeypatch.setattr(distribution, "capture", capture)
    monkeypatch.setattr(
        distribution,
        "source_identity",
        lambda: {"source_commit": "fixture", "source_branch": "release"},
    )
    monkeypatch.setattr(distribution, "runtime_fingerprint", lambda root: "runtime")
    monkeypatch.setattr(
        distribution.subprocess, "call", lambda command, **kw: calls.append(command) or 0
    )
    pdf = tmp_path / "source.pdf"
    pdf.write_bytes(b"%PDF-")
    monkeypatch.setattr(
        "sys.argv",
        [
            "distribution.py",
            "--image",
            "release-tag",
            "run",
            str(pdf),
            "--output",
            str(tmp_path / "output"),
            "--pages",
            "1",
        ],
    )
    assert distribution.main() == 0
    assert captures[1][captures[1].index("--entrypoint") + 1] == "/opt/venv_pipeline/bin/python"
    assert image_id in calls[0] and image_id in calls[1]
    assert f"{tmp_path}:/input:ro" in calls[1]
    assert f"{(tmp_path / 'output').resolve()}:/results" in calls[1]
    assert "-m" in calls[1] and "docker.distribution_job" in calls[1]
    assert "--expected-fingerprint-value" in calls[0]
    if hasattr(os, "getuid"):
        # #565: preflight and every job container write as the launching user.
        for call in calls:
            assert call[call.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"
    # #522: the release launcher mounts no OMR-DLN weight.
    assert not any("OMR_DLN_MODEL_PATH" in part for part in calls[1])

    # A later review uses the same external output without dirtying the distribution.
    handoff = tmp_path / "output/job-one/review/manual_correction_input.json"
    handoff.parent.mkdir(parents=True)
    handoff.write_text("{}")
    monkeypatch.setattr(
        "sys.argv",
        [
            "distribution.py",
            "review",
            "--output",
            str(tmp_path / "output"),
            "--handoff",
            str(handoff),
        ],
    )
    assert distribution.main() == 0
    assert "tools.review_correction.server" in calls[-1]
    assert "--prepare-review" in calls[-2]
    assert calls[-1][calls[-1].index("--network") + 1] == "host"
    assert "-p" not in calls[-1]
    assert calls[-2][calls[-2].index("--network") + 1] == "none"


def _review_on_docker_desktop(tmp_path, monkeypatch, port_args):
    from docker import distribution

    calls = []

    def capture(command):
        if command[:2] == ["docker", "info"]:
            return "Docker Desktop"
        if command[:3] == ["docker", "image", "inspect"]:
            labels = {
                "pdfscore.runtime.asset_contract": "v1",
                "pdfscore.runtime.source_fingerprint": "fixture-source",
            }
            return json.dumps([{"Id": "sha256:fixture", "Config": {"Labels": labels}}])
        return "runtime"

    monkeypatch.setattr(distribution, "capture", capture)
    monkeypatch.setattr(
        distribution,
        "source_identity",
        lambda: {"source_commit": "fixture", "source_branch": "release"},
    )
    monkeypatch.setattr(distribution, "runtime_fingerprint", lambda root: "runtime")
    monkeypatch.setattr(
        distribution.subprocess, "call", lambda command, **kw: calls.append(command) or 0
    )
    handoff = tmp_path / "output/job-one/review/manual_correction_input.json"
    handoff.parent.mkdir(parents=True)
    handoff.write_text("{}")
    monkeypatch.setattr(
        "sys.argv",
        [
            "distribution.py",
            "review",
            "--output",
            str(tmp_path / "output"),
            "--handoff",
            str(handoff),
            *port_args,
        ],
    )
    return distribution, calls


def test_docker_desktop_review_publishes_only_on_host_loopback(tmp_path, monkeypatch):
    distribution, calls = _review_on_docker_desktop(tmp_path, monkeypatch, ["--port", "8011"])
    assert distribution.main() == 0
    prepare, serve = calls[-2:]
    assert prepare[prepare.index("--network") + 1] == "none"
    assert "-p" not in prepare
    assert serve[serve.index("--network") + 1] == "bridge"
    # The host keeps the application's port, as its Host/Origin validation requires.
    assert serve[serve.index("-p") + 1] == "127.0.0.1:8011:8012"
    assert serve[serve.index("-m") + 1] == "docker.review_relay"
    assert serve[serve.index("--port") + 1] == "8011"
    assert serve[serve.index("--relay-port") + 1] == "8012"


@pytest.mark.parametrize("desktop", [False, True])
def test_browser_jobs_launcher_reuses_preflight_and_loopback(tmp_path, monkeypatch, desktop):
    distribution, calls = _review_on_docker_desktop(tmp_path, monkeypatch, [])
    monkeypatch.setattr(distribution, "uses_docker_desktop", lambda: desktop)
    monkeypatch.setattr(
        "sys.argv",
        ["distribution.py", "serve", "--output", str(tmp_path / "output"), "--port", "8011"],
    )
    assert distribution.main() == 0
    preflight, serve = calls
    assert preflight[preflight.index("--network") + 1] == "none"
    assert serve[serve.index("--network") + 1] == ("bridge" if desktop else "host")
    assert serve[serve.index("-m") + 1] == "tools.browser_jobs.server"
    assert serve[serve.index("--output") + 1] == "/results"
    assert "--handoff" not in serve and "--prepare-review" not in serve
    if desktop:
        assert serve[serve.index("-p") + 1] == "127.0.0.1:8011:8012"
        assert serve[serve.index("--relay-port") + 1] == "8012"
    else:
        assert "-p" not in serve and "--relay-port" not in serve


def test_docker_desktop_review_keeps_relay_port_distinct_at_range_end(tmp_path, monkeypatch):
    distribution, calls = _review_on_docker_desktop(tmp_path, monkeypatch, ["--port", "65535"])
    assert distribution.main() == 0
    assert calls[-1][calls[-1].index("-p") + 1] == "127.0.0.1:65535:65534"


def test_docker_desktop_review_rejects_port_it_cannot_publish_before_docker(tmp_path, monkeypatch):
    distribution, calls = _review_on_docker_desktop(tmp_path, monkeypatch, ["--port", "0"])
    with pytest.raises(ValueError, match="--port between 1 and 65535"):
        distribution.main()
    assert len(calls) == 1  # Only the runtime preflight, no review container.


def test_review_relay_forwards_gateway_and_refuses_other_peers(tmp_path):
    import socket
    import threading

    from docker.review_relay import default_gateway, serve_relay

    routes = tmp_path / "route"
    routes.write_text(
        "Iface Destination Gateway Flags\n"
        "eth0 000011AC 00000000 0001\n"
        "eth0 00000000 010011AC 0003\n",
        encoding="ascii",
    )
    assert default_gateway(routes) == "172.17.0.1"
    routes.write_text("Iface Destination Gateway Flags\n", encoding="ascii")
    with pytest.raises(ValueError, match="default gateway"):
        default_gateway(routes)

    def relay_to(allowed_peer):
        listener = socket.create_server(("127.0.0.1", 0))
        threading.Thread(
            target=serve_relay,
            args=(listener,),
            kwargs={"target_port": upstream.getsockname()[1], "allowed_peer": allowed_peer},
            daemon=True,
        ).start()
        return socket.create_connection(listener.getsockname(), timeout=5)

    with socket.create_server(("127.0.0.1", 0)) as upstream:
        upstream.settimeout(5)
        with relay_to("127.0.0.1") as client:
            client.sendall(b"request")
            client.shutdown(socket.SHUT_WR)
            accepted, _ = upstream.accept()
            with accepted:
                assert accepted.recv(16) == b"request"
                assert accepted.recv(16) == b""
                accepted.sendall(b"response")
            assert client.recv(16) == b"response"
            assert client.recv(16) == b""
        with relay_to("192.0.2.1") as refused:
            assert refused.recv(16) == b""


def test_launcher_accepts_ignored_output_only_in_development_checkout(tmp_path, monkeypatch):
    from docker import distribution

    root = tmp_path / "checkout"
    (root / "temp").mkdir(parents=True)
    (root / "kept").mkdir()
    (root / "kept/file.txt").write_text("tracked\n")
    (root / ".gitignore").write_text("temp/\nkept/\n")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-f", "kept/file.txt"], check=True)
    monkeypatch.setattr(distribution, "ROOT", root)

    assert distribution.is_ignored_development_output(root / "temp/results")
    assert not distribution.is_ignored_development_output(root)
    assert not distribution.is_ignored_development_output(root / "results")
    assert not distribution.is_ignored_development_output(root / ".git/results")
    # An ignored pattern does not make a directory holding tracked files disposable.
    assert not distribution.is_ignored_development_output(root / "kept")

    (root / "DISTRIBUTION_PROVENANCE.json").write_text("{}")
    assert not distribution.is_ignored_development_output(root / "temp/results")


@pytest.mark.parametrize("git_checkout", [False, True])
@pytest.mark.parametrize("command", ["run", "review"])
@pytest.mark.parametrize("location", ["root", "child", "symlink"])
def test_launcher_rejects_internal_output_before_identity_or_docker(
    candidate, tmp_path, monkeypatch, git_checkout, command, location
):
    from docker import distribution

    if git_checkout:
        _init_candidate_git(candidate)
    output = candidate if location == "root" else candidate / "results"
    if location == "symlink":
        alias = tmp_path / "alias"
        alias.symlink_to(candidate, target_is_directory=True)
        output = alias / "results"
    monkeypatch.setattr(distribution, "ROOT", candidate)
    monkeypatch.setattr(
        distribution, "source_identity", lambda: pytest.fail("must reject output before identity")
    )
    args = ["distribution.py", command, "--output", str(output)]
    args += [str(tmp_path / "source.pdf")] if command == "run" else ["--handoff", "unused.json"]
    monkeypatch.setattr("sys.argv", args)
    with pytest.raises(ValueError, match="outside the distribution root"):
        distribution.main()
    assert not (candidate / "results").exists()


def test_local_review_bridge_preserves_original_and_rebinds_paths(tmp_path):
    import hashlib

    from docker.distribution_job import prepare_local_review

    package = tmp_path / "job-one"
    review = package / "review"
    review.mkdir(parents=True)
    handoff = review / "manual_correction_input.json"
    handoff.write_text(json.dumps({"source_job_id": "job-one", "pages": []}))
    original = package / ".engine-retained/runs/job-one/manifest.json"
    original.parent.mkdir(parents=True)
    source = {
        "run_dir": "/results/job-one/.engine-work/runs/job-one",
        "config": {"detection": {"cnn_threshold": 0.4965248107910156}},
        "pages": [{"image": "/results/job-one/.engine-work/runs/job-one/inputs/images/page.png"}],
    }
    original.write_text(json.dumps(source))
    original_bytes = original.read_bytes()
    result_path = package / "result.json"
    result_path.write_text(
        json.dumps(
            {"artifacts": [{"reference": "review/manual_correction_input.json", "sha256": "old"}]}
        )
    )
    digest = prepare_local_review(package)
    assert original.read_bytes() == original_bytes
    local = json.loads(original.with_name("local_manifest.json").read_text())
    assert local["config"] == source["config"]
    assert Path(local["pages"][0]["image"]).is_relative_to(package / ".engine-retained")
    assert (
        local["local_distribution_source"]["original_manifest_sha256"]
        == hashlib.sha256(original_bytes).hexdigest()
    )
    assert json.loads(result_path.read_text())["artifacts"][0]["sha256"] == digest
    payload = json.loads(handoff.read_text())
    assert (review / payload["source_manifest"]).resolve() == original.with_name(
        "local_manifest.json"
    )
    assert prepare_local_review(package) == digest


@pytest.mark.parametrize(
    ("case", "error_code"),
    [
        ("invalid", "input_pdf_invalid"),
        ("encrypted", "input_pdf_encrypted"),
        ("pages", "request_page_out_of_range"),
    ],
)
def test_local_job_persists_early_pdf_failure(tmp_path, monkeypatch, capsys, case, error_code):
    import fitz

    from docker import distribution_job
    from src.pipeline.engine_executor import PipelineJobExecutor

    pdf = tmp_path / "source.pdf"
    if case == "invalid":
        pdf.write_bytes(b"not a PDF")
    else:
        document = fitz.open()
        document.new_page()
        options = (
            {"encryption": fitz.PDF_ENCRYPT_AES_256, "owner_pw": "owner", "user_pw": "secret"}
            if case == "encrypted"
            else {}
        )
        document.save(pdf, **options)
        document.close()
    output = tmp_path / "new-results"
    monkeypatch.setattr(
        distribution_job,
        "PipelineJobExecutor",
        lambda **kwargs: PipelineJobExecutor(
            **kwargs,
            job_id_factory=lambda: "job-early-failure",
            pipeline_runner=lambda *args, **kwargs: pytest.fail("input must fail before inference"),
        ),
    )
    args = ["distribution_job", str(pdf), "--output", str(output)]
    if case == "pages":
        args += ["--pages", "3"]
    monkeypatch.setattr("sys.argv", args)
    assert distribution_job.main() == 1
    persisted = json.loads((output / "job-early-failure/result.json").read_text())
    printed = json.loads(capsys.readouterr().out)
    assert persisted["status"] == printed["status"] == "failed"
    assert persisted["failure"]["code"] == printed["failure"]["code"] == error_code
    assert "debug_context" not in persisted["failure"]
    assert not (output / "job-early-failure/.engine-work").exists()


def test_local_job_does_not_persist_result_through_job_directory_symlink(tmp_path, monkeypatch):
    from docker import distribution_job
    from src.pipeline.engine_executor import PipelineJobExecutor

    output = tmp_path / "results"
    output.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (output / "job-fixed").symlink_to(outside, target_is_directory=True)
    pdf = tmp_path / "invalid.pdf"
    pdf.write_bytes(b"not a PDF")
    monkeypatch.setattr(
        distribution_job,
        "PipelineJobExecutor",
        lambda **kwargs: PipelineJobExecutor(**kwargs, job_id_factory=lambda: "job-fixed"),
    )
    monkeypatch.setattr("sys.argv", ["distribution_job", str(pdf), "--output", str(output)])
    with pytest.raises(ValueError, match="inside the output root"):
        distribution_job.main()
    assert not (outside / "result.json").exists()


@pytest.mark.parametrize("failing_step", ["prepare_local_review", "atomic_bytes"])
def test_local_job_records_publication_failure_and_keeps_output(
    tmp_path, monkeypatch, failing_step
):
    from docker import distribution_job
    from src.pipeline.engine_contract import JobStatus

    output = tmp_path / "results"
    package = output / "job-published"
    log = package / ".engine-retained/runs/job-published/pipeline.log"

    def executor_factory(**_kwargs):
        def execute(_request, *, on_progress=None):
            log.parent.mkdir(parents=True)
            log.write_text("pipeline\n")
            (package / "final").mkdir()
            return SimpleNamespace(
                job_id="job-published",
                status=JobStatus.SUCCEEDED,
                artifacts=(),
                to_json=lambda: "{}",
            )

        return execute

    def fail(*_args, **_kwargs):
        raise OSError("synthetic publication failure")

    monkeypatch.setattr(distribution_job, "prepare_local_review", lambda _package: "sha")
    monkeypatch.setattr(distribution_job, "replace", lambda result, **_changes: result)
    monkeypatch.setattr(distribution_job, "atomic_bytes", lambda *_args: None)
    monkeypatch.setattr(distribution_job, failing_step, fail)
    with pytest.raises(OSError, match="synthetic publication failure"):
        distribution_job.run_local_job(
            tmp_path / "score.pdf", output, executor_factory=executor_factory
        )

    record = json.loads((package / "failure_record.json").read_text())
    assert record["stage"] == "local_publication" and record["exception_type"] == "OSError"
    assert str(tmp_path) not in json.dumps(record)
    assert "synthetic publication failure" in log.read_text()
    assert (package / "final").is_dir() and log.read_text().startswith("pipeline\n")


@pytest.mark.parametrize(
    ("security_options", "expected"),
    [('["name=seccomp,profile=builtin"]', True), ('["name=rootless"]', False)],
)
def test_launcher_runs_containers_as_launching_user(monkeypatch, security_options, expected):
    from docker import distribution

    monkeypatch.setattr(distribution, "capture", lambda _command: security_options)
    monkeypatch.setattr(distribution.os, "getuid", lambda: 1234, raising=False)
    monkeypatch.setattr(distribution.os, "getgid", lambda: 5678, raising=False)
    arguments = distribution.container_user_arguments()
    if expected:
        assert arguments[arguments.index("--user") + 1] == "1234:5678"
        assert {"HOME=/tmp", "USER=pdfscore", "LOGNAME=pdfscore"} <= set(arguments)
    else:
        assert arguments == []


def test_windows_host_launcher_leaves_container_user_to_docker(monkeypatch):
    from docker import distribution

    monkeypatch.delattr(distribution.os, "getuid", raising=False)
    monkeypatch.setattr(distribution, "capture", lambda _command: pytest.fail("no Docker call"))
    assert distribution.container_user_arguments() == []


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX ownership")
def test_launcher_refuses_results_owned_by_another_user(tmp_path, monkeypatch):
    from docker import distribution

    output = tmp_path / "results with space"
    (output / "job-one").mkdir(parents=True)
    (output / ".browser-jobs.lock").write_bytes(b"")
    distribution.require_owned_results(output)
    distribution.require_owned_results(tmp_path / "not-created-yet")

    user = os.getuid() + 1
    monkeypatch.setattr(distribution.os, "getuid", lambda: user)
    monkeypatch.setattr(
        distribution, "source_identity", lambda: pytest.fail("refused before Docker")
    )
    monkeypatch.setattr("sys.argv", ["distribution.py", "serve", "--output", str(output)])
    with pytest.raises(ValueError, match="job-one") as refused:
        distribution.main()
    assert f"sudo chown -R {user}:{os.getgid()} '{output}'" in str(refused.value)

    monkeypatch.setattr(distribution.os, "getuid", lambda: 0)
    distribution.require_owned_results(output)


def test_canonical_direct_run_discovers_established_external_images(tmp_path, monkeypatch):
    from src.pipeline.core import load_yaml
    from src.pipeline.orchestrator import PipelineOrchestrator
    from src.pipeline.utils.images import collect_images

    config = load_yaml(ROOT / "configs/dense_full_pipeline.yaml")
    assert config["steps"]["pdf_to_images"] is False
    assert config["inputs"]["pdf_to_images"]["output_dir"] == "data/evaluation2/images"
    monkeypatch.chdir(tmp_path)
    image = tmp_path / "data/evaluation2/images/page_001.png"
    image.parent.mkdir(parents=True)
    image.touch()  # Discovery does not decode the file or run inference.
    run_dir = tmp_path / "run"
    orchestrator = PipelineOrchestrator(config, "direct-run", run_dir)
    orchestrator._validate_external_image_inputs(config["inputs"]["pdf_to_images"])
    assert [p.resolve() for p in collect_images(config, run_dir)] == [image]
    assert not (tmp_path / "logs/input_images").exists()


def test_isolated_pdf_config_removes_develop_input_dependency(candidate, tmp_path):
    from src.pipeline.core import load_yaml
    from src.pipeline.engine_executor import PipelineJobExecutor

    executor = PipelineJobExecutor(
        input_root=tmp_path,
        artifact_root=tmp_path / "results",
        base_config_path=candidate / "configs/dense_full_pipeline.yaml",
    )
    config = executor._load_config()
    request_config = executor._write_config(
        config,
        input_path=tmp_path / "input.pdf",
        pages=(1,),
        job_id="isolated",
        work_root=tmp_path / "work",
    )
    resolved = load_yaml(request_config)
    assert resolved["steps"]["pdf_to_images"] is True
    assert resolved["steps"]["overlay"] is False
    assert "output_dir" not in resolved["inputs"]["pdf_to_images"]
    assert not (candidate / "data").exists()


def test_isolated_probe_imports_do_not_load_develop_optional_modules(candidate):
    import sys

    script = """
import sys
sys.path.insert(0, sys.argv[1])
import src.pipeline.probe_detector
import src.pipeline.steps.probe_scan
import src.pipeline.steps.numbering_phases
assert not any(name in sys.modules for name in (
    'src.pipeline.probe_detector.debug', 'src.pipeline.utils.wide_split_utils',
    'src.measure_numbering.cli'))
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", script, str(candidate)],
        cwd=candidate,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_candidate_contains_sr_cache_and_keeps_unset_worker_path(candidate):
    """Exercise the isolated release, not imports from the develop checkout."""
    module_path = "src/pipeline/detection/sr_compiler_cache.py"
    provenance = json.loads((candidate / PROVENANCE).read_text())
    assert module_path in provenance["files"]
    assert (candidate / module_path).is_file()
    code = """
import builtins
import os
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from src.pipeline.detection.sr_compiler_cache import validate_compiler_counters
assert 'torch' not in sys.modules
validate_compiler_counters({'stats': {'unique_graphs': 1},
                           'inductor': {'fxgraph_cache_hit': 1},
                           'aot_autograd': {'total': 1, 'ok': 1}})
from src.pipeline.detection import current_sr_batch_worker as worker
os.environ.pop('PDFSCORE_SR_COMPILER_CACHE', None)
original_import = builtins.__import__
def reject_managed_cache(name, *args, **kwargs):
    if name == 'src.pipeline.detection.sr_compiler_cache':
        raise AssertionError('cache-unset worker imported managed cache')
    return original_import(name, *args, **kwargs)
builtins.__import__ = reject_managed_cache
calls = []
def existing_run(request, result):
    calls.append((request, result))
    return result
worker._run = existing_run
request, result = Path('request.json'), Path('result.json')
assert worker.run(request, result) == result
assert calls == [(request, result)]
assert 'torch' not in sys.modules
"""
    result = subprocess.run(
        ["python3", "-I", "-c", code, str(candidate)],
        cwd=candidate,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
