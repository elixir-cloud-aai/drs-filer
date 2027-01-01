"""Tests for the names, gates, publishing conditions and checks of the workflows."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tomllib
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
# Job IDs and names of `ci.yml`, as in the other repositories of the org
JOBS = {
    "title": "PR title",
    "lint": "Lint",
    "docs": "Docs",
    "test": "Test (${{ matrix.database }})",
    "chart": "Chart",
    "chart-install": "Chart install",
    "smoke": "Smoke test",
    "readiness": "Release readiness",
    "push": "Push image",
    "scan": "Scan image",
    "publish": "Publish image",
    "passed": "CI passed",
}
# Job IDs and names of `release.yml`, as in the other repositories of the org
RELEASE_JOBS = {
    "prepare": "Prepare release",
    "push": "Push release image",
    "scan": "Scan release image",
    "release-image": "Release image",
    "notify": "Notify Pubgrade",
    "publish": "Publish release",
}
# Third-party actions are pinned to a full commit, with the version as comment
PINNED = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
SCAN_ACTION = "elixir-cloud-aai/.github/actions/scan-image"
# Pubgrade's action, pinned to the commit of its release v0.3.0
NOTIFY_ACTION = "elixir-cloud-aai/Pubgrade/actions/notify"
NOTIFY_USES = f"{NOTIFY_ACTION}@344a58adc1c871135f86c404eb33ed91011886ad"
# A chart file name as the release workflow packages it
CHART = "drs-filer-1.2.3.tgz"
# The digest of a release run's image, and another one
DIGEST = "sha256:" + "a" * 64
OTHER_DIGEST = "sha256:" + "b" * 64


def _load(path: Path) -> dict[str, Any]:
    """Load a workflow file.

    Args:
        path: The path of the workflow file.

    Returns:
        The workflow.
    """
    workflow: dict[str, Any] = yaml.safe_load(path.read_text())
    return workflow


def _ci() -> dict[str, Any]:
    """Load `ci.yml`.

    Returns:
        The workflow.
    """
    return _load(WORKFLOWS / "ci.yml")


def _release() -> dict[str, Any]:
    """Load `release.yml`.

    Returns:
        The workflow.
    """
    return _load(WORKFLOWS / "release.yml")


def _steps(job: dict[str, Any], action: str) -> list[dict[str, Any]]:
    """Get the steps of a job that use an action.

    Args:
        job: The job.
        action: The action, without its ref (e.g., `actions/checkout`).

    Returns:
        The steps that use the action.
    """
    return [
        step
        for step in job.get("steps", [])
        if step.get("uses", "").startswith(f"{action}@")
    ]


def _release_steps(job_id: str) -> dict[str, dict[str, Any]]:
    """Get the steps of a job of the release workflow by name.

    Args:
        job_id: The ID of the job.

    Returns:
        The steps of the job, by name (which are unique).
    """
    steps = _load(WORKFLOWS / "release.yml")["jobs"][job_id]["steps"]
    named = {step["name"]: step for step in steps}
    assert len(named) == len(steps)
    return named


def _shared_action(uses: str, name: str) -> bool:
    """Check whether a step uses a shared action of `elixir-cloud-aai/.github`.

    Args:
        uses: The `uses` of the step.
        name: The name of the action, e.g., `check-release`.

    Returns:
        Whether `uses` is the action pinned to a full commit SHA.
    """
    pattern = rf"elixir-cloud-aai/\.github/actions/{re.escape(name)}@[0-9a-f]{{40}}"
    return re.fullmatch(pattern, uses) is not None


def test_workflow_files() -> None:
    """The workflows are `ci.yml`, `release.yml` and `scan.yml`."""
    names = {path.name: _load(path)["name"] for path in WORKFLOWS.iterdir()}
    assert names == {"ci.yml": "CI", "release.yml": "Release", "scan.yml": "Scan"}


def test_triggers() -> None:
    """CI runs on pull requests and pushes to `dev`, without path filters."""
    # PyYAML (YAML 1.1) reads the key `on` as `True`
    workflow: dict[Any, Any] = _ci()
    triggers = workflow[True]
    assert triggers["push"] == {"branches": ["dev"]}
    assert triggers["pull_request"]["branches"] == ["dev"]
    # `edited`, so that the title check follows title changes
    assert "edited" in triggers["pull_request"]["types"]
    for trigger in triggers.values():
        assert not {"paths", "paths-ignore"} & set(trigger)


def test_release_triggers() -> None:
    """Releases run for version tags only; the scan weekly and on demand."""
    release: dict[Any, Any] = _release()
    assert release[True] == {"push": {"tags": ["v*"]}}
    scan: dict[Any, Any] = _load(WORKFLOWS / "scan.yml")
    assert set(scan[True]) == {"schedule", "workflow_dispatch"}


def test_job_names() -> None:
    """The jobs have the org's IDs and names."""
    for workflow, expected in ((_ci(), JOBS), (_release(), RELEASE_JOBS)):
        jobs = workflow["jobs"]
        assert {job_id: job["name"] for job_id, job in jobs.items()} == expected


def test_job_names_unique() -> None:
    """Job names are unique across all workflows (they name the checks)."""
    names = [
        job["name"]
        for path in sorted(WORKFLOWS.glob("*.yml"))
        for job in _load(path)["jobs"].values()
    ]
    assert len(names) == len(set(names))


def test_gate_needs_all_jobs() -> None:
    """The gate needs every other job and runs whatever their results."""
    jobs = _ci()["jobs"]
    gate = jobs["passed"]
    assert set(gate["needs"]) == set(jobs) - {"passed"}
    assert gate["if"] == "always()"
    step = gate["steps"][0]
    assert step["uses"].startswith("elixir-cloud-aai/.github/actions/gate@")
    assert step["with"]["needs"] == "${{ toJSON(needs) }}"


def test_publish_condition() -> None:
    """`push` and `publish` run, and may be skipped, exactly where `PUBLISH` says.

    The gate allows them to be skipped only where their condition is false.
    """
    workflow = _ci()
    publish = workflow["env"]["PUBLISH"]
    jobs = workflow["jobs"]
    condition = jobs["push"]["if"]
    assert publish == f"${{{{ {condition} }}}}"
    assert "github.event_name == 'push'" in condition
    assert jobs["publish"]["if"] == condition
    allowed = jobs["passed"]["steps"][0]["with"]["allow-skipped"]
    assert f"!({condition}) && 'push'" in allowed
    assert f"!({condition}) && 'publish'" in allowed


def test_publish_after_checks() -> None:
    """The `dev` image is tagged only after all checks passed, from `dev-images`.

    `push` pushes by digest alongside the checks; `publish` needs every
    other job but the title check and the gate.
    """
    jobs = _ci()["jobs"]
    assert set(jobs["publish"]["needs"]) == set(jobs) - {"title", "publish", "passed"}
    for job_id in ("push", "publish"):
        assert jobs[job_id]["environment"] == "dev-images"
    assert jobs["push"]["permissions"] == {"contents": "read"}
    assert jobs["publish"]["permissions"] == {
        "contents": "read",
        "id-token": "write",
        "attestations": "write",
    }


def test_upstream_owner() -> None:
    """`ci.yml` marks upstream runs by the owner `elixir-cloud-aai` only.

    A typo in, or an inverted, owner check would quietly change upstream runs
    (e.g., release readiness findings to warnings), so every check compares
    with `==`.
    """
    text = (WORKFLOWS / "ci.yml").read_text()
    checks = re.findall(r"github\.repository_owner\s*(\S+)\s*'([^']*)'", text)
    assert checks
    assert len(checks) == text.count("github.repository_owner")
    assert set(checks) == {("==", "elixir-cloud-aai")}


def test_secrets_in_environments() -> None:
    """Only jobs in the `dev-images` or `release` environment use secrets.

    The Docker Hub secrets are kept in these environments (branch `dev` and
    required reviewers), not as repository secrets; Codecov's token is the
    only repository secret.
    """
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for name, job in _load(path)["jobs"].items():
            text = yaml.safe_dump(job)
            used = set(re.findall(r"secrets\.([A-Z_]+)", text)) - {"CODECOV_TOKEN"}
            if used:
                environment = job.get("environment")
                if isinstance(environment, dict):
                    environment = environment["name"]
                expected = "release" if path.name == "release.yml" else "dev-images"
                assert environment == expected, f"{path.name}: {name}"


def test_release_environment() -> None:
    """The release jobs with credentials need approval in `release`.

    The other jobs, `publish` with `contents: write` included, have no
    environment, and so no access to its secrets.
    """
    jobs = _release()["jobs"]
    assert jobs["push"]["environment"] == "release"
    assert jobs["release-image"]["environment"]["name"] == "release"
    assert jobs["notify"]["environment"] == "release"
    for job_id in ("prepare", "scan", "publish"):
        assert "environment" not in jobs[job_id], job_id


def test_notify_job() -> None:
    """The release workflow notifies Pubgrade once the image is tagged.

    `notify` needs `release-image`, which tags the image `X.Y.Z`, so that
    the subscribed deployments find the tag, and runs only if both
    `PUBGRADE_URL` and the repository variable `PUBGRADE_REPOSITORY_ID` are
    set (so that releases of repositories not registered at Pubgrade don't
    wait for its approval), in the `release` environment (which holds its
    token), without permissions. No other job needs it, so that a failed
    notification never holds up the release. Its only step is Pubgrade's
    action, pinned to the commit of v0.3.0, with the image as tagged
    (without `docker.io/`) and the release tag.
    """
    workflow = _load(WORKFLOWS / "release.yml")
    jobs = workflow["jobs"]
    notify = jobs["notify"]
    assert notify["name"] == "Notify Pubgrade"
    assert notify["needs"] == ["prepare", "release-image"]
    assert notify["if"] == (
        "vars.PUBGRADE_URL != '' && vars.PUBGRADE_REPOSITORY_ID != ''"
    )
    assert notify["runs-on"] == "ubuntu-latest"
    assert notify["timeout-minutes"] == 10
    assert notify["environment"] == "release"
    assert notify["permissions"] == {}
    for job_id, job in jobs.items():
        needs = job.get("needs", [])
        assert "notify" not in ([needs] if isinstance(needs, str) else needs), job_id
    (step,) = notify["steps"]
    assert step["name"] == "Notify Pubgrade"
    assert step["uses"] == NOTIFY_USES
    assert step["with"] == {
        "url": "${{ vars.PUBGRADE_URL }}",
        "repository-id": "${{ vars.PUBGRADE_REPOSITORY_ID }}",
        "token": "${{ secrets.PUBGRADE_TOKEN }}",
        "image": "${{ vars.DOCKERHUB_ORG || 'elixircloud' }}/drs-filer"
        ":${{ needs.prepare.outputs.version }}",
        "git-tag": "${{ github.ref_name }}",
    }
    # The image that `release-image` tags (`IMAGE_NAME`), without the registry
    repository, _ = step["with"]["image"].split(":${{", maxsplit=1)
    assert workflow["env"]["IMAGE_NAME"] == f"docker.io/{repository}"
    lines = [
        line.strip()
        for line in (WORKFLOWS / "release.yml").read_text().splitlines()
        if NOTIFY_ACTION in line
    ]
    assert lines == [f"uses: {NOTIFY_USES} # v0.3.0"]


def test_image_name() -> None:
    """The workflows publish and scan the same image, of `DOCKERHUB_ORG`."""
    expected = "docker.io/${{ vars.DOCKERHUB_ORG || 'elixircloud' }}/drs-filer"
    for name in ("ci.yml", "release.yml", "scan.yml"):
        assert _load(WORKFLOWS / name)["env"]["IMAGE_NAME"] == expected


def test_scan_jobs() -> None:
    """Images are scanned in jobs without credentials or signing identity.

    The Trivy action resolves the Trivy binary at run time, so the jobs that
    run it have no environment (and so no Docker Hub secrets), no secrets
    and no permissions beyond reading the repository and uploading to code
    scanning. Each workflow has exactly one such job, `scan`.
    """
    for path in sorted(WORKFLOWS.glob("*.yml")):
        jobs = _load(path)["jobs"]
        scanning = [name for name, job in jobs.items() if _steps(job, SCAN_ACTION)]
        assert scanning == ["scan"], path.name
        job = jobs["scan"]
        assert "environment" not in job, path.name
        assert "secrets." not in yaml.safe_dump(job), path.name
        assert set(job["permissions"].items()) <= {
            ("contents", "read"),
            ("security-events", "write"),
        }, path.name


def test_publish_after_scan() -> None:
    """Images are attested, signed and tagged only after the scan passed.

    `push` pushes the image by digest with SBOM and provenance attestations;
    `publish` of `ci.yml` and `release-image` of `release.yml` need `scan`
    (which scans that digest), attest the digest's build provenance and sign
    it (keyless, with the job's OIDC token) before they tag it.
    """
    for name, signing in (("ci.yml", "publish"), ("release.yml", "release-image")):
        jobs = _load(WORKFLOWS / name)["jobs"]
        assert "push" in jobs["scan"]["needs"], name
        (scan,) = _steps(jobs["scan"], SCAN_ACTION)
        image = scan["with"]["image"]
        if name == "release.yml":
            assert image == "${{ env.IMAGE_NAME }}@${{ needs.push.outputs.digest }}"
        else:
            # The pushed digest where `push` runs (see "Determine image")
            assert image == "${{ steps.image.outputs.image }}"
            (determine,) = (s for s in jobs["scan"]["steps"] if s.get("id") == "image")
            assert determine["env"]["DIGEST"] == "${{ needs.push.outputs.digest }}"
            assert 'echo "image=${IMAGE_NAME}@${DIGEST}"' in determine["run"]
        assert "scan" in jobs[signing]["needs"], name
        if name == "release.yml":
            # No condition: `always()` or `!cancelled()` would sign and tag an
            # image whose scan failed
            assert "if" not in jobs["scan"]
            assert "if" not in jobs[signing]
        (build,) = _steps(jobs["push"], "docker/build-push-action")
        assert build["with"]["sbom"] is True, name
        assert build["with"]["provenance"] == "mode=max", name
        assert "push-by-digest=true" in build["with"]["outputs"], name
        assert "tags" not in build["with"], name
        publish = jobs[signing]
        assert publish["permissions"]["id-token"] == "write", name
        assert publish["permissions"]["attestations"] == "write", name
        steps = {step["name"]: step for step in publish["steps"]}
        attest = steps["Attest build provenance"]
        assert attest["uses"].startswith("actions/attest-build-provenance@")
        assert attest["with"]["subject-digest"] == "${{ env.DIGEST }}", name
        assert attest["with"]["push-to-registry"] is True, name
        sign = steps["Sign image"]
        assert sign["run"] == 'cosign sign --yes "${IMAGE_NAME}@${DIGEST}"', name
        # Steps of `ci.yml` run only for the head of the branch, as the tags
        assert attest.get("if") == sign.get("if") == steps["Tag image"].get("if")
        names = list(steps)
        assert names.index("Attest build provenance") < names.index("Tag image")
        assert names.index("Sign image") < names.index("Tag image")


def test_release_chart_checked() -> None:
    """The release workflow checks the chart before attesting and signing it.

    `release-image` downloads the chart artifact, which any job of the run
    could replace, so it checks that `dist/` holds exactly the file that
    `prepare` packaged (its name and SHA-256, as outputs of `prepare`) before
    anything, the image included, is attested or signed. Only that file is
    attested and signed. The wiring and order of the steps are checked here,
    the script itself by `test_release_chart_check_runs`.
    """
    release = _load(WORKFLOWS / "release.yml")["jobs"]
    prepare = release["prepare"]
    assert prepare["outputs"]["chart_file"] == "${{ steps.chart.outputs.file }}"
    assert prepare["outputs"]["chart_sha256"] == "${{ steps.chart.outputs.sha256 }}"
    packaging = {step["name"]: step for step in prepare["steps"]}
    assert packaging["Package chart"]["id"] == "chart"
    # Re-runs of all jobs replace the chart, so its checksum is the new one
    assert packaging["Upload chart"]["with"]["overwrite"] is True
    steps = {step["name"]: step for step in release["release-image"]["steps"]}
    assert steps["Download chart"]["with"] == {"name": "chart", "path": "dist/"}
    check = steps["Check chart"]
    # A failed check stops the job
    assert "continue-on-error" not in check
    assert "if" not in check
    assert check["env"]["FILE"] == "${{ needs.prepare.outputs.chart_file }}"
    assert check["env"]["SHA256"] == "${{ needs.prepare.outputs.chart_sha256 }}"
    chart = "dist/${{ needs.prepare.outputs.chart_file }}"
    assert steps["Attest chart provenance"]["with"]["subject-path"] == chart
    assert steps["Sign chart"]["env"]["CHART"] == chart
    sign = steps["Sign chart"]["run"].splitlines()
    assert (
        sign[0] == 'cosign sign-blob --yes --bundle "${CHART}.sigstore.json" "${CHART}"'
    )
    names = list(steps)
    assert names.index("Download chart") < names.index("Check chart")
    # A rejected chart leaves the image (pushed untagged by `push`) without
    # GitHub attestation, signature and tags too
    assert names.index("Check chart") < names.index("Attest build provenance")
    assert names.index("Check chart") < names.index("Sign image")
    assert names.index("Check chart") < names.index("Attest chart provenance")
    assert names.index("Check chart") < names.index("Sign chart")
    assert names.index("Sign chart") < names.index("Upload chart signature")
    # A failed chart signature leaves no tagged image without a signed chart
    assert names.index("Upload chart signature") < names.index(
        "Check whether this is the highest release"
    )
    assert names.index("Upload chart signature") < names.index("Tag image")


def test_release_chart_signature_passed() -> None:
    """`publish` attaches exactly the chart and the bundle of `release-image`.

    `release-image` records the SHA-256 of the chart's Sigstore bundle and
    uploads the bundle as the artifact `chart-signature`; `publish` downloads
    it next to the chart and checks both, the script by `test_publish_chart_check_runs`.
    """
    jobs = _load(WORKFLOWS / "release.yml")["jobs"]
    release_image = jobs["release-image"]
    assert release_image["outputs"]["chart_bundle_sha256"] == (
        "${{ steps.sign-chart.outputs.sha256 }}"
    )
    steps = _release_steps("release-image")
    assert steps["Sign chart"]["id"] == "sign-chart"
    # The output that `publish` checks the bundle against
    assert steps["Sign chart"]["run"].splitlines()[1:] == [
        'echo "sha256=$(sha256sum "${CHART}.sigstore.json" | cut -d \' \' -f 1)"'
        ' >> "${GITHUB_OUTPUT}"'
    ]
    upload = steps["Upload chart signature"]["with"]
    assert upload["name"] == "chart-signature"
    assert (
        upload["path"] == "dist/${{ needs.prepare.outputs.chart_file }}.sigstore.json"
    )
    assert upload["overwrite"] is True
    publish = _release_steps("publish")
    assert publish["Download chart"]["with"] == {"name": "chart", "path": "dist/"}
    download = publish["Download chart signature"]
    assert "if" not in download
    assert download["with"] == {"name": "chart-signature", "path": "dist/"}
    check = publish["Check chart"]
    assert "if" not in check
    assert check["env"] == {
        "FILE": "${{ needs.prepare.outputs.chart_file }}",
        "SHA256": "${{ needs.prepare.outputs.chart_sha256 }}",
        "BUNDLE_SHA256": "${{ needs.release-image.outputs.chart_bundle_sha256 }}",
    }
    names = list(publish)
    assert names.index("Download chart signature") < names.index("Check chart")
    assert names.index("Check chart") < names.index("Create release")
    # The shared action attaches exactly these files
    assets = publish["Create release"]["with"]["assets"].splitlines()
    assert assets == [
        "dist/${{ needs.prepare.outputs.chart_file }}",
        "dist/${{ needs.prepare.outputs.chart_file }}.sigstore.json",
    ]


def test_release_chart_packaged() -> None:
    """The release packages the chart with the library and the published image.

    The package has the release version as `version` and `appVersion` (the
    default tag of the image), the library chart in the version of
    `Chart.lock`, and the published image (`IMAGE_NAME`, also in forks with
    another `DOCKERHUB_ORG`) without a tag of its own; the packaged files are
    checked, not only the copy that is packaged.
    """
    steps = _release()["jobs"]["prepare"]["steps"]
    step = {step["name"]: step for step in steps}["Package chart"]
    assert step["env"] == {
        "VERSION": "${{ steps.version.outputs.version }}",
        "CHART_VERSION": "${{ steps.version.outputs.chart_version }}",
    }
    script = " ".join(step["run"].replace("\\\n", " ").split())
    assert "helm dependency build deployment" in script
    assert "(cd deployment && sha256sum -c charts.sha256)" in script
    assert '--version "${CHART_VERSION}" --app-version "${VERSION}"' in script
    assert 'image="${IMAGE_NAME}"' in script
    assert (
        "IMAGE=\"${image}\" yq -i '.drsFiler.image = strenv(IMAGE)'"
        ' "${chart}/values.yaml"'
    ) in script
    assert 'python scripts/chart_readme.py "${chart}/README.md" "v${VERSION}"' in script
    assert 'helm lint "${chart}" --strict -f deployment/ci/test-values.yaml' in script
    packaged = 'tar -xzOf "${package}" drs-filer/'
    assert f'{packaged}README.md | cmp - "${{chart}}/README.md"' in script
    assert (
        f'{packaged}charts/foca-common/Chart.yaml | yq .version)"' in script
        and "\"$(yq '.dependencies[0].version' deployment/Chart.lock)\"" in script
    )
    assert f'{packaged}values.yaml | yq .drsFiler.image)" == "${{image}}" ]]' in script
    assert f'{packaged}values.yaml | yq .drsFiler.tag)" == "" ]]' in script
    assert f'{packaged}Chart.yaml | yq .appVersion)" == "${{VERSION}}" ]]' in script
    # No legacy value is set
    assert "drs_filer" not in step["run"]


def test_release_chart_image_value() -> None:
    """The values that the release checks are those of the chart's app image."""
    values = yaml.safe_load((ROOT / "deployment" / "values.yaml").read_text())
    assert values["drsFiler"]["image"] == "docker.io/elixircloud/drs-filer"
    assert values["drsFiler"]["tag"] == ""


def test_release_tag_checked_first() -> None:
    """The release tag is checked before any script of the tagged commit runs.

    The shared action `check-release` checks the tag (annotated, signature
    verified by GitHub, pointing to the commit of the run), the commit (on
    `main`, CI passed for a push of it to `dev`) and `CITATION.cff` from the
    GitHub API; no script of the commit runs before it, and the scripts that
    run later get no token.
    """
    prepare = _load(WORKFLOWS / "release.yml")["jobs"]["prepare"]
    steps = {step["name"]: step for step in prepare["steps"]}
    # From the list, so that a second step of the same name is seen
    names = [step["name"] for step in prepare["steps"]]
    assert len(names) == len(steps)
    # Only the namespace check (no code of the commit), the checkout and
    # Python come first; Python with a fixed version only (no
    # `python-version-file` or cache, which read files of the commit)
    assert names[:4] == [
        "Check image namespace",
        "Check out repository",
        "Set up Python",
        "Check release tag and commit",
    ]
    assert set(steps["Set up Python"]["with"]) == {"python-version"}
    check = steps["Check release tag and commit"]
    assert _shared_action(check["uses"], "check-release")
    assert check["id"] == "release"
    assert "if" not in check
    # The defaults: the tag and commit of the run, `main`, CI of `dev`, and
    # `CITATION.cff`; setuptools-scm takes the package version from the tag
    assert "with" not in check
    assert prepare["permissions"] == {"contents": "read", "actions": "read"}
    assert prepare["outputs"]["sha"] == "${{ steps.release.outputs.sha }}"
    derive = steps["Derive release version"]
    assert derive["id"] == "version"
    assert "scripts/release_version.py outputs" in derive["run"]
    assert "GH_TOKEN" not in prepare.get("env", {})
    for name, step in steps.items():
        if "run" in step:
            assert "GH_TOKEN" not in step.get("env", {}), name


def test_release_notes_checked_first() -> None:
    """`prepare` checks the curated notes and the repository before building.

    The notes must exist (the shared action `publish-release` needs them) and
    pass the repository's own check (`scripts/release_notes.py check`, which
    also rejects links to versions that move);
    `publish-release` with `check-only` also checks them in its format, the
    tag and that no published release of the tag exists, with the inputs
    that `publish` passes.
    """
    prepare = _load(WORKFLOWS / "release.yml")["jobs"]["prepare"]
    steps = _release_steps("prepare")
    names = list(steps)
    notes = steps["Check release notes"]
    assert "if" not in notes
    assert "scripts/release_notes.py check" in notes["run"]
    shared = steps["Check release notes and repository"]
    assert _shared_action(shared["uses"], "publish-release")
    assert "if" not in shared
    assert shared["with"] == {
        "notes": "docs/releases/${{ steps.version.outputs.version }}.md",
        "commit": "${{ steps.release.outputs.sha }}",
        "prerelease": "${{ steps.version.outputs.prerelease }}",
        "check-only": "true",
    }
    assert prepare["outputs"]["prerelease"] == (
        "${{ steps.version.outputs.prerelease }}"
    )
    publish = _release_steps("publish")["Create release"]
    assert _shared_action(publish["uses"], "publish-release")
    assert "if" not in publish
    assert publish["with"]["notes"] == (
        "docs/releases/${{ needs.prepare.outputs.version }}.md"
    )
    assert publish["with"]["commit"] == "${{ needs.prepare.outputs.sha }}"
    assert publish["with"]["prerelease"] == "${{ needs.prepare.outputs.prerelease }}"
    assert "check-only" not in publish["with"]
    for later in ("Package chart", "Upload chart"):
        assert names.index("Check release notes") < names.index(later)
        assert names.index("Check release notes and repository") < names.index(later)


@pytest.mark.parametrize(
    ("notes", "passes"),
    [
        pytest.param("Intro.\n\n## Fixes\n\n- A fix (#1, #2)\n", True, id="good"),
        pytest.param(None, False, id="missing"),
        pytest.param("Intro. TODO\n\n## Fixes\n\n- A fix (#1, #2)\n", False, id="todo"),
        pytest.param(
            "Intro.\n\n## Fixes\n\n- A fix FIXME (#1, #2)\n", False, id="fixme"
        ),
        pytest.param("## Fixes\n\n- A fix (#1, #2)\n", False, id="no-intro"),
        pytest.param(
            "See [docs](https://drs-filer.readthedocs.io/en/latest/).\n",
            False,
            id="unversioned-link",
        ),
    ],
)
def test_release_notes_check_runs(
    tmp_path: Path, notes: str | None, passes: bool
) -> None:
    """The notes check of `prepare` fails for missing or unfinished notes.

    The step's script runs as in `test_release_chart_check_runs`; `python`
    runs `scripts/release_notes.py`.

    Args:
        tmp_path: The working directory of the step.
        notes: The curated notes of the release, if any.
        passes: Whether the check passes.
    """
    if notes is not None:
        (tmp_path / "docs" / "releases").mkdir(parents=True)
        (tmp_path / "docs" / "releases" / "1.2.3.md").write_text(notes)
    result = _run_notes_check(tmp_path)
    assert (result.returncode == 0) == passes, result.stdout + result.stderr
    if notes is None:
        assert "docs/releases/1.2.3.md is missing" in result.stdout


@pytest.mark.parametrize("link", ["file", "directory", "dangling"])
def test_release_notes_check_rejects_links(tmp_path: Path, link: str) -> None:
    """Notes behind a symbolic link are rejected, also if they are valid.

    The shared action would follow the link, next to its token.

    Args:
        tmp_path: The working directory of the step.
        link: What is a link: the notes (to a file, or `dangling`), or the
            directory `docs/releases`.
    """
    target = tmp_path / "elsewhere"
    target.mkdir()
    if link != "dangling":
        (target / "1.2.3.md").write_text("Intro.\n")
    (tmp_path / "docs").mkdir()
    releases = tmp_path / "docs" / "releases"
    if link == "directory":
        releases.symlink_to(target)
    else:
        releases.mkdir()
        (releases / "1.2.3.md").symlink_to(target / "1.2.3.md")
    result = _run_notes_check(tmp_path)
    assert result.returncode != 0
    assert "not a symbolic link" in result.stdout


def _run_notes_check(cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run the notes check of `prepare` for version 1.2.3.

    Args:
        cwd: The working directory, which gets the script and `python`.

    Returns:
        The finished process.
    """
    bash = shutil.which("bash")
    assert bash
    script = _release_steps("prepare")["Check release notes"]["run"]
    (cwd / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "release_notes.py", cwd / "scripts")
    bin_dir = cwd / "bin"
    bin_dir.mkdir()
    (bin_dir / "python").symlink_to(sys.executable)
    return subprocess.run(  # noqa: S603 (fixed arguments, no shell)
        [bash, "--noprofile", "--norc", "-e", "-c", script],
        capture_output=True,
        text=True,
        cwd=cwd,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "VERSION": "1.2.3",
        },
        check=False,
    )


def test_image_namespace_checked() -> None:
    """Releases of forks publish only to the fork's Docker Hub organization.

    The first step of `prepare` fails unless the run is
    upstream's (owner `elixir-cloud-aai`) or `DOCKERHUB_ORG` names another
    organization than upstream's, so that a test tag in a fork never pushes
    to `elixircloud` with credentials that may reach it. The script is
    tested by `test_image_namespace_check_runs`.
    """
    step = _release_steps("prepare")["Check image namespace"]
    assert "if" not in step
    assert step["env"] == {
        "UPSTREAM": "${{ github.repository_owner == 'elixir-cloud-aai' }}",
        "DOCKERHUB_ORG": "${{ vars.DOCKERHUB_ORG }}",
    }


@pytest.mark.parametrize(
    ("upstream", "org", "passes"),
    [
        pytest.param("true", "", True, id="upstream"),
        pytest.param("true", "elixircloud", True, id="upstream-org"),
        pytest.param("false", "", False, id="fork-default"),
        pytest.param("false", "elixircloud", False, id="fork-upstream-org"),
        pytest.param("false", "someone", True, id="fork-own-org"),
    ],
)
def test_image_namespace_check_runs(
    tmp_path: Path, upstream: str, org: str, passes: bool
) -> None:
    """The namespace check passes upstream and for forks with their own org.

    Args:
        tmp_path: The working directory of the step.
        upstream: Whether the run is upstream's (`true` or `false`).
        org: The value of `DOCKERHUB_ORG` (empty if unset).
        passes: Whether the check passes.
    """
    bash = shutil.which("bash")
    assert bash
    script = _release_steps("prepare")["Check image namespace"]["run"]
    result = subprocess.run(  # noqa: S603 (fixed arguments, no shell)
        [bash, "--noprofile", "--norc", "-e", "-c", script],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={**os.environ, "UPSTREAM": upstream, "DOCKERHUB_ORG": org},
        check=False,
    )
    assert (result.returncode == 0) == passes, result.stdout + result.stderr
    if not passes:
        assert "::error::" in result.stdout


def test_release_pins_checked_first() -> None:
    """`prepare` rejects pins of development versions before it packages."""
    steps = _release_steps("prepare")
    names = list(steps)
    check = steps["Check that dependencies are releases"]
    assert "if" not in check
    assert check["run"] == "python scripts/check_release_pins.py"
    assert names.index("Check that dependencies are releases") < names.index(
        "Package chart"
    )


@pytest.mark.parametrize(
    ("extra", "rename", "tamper", "empty", "file", "sha256", "passes"),
    [
        pytest.param(None, None, False, False, CHART, None, True, id="good"),
        pytest.param(None, None, True, False, CHART, None, False, id="wrong-hash"),
        # Sorts before the chart
        pytest.param("other.tgz", None, False, False, CHART, None, False, id="extra"),
        # Sorts after the chart, so only the count rejects it
        pytest.param("zzz", None, False, False, CHART, None, False, id="extra-after"),
        pytest.param(".hidden", None, False, False, CHART, None, False, id="hidden"),
        pytest.param(
            None, "drs-filer-9.9.9.tgz", False, False, CHART, None, False, id="renamed"
        ),
        pytest.param(None, None, False, True, CHART, None, False, id="empty"),
        pytest.param(None, None, False, False, "../x.tgz", None, False, id="bad-name"),
        pytest.param(
            None,
            "drs-filer-1.tar",
            False,
            False,
            "drs-filer-1.tar",
            None,
            False,
            id="not-tgz",
        ),
        pytest.param(None, None, False, False, CHART, "abc", False, id="bad-hash"),
        pytest.param(None, None, False, False, CHART, "", False, id="no-hash"),
        pytest.param(None, None, False, False, CHART, "A" * 64, False, id="upper-hash"),
    ],
)
def test_release_chart_check_runs(
    tmp_path: Path,
    extra: str | None,
    rename: str | None,
    tamper: bool,
    empty: bool,
    file: str,
    sha256: str | None,
    passes: bool,
) -> None:
    """The chart check of `release-image` passes only for the chart of `prepare`.

    The step's script runs with the options of GitHub's default shell for
    steps without `shell:` (`bash -e`, no `pipefail`) in a directory whose
    `dist/` holds the downloaded artifact. It needs `bash`
    and GNU `sha256sum`, as on the GitHub runners.

    Args:
        tmp_path: The working directory of the step.
        extra: A file added to the artifact, if any.
        rename: The name the chart is renamed to in the artifact, if any.
        tamper: Whether the chart's content is changed after packaging.
        empty: Whether the artifact holds no file at all.
        file: The chart file name output by `prepare`.
        sha256: The checksum output by `prepare` (that of the chart if None).
        passes: Whether the check passes.
    """
    bash = shutil.which("bash")
    assert bash
    script = _release_steps("release-image")["Check chart"]["run"]
    dist = tmp_path / "dist"
    dist.mkdir()
    chart = dist / CHART
    chart.write_bytes(b"chart")
    digest = hashlib.sha256(chart.read_bytes()).hexdigest()
    if tamper:
        chart.write_bytes(b"other chart")
    if rename:
        chart.rename(dist / rename)
    if extra:
        (dist / extra).write_bytes(b"extra")
    if empty:
        chart.unlink()
    result = subprocess.run(  # noqa: S603 (fixed arguments, no shell)
        [bash, "--noprofile", "--norc", "-e", "-c", script],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            **os.environ,
            "FILE": file,
            "SHA256": digest if sha256 is None else sha256,
        },
        check=False,
    )
    assert (result.returncode == 0) == passes, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("bundle", "extra", "tamper", "bundle_sha256", "passes"),
    [
        pytest.param(True, None, False, None, True, id="release"),
        pytest.param(True, None, "chart", None, False, id="tampered-chart"),
        pytest.param(False, None, False, None, False, id="no-bundle"),
        pytest.param(True, None, "bundle", None, False, id="tampered-bundle"),
        pytest.param(True, None, False, "", False, id="no-bundle-hash"),
        pytest.param(True, None, False, "abc", False, id="bad-bundle-hash"),
        pytest.param(True, "zzz", False, None, False, id="extra"),
        # As many files as expected, but another one than the bundle
        pytest.param(False, f"{CHART}.x", False, None, False, id="other"),
    ],
)
def test_publish_chart_check_runs(
    tmp_path: Path,
    bundle: bool,
    extra: str | None,
    tamper: str | None,
    bundle_sha256: str | None,
    passes: bool,
) -> None:
    """The chart check of `publish` passes only for the files to attach.

    These are the chart of `prepare` and its Sigstore bundle from
    `release-image`, and nothing else; the step's script runs as in
    `test_release_chart_check_runs`.

    Args:
        tmp_path: The working directory of the step.
        bundle: Whether `dist/` holds the chart's bundle.
        extra: A file added to `dist/`, if any.
        tamper: The file changed after `prepare` packaged the chart and
            `release-image` signed it (`chart` or `bundle`), if any.
        bundle_sha256: The checksum output by `release-image` (that of the
            bundle if None).
        passes: Whether the check passes.
    """
    bash = shutil.which("bash")
    assert bash
    script = _release_steps("publish")["Check chart"]["run"]
    dist = tmp_path / "dist"
    dist.mkdir()
    chart = dist / CHART
    chart.write_bytes(b"chart")
    signature = dist / f"{CHART}.sigstore.json"
    signature.write_bytes(b"bundle")
    digest = hashlib.sha256(b"bundle").hexdigest()
    if tamper == "bundle":
        signature.write_bytes(b"other bundle")
    if tamper == "chart":
        chart.write_bytes(b"other chart")
    if not bundle:
        signature.unlink()
    if extra:
        (dist / extra).write_bytes(b"extra")
    result = subprocess.run(  # noqa: S603 (fixed arguments, no shell)
        [bash, "--noprofile", "--norc", "-e", "-c", script],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            **os.environ,
            "FILE": CHART,
            "SHA256": hashlib.sha256(b"chart").hexdigest(),
            "BUNDLE_SHA256": digest if bundle_sha256 is None else bundle_sha256,
        },
        check=False,
    )
    assert (result.returncode == 0) == passes, result.stdout + result.stderr


def test_version_tag_checked_first() -> None:
    """A re-run of all jobs never moves the version tag of the image.

    `release-image` checks the image tag `X.Y.Z` right after the chart,
    before it logs in to Docker Hub, attests, signs or tags anything: a tag
    of another digest (e.g., after a re-run of all jobs, which builds a new
    one) fails the job, so that a released image never changes. A published
    GitHub release of the tag already fails `prepare` (`publish-release`
    with `check-only`). The script is tested by
    `test_version_tag_check_runs`.
    """
    steps = _release_steps("release-image")
    names = list(steps)
    check = steps["Check the version tag"]
    assert "if" not in check
    assert "continue-on-error" not in check
    assert '"${IMAGE_NAME}:${VERSION}"' in check["run"]
    assert names.index("Check chart") < names.index("Check the version tag")
    for later in (
        "Log in to Docker Hub",
        "Attest build provenance",
        "Sign image",
        "Tag image",
        "Attest chart provenance",
        "Sign chart",
    ):
        assert names.index("Check the version tag") < names.index(later), later


@pytest.mark.parametrize(
    ("inspect", "passes"),
    [
        pytest.param("not-found", True, id="untagged"),
        pytest.param(DIGEST, True, id="rerun-failed-jobs"),
        pytest.param(OTHER_DIGEST, False, id="new-digest"),
        pytest.param("error", False, id="registry-error"),
    ],
)
def test_version_tag_check_runs(tmp_path: Path, inspect: str, passes: bool) -> None:
    """The version tag check passes only for no tag or a tag of the digest.

    The step's script runs as in `test_release_chart_check_runs`, with a
    stand-in for `docker` (the digest of the image tag); `jq` is needed, as
    on the GitHub runners.

    Args:
        tmp_path: The working directory of the step.
        inspect: What inspecting the image tag gives: `not-found`, the
            digest it points to, or `error` (e.g., a rate limit).
        passes: Whether the check passes.
    """
    bash = shutil.which("bash")
    assert bash and shutil.which("jq")
    script = _release_steps("release-image")["Check the version tag"]["run"]
    (tmp_path / "manifest.json").write_text(json.dumps({"digest": inspect}))
    if inspect == "not-found":
        answer = (
            'echo "ERROR: docker.io/elixircloud/drs-filer:1.2.3: not found" >&2; exit 1'
        )
    elif inspect == "error":
        answer = 'echo "ERROR: toomanyrequests: rate limit" >&2; exit 1'
    else:
        answer = f'cat "{tmp_path}/manifest.json"'
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "docker"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        '[[ "$*" == "buildx imagetools inspect $IMAGE_NAME:1.2.3 '
        '--format {{ json .Manifest }}" ]] || exit 2\n'
        f"{answer}\n"
    )
    stub.chmod(0o755)
    result = subprocess.run(  # noqa: S603 (fixed arguments, no shell)
        [bash, "--noprofile", "--norc", "-e", "-c", script],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "VERSION": "1.2.3",
            "DIGEST": DIGEST,
            "IMAGE_NAME": "docker.io/elixircloud/drs-filer",
        },
        check=False,
    )
    assert (result.returncode == 0) == passes, result.stdout + result.stderr
    if inspect == OTHER_DIGEST:
        assert f"points to {OTHER_DIGEST}" in result.stdout
        assert "release a new patch version" in result.stdout
    if inspect == "error":
        assert "rate limit" in result.stdout


def test_release_published_last() -> None:
    """The GitHub release is created by the last job, after the image's tags.

    `publish` needs `release-image`, which signs and tags the image, and no
    job needs `publish`. It has the token that may write releases, but no
    environment (and so no secrets) and no signing identity, which only
    `release-image` has. Releases are published one at a time, so that the
    shared action decides the latest release in order.
    """
    jobs = _load(WORKFLOWS / "release.yml")["jobs"]
    publish = jobs["publish"]
    assert publish["needs"] == ["prepare", "release-image"]
    assert "if" not in publish
    assert "environment" not in publish
    assert "secrets." not in yaml.safe_dump(publish)
    assert publish["permissions"] == {"contents": "write"}
    assert publish["concurrency"] == {
        "group": "${{ github.workflow }}-publish-release",
        "cancel-in-progress": False,
    }
    assert list(_release_steps("publish"))[-1] == "Create release"
    for job_id, job in jobs.items():
        needs = job.get("needs", [])
        assert "publish" not in ([needs] if isinstance(needs, str) else needs), job_id
    release_image = jobs["release-image"]
    assert release_image["needs"] == ["prepare", "push", "scan"]
    assert release_image["environment"]["name"] == "release"
    assert release_image["permissions"] == {
        "contents": "read",
        "id-token": "write",
        "attestations": "write",
    }
    signing = {
        job_id
        for job_id, job in jobs.items()
        if "id-token" in job.get("permissions", {})
    }
    assert signing == {"release-image"}


def test_release_commit_checked_out() -> None:
    """All jobs after `prepare` use the commit that it checked.

    The tags that decide `latest` are fetched just before, so that a re-run
    of an older release doesn't move `latest` back.
    """
    for job_id in ("push", "scan", "release-image", "publish"):
        checkout = _release_steps(job_id)["Check out repository"]
        assert checkout["with"]["ref"] == "${{ needs.prepare.outputs.sha }}", job_id
    steps = _release_steps("release-image")
    latest = steps["Check whether this is the highest release"]
    assert latest["run"].startswith("git fetch --quiet --force --tags origin")


@pytest.mark.parametrize(
    ("event", "notes", "passes", "level"),
    [
        pytest.param(
            "push", "Intro.\n\n## Fixes\n\n- A fix (#1, #2)\n", True, None, id="good"
        ),
        pytest.param("push", None, False, "error", id="missing"),
        pytest.param("pull_request", None, True, "warning", id="missing-pr"),
        pytest.param("push", "Intro. TODO\n", False, "error", id="todo"),
        pytest.param("push", "Intro. FIXME\n", False, "error", id="fixme"),
    ],
)
def test_readiness_notes(
    tmp_path: Path, event: str, notes: str | None, passes: bool, level: str | None
) -> None:
    """CI's release readiness reports missing or unfinished curated notes.

    For a version in `CITATION.cff` without a tag, missing notes are a
    finding (the release needs them): an error on pushes upstream, a warning
    on pull requests. The step's script runs with stand-ins for `git` (no
    tag) and the pin check (passes); `python` runs `scripts/release_notes.py`.

    Args:
        tmp_path: The working directory of the step.
        event: The event of the run.
        notes: The curated notes of the version, if any.
        passes: Whether the step passes.
        level: The level of the annotation expected, if any.
    """
    bash = shutil.which("bash")
    assert bash
    steps = _load(WORKFLOWS / "ci.yml")["jobs"]["readiness"]["steps"]
    script = {step["name"]: step for step in steps}["Check pins and release notes"][
        "run"
    ]
    (tmp_path / "CITATION.cff").write_text("cff-version: 1.2.0\nversion: 1.2.3\n")
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "release_notes.py", tmp_path / "scripts")
    (tmp_path / "scripts" / "check_release_pins.py").write_text("")
    if notes is not None:
        (tmp_path / "docs" / "releases").mkdir(parents=True)
        (tmp_path / "docs" / "releases" / "1.2.3.md").write_text(notes)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python").symlink_to(sys.executable)
    stub = bin_dir / "git"
    stub.write_text("#!/usr/bin/env bash\n")
    stub.chmod(0o755)
    result = subprocess.run(  # noqa: S603 (fixed arguments, no shell)
        [bash, "--noprofile", "--norc", "-e", "-c", script],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "EVENT": event,
            "SHA": "c" * 40,
            "UPSTREAM": "true",
        },
        check=False,
    )
    assert (result.returncode == 0) == passes, result.stdout + result.stderr
    if level is not None:
        assert f"::{level}" in result.stdout + result.stderr
    if notes is None:
        assert "docs/releases/1.2.3.md is missing" in result.stdout


def test_scheduled_scan_waits_for_release() -> None:
    """The weekly scan of `latest` runs only once a stable release exists."""
    steps = _load(WORKFLOWS / "scan.yml")["jobs"]["scan"]["steps"]
    names = [step["name"] for step in steps]
    check = steps[names.index("Check for a stable release")]
    (scan,) = (step for step in steps if step.get("uses", "").startswith(SCAN_ACTION))
    assert names.index(check["name"]) < names.index(scan["name"])
    assert scan["if"] == f"steps.{check['id']}.outputs.found == 'true'"
    assert scan["with"]["image"] == "${{ env.IMAGE_NAME }}:latest"


@pytest.mark.parametrize(
    ("tags", "status", "found"),
    [
        pytest.param("", 0, False, id="no-release"),
        pytest.param("v1.2.3rc1\nv0.3.0b1", 0, False, id="pre-releases-only"),
        pytest.param("v1.2.3rc1\nv1.2.3", 0, True, id="stable"),
        pytest.param("xv1.2.3\nv1.2.3.4\nv1.2", 0, False, id="not-versions"),
        pytest.param("v1.2.3", 1, False, id="lookup-fails"),
    ],
)
def test_scheduled_scan_release_check_runs(
    tmp_path: Path, tags: str, status: int, found: bool
) -> None:
    """The release check finds stable releases and fails if the lookup does.

    The step's script runs as GitHub runs it (`bash -e`), with a stub of
    `gh` that prints the tags of the published releases (or fails).

    Args:
        tmp_path: Directory of the stub and the output file.
        tags: Tags that the stub prints, one per line.
        status: Exit status of the stub.
        found: Whether the step reports a stable release.
    """
    bash = shutil.which("bash")
    assert bash
    steps = _load(WORKFLOWS / "scan.yml")["jobs"]["scan"]["steps"]
    step = {step["name"]: step for step in steps}["Check for a stable release"]
    stub = tmp_path / "gh"
    (tmp_path / "tags").write_text(tags)
    stub.write_text(f'#!{bash}\ncat "{tmp_path / "tags"}"\nexit {status}\n')
    stub.chmod(0o755)
    output = tmp_path / "output"
    output.touch()
    result = subprocess.run(  # noqa: S603 (fixed arguments, no shell)
        [bash, "--noprofile", "--norc", "-e", "-c", step["run"]],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_OUTPUT": str(output),
        },
        check=False,
    )
    assert (result.returncode == 0) == (status == 0), result.stderr
    assert ("found=true" in output.read_text()) == found


def test_verification_commands() -> None:
    """The verification commands name the workflows that sign the images.

    `docs/operations.md` verifies release images and charts with the
    identity of `release.yml` at the release tag (`gh attestation verify`
    and `cosign verify` of the image, both of the chart), and `dev` images
    with that of `ci.yml` at `refs/heads/dev`, so renaming a workflow must
    update them.
    """
    text = " ".join((ROOT / "docs" / "operations.md").read_text().split())
    workflows = re.findall(r"drs-filer/\.github/workflows/([a-z-]+\.yml)", text)
    assert sorted(set(workflows)) == ["ci.yml", "release.yml"]
    assert all((WORKFLOWS / workflow).is_file() for workflow in workflows)
    release = "drs-filer/.github/workflows/release.yml"
    assert text.count(f"{release}@refs/tags/v{{{{ version }}}}") == 2
    assert text.count(f"--signer-workflow elixir-cloud-aai/{release}") == 2
    assert text.count("--source-ref refs/tags/v{{ version }}") == 2
    assert "drs-filer/.github/workflows/ci.yml@refs/heads/dev" in text
    assert "--source-ref refs/heads/dev" in text


def test_actions_pinned() -> None:
    """All actions are pinned to a full commit."""
    for path in WORKFLOWS.glob("*.yml"):
        for job in _load(path)["jobs"].values():
            for step in job.get("steps", []):
                if "uses" in step:
                    assert PINNED.match(step["uses"]), step["uses"]


def test_shared_actions_same_release() -> None:
    """The shared actions of `elixir-cloud-aai/.github` are on one commit."""
    pins = {
        step["uses"].split("@", 1)[1]
        for path in WORKFLOWS.glob("*.yml")
        for job in _load(path)["jobs"].values()
        for step in job.get("steps", [])
        if step.get("uses", "").startswith("elixir-cloud-aai/.github/")
    }
    assert len(pins) == 1


def test_python_of_image() -> None:
    """All jobs use the Python version of the base image."""
    dockerfile = (ROOT / "Dockerfile").read_text()
    match = re.search(r"-py(\d+\.\d+)@", dockerfile)
    assert match
    versions = [
        step["with"]["python-version"]
        for path in WORKFLOWS.glob("*.yml")
        for job in _load(path)["jobs"].values()
        for step in job.get("steps", [])
        if step.get("uses", "").startswith("actions/setup-python@")
    ]
    assert versions
    assert set(versions) == {match[1]}


def test_python_of_tools() -> None:
    """The package, its tools, the docs and development use the image's Python."""
    match = re.search(r"-py(\d+)\.(\d+)@", (ROOT / "Dockerfile").read_text())
    assert match
    version = f"{match[1]}.{match[2]}"
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert project["project"]["requires-python"] == f">={version}"
    assert project["tool"]["ruff"]["target-version"] == f"py{match[1]}{match[2]}"
    assert project["tool"]["mypy"]["python_version"] == version
    classifiers = project["project"]["classifiers"]
    assert f"Programming Language :: Python :: {version}" in classifiers
    assert (ROOT / ".python-version").read_text().strip() == version
    docs = _load(ROOT / ".readthedocs.yaml")
    assert docs["build"]["tools"]["python"] == version


def test_citation_validated() -> None:
    """The lint job validates `CITATION.cff` with a pinned cffconvert."""
    commands = [step.get("run", "") for step in _ci()["jobs"]["lint"]["steps"]]
    assert (
        "pipx run --spec cffconvert==2.0.0 cffconvert --validate -i CITATION.cff"
        in commands
    )
    assert (ROOT / "CITATION.cff").is_file()


def test_no_job_concurrency() -> None:
    """No job of `ci.yml` has a concurrency group of its own.

    A pending job in a group is cancelled when another one arrives, which
    would fail the gate of its run.
    """
    for job in _ci()["jobs"].values():
        assert "concurrency" not in job
