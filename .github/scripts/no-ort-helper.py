#!/usr/bin/env python3
"""Helper for automated upstream sync, no-ort patching, release publishing,
and deduplicated manual-patch issue management on EndzE/Av1an.

Uses only the Python standard library plus git and gh CLI.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import zipfile


MANUAL_PATCH_LABEL = "manual-patch-needed"
MANUAL_PATCH_COLOR = "d93f0b"
MANUAL_PATCH_DESC = "Automated no-ort sync needs a manual patch update"

UPSTREAM_SHA_RE = re.compile(r"<!--\s*upstream-sha:\s*([0-9a-f]{40})\s*-->")
PATCHES_SHA_RE = re.compile(r"<!--\s*patches-sha:\s*([0-9a-f]{16})\s*-->")
FAILED_SHA_RE = re.compile(r"<!--\s*failed-upstream-sha:\s*([0-9a-f]{40}|unknown)\s*-->")
FAILED_STAGE_RE = re.compile(r"<!--\s*failed-stage:\s*([a-z0-9_-]+)\s*-->")


def run(
    *args: str,
    cwd: Path | None = None,
    check: bool = True,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(cwd) if cwd else None,
        check=check,
        capture_output=True,
        text=True,
        input=input_text,
    )


def gh_api(endpoint: str, *args: str, optional: bool = False) -> dict | list | None:
    result = run("gh", "api", endpoint, *args, check=False)
    if optional and result.returncode != 0 and "(HTTP 404)" in result.stderr:
        return None
    if result.returncode != 0:
        raise RuntimeError(
            f"gh api {endpoint} failed (exit {result.returncode}): {result.stderr.strip()}"
        )
    stdout = result.stdout.strip()
    return json.loads(stdout) if stdout else None


def write_github_outputs(path: Path | None, values: dict[str, str]) -> None:
    if not path:
        return
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        for key, value in values.items():
            if "\n" in value:
                delimiter = "EOF_NO_ORT_OUT"
                fh.write(f"{key}<<{delimiter}\n{value}\n{delimiter}\n")
            else:
                fh.write(f"{key}={value}\n")


def compute_patches_hash(patches_dir: Path) -> str:
    hasher = hashlib.sha256()
    patch_files = sorted(patches_dir.glob("*.patch"))
    if not patch_files:
        raise ValueError(f"No *.patch files found in {patches_dir}")
    for patch in patch_files:
        hasher.update(patch.name.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(patch.read_bytes())
        hasher.update(b"\0")
    return hasher.hexdigest()[:16]


def parse_env_value(env_path: Path, key: str, default: str = "") -> str:
    if not env_path.is_file():
        return default
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith(f"{key}="):
            return stripped.split("=", 1)[1].strip()
    return default


def upstream_has_transnetv2_feature(repo_dir: Path) -> bool:
    cargo_toml = repo_dir / "andean-condor" / "Cargo.toml"
    if not cargo_toml.is_file():
        return False
    text = cargo_toml.read_text(encoding="utf-8")
    in_features = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_features = stripped == "[features]"
            continue
        if in_features and re.match(r"^transnetv2\s*=", stripped):
            return True
    return False


def cmd_check(args: argparse.Namespace) -> int:
    repo = os.environ["GITHUB_REPOSITORY"]
    patches_sha = compute_patches_hash(args.patches_dir)

    commit = gh_api(f"repos/{args.upstream_repo}/commits/{args.upstream_branch}")
    assert isinstance(commit, dict)
    upstream_sha = commit["sha"]
    upstream_short = upstream_sha[:8]
    upstream_subject = commit["commit"]["message"].splitlines()[0]

    release = gh_api(f"repos/{repo}/releases/tags/{args.tag}", optional=True)
    last_upstream_sha = ""
    last_patches_sha = ""
    has_zip_asset = False
    if isinstance(release, dict):
        body = release.get("body") or ""
        m_up = UPSTREAM_SHA_RE.search(body)
        if m_up:
            last_upstream_sha = m_up.group(1)
        m_pat = PATCHES_SHA_RE.search(body)
        if m_pat:
            last_patches_sha = m_pat.group(1)
        assets = release.get("assets") or []
        has_zip_asset = any(
            a.get("name") == "av1an-windows-x64.zip" and (a.get("size") or 0) > 0
            for a in assets
        )

    force = args.force.lower() == "true"
    if force:
        should_build, reason = True, "manual force build"
    elif not has_zip_asset:
        should_build, reason = True, "no existing latest release asset"
    elif upstream_sha != last_upstream_sha:
        should_build, reason = True, f"upstream updated ({last_upstream_sha[:8] or 'none'} -> {upstream_short})"
    elif patches_sha != last_patches_sha:
        should_build, reason = True, f"patches updated ({last_patches_sha or 'none'} -> {patches_sha})"
    else:
        should_build, reason = False, f"up to date at {upstream_short} (patches {patches_sha})"

    print(f"Upstream {args.upstream_repo}@{args.upstream_branch}: {upstream_short} ({upstream_subject})")
    print(f"Last released upstream SHA: {last_upstream_sha or 'none'}")
    print(f"Patches SHA: {patches_sha} (last: {last_patches_sha or 'none'})")
    print(f"Decision: should_build={should_build} ({reason})")

    write_github_outputs(
        args.output_file,
        {
            "should_build": "true" if should_build else "false",
            "reason": reason,
            "upstream_sha": upstream_sha,
            "upstream_short": upstream_short,
            "last_upstream_sha": last_upstream_sha,
            "patches_sha": patches_sha,
        },
    )
    return 0


def cmd_apply_patches(args: argparse.Namespace) -> int:
    repo_dir = args.repo_dir.resolve()
    patches_dir = args.patches_dir.resolve()
    transnetv2_upstream = upstream_has_transnetv2_feature(repo_dir)
    zig_version = parse_env_value(repo_dir / ".github" / ".env", "FMETRICS_ZIG_VERSION", "0.16.0")

    stage_script = repo_dir / ".github" / "scripts" / "stage-native-libs.ps1"
    errors: list[str] = []

    if not stage_script.is_file() or "SkipTransNetV2" not in stage_script.read_text(encoding="utf-8"):
        errors.append(
            "Upstream `.github/scripts/stage-native-libs.ps1` is missing or no longer supports `-SkipTransNetV2`."
        )

    applied: list[str] = []
    skipped: list[str] = []

    for patch in sorted(patches_dir.glob("*.patch")):
        if transnetv2_upstream and "optional-transnetv2" in patch.name:
            print(f"Skipping {patch.name}: upstream already defines the `transnetv2` feature.")
            skipped.append(patch.name)
            continue

        print(f"Applying {patch.name}...")
        # Try clean direct apply first; fall back to --3way for minor context shifts.
        res = run("git", "apply", "--whitespace=nowarn", str(patch), cwd=repo_dir, check=False)
        if res.returncode == 0:
            applied.append(patch.name)
            print(f"  Applied cleanly: {patch.name}")
            continue

        print(f"  Direct apply failed for {patch.name}; trying 3-way merge...")
        res_3way = run(
            "git", "apply", "--3way", "--whitespace=nowarn", str(patch), cwd=repo_dir, check=False
        )
        unmerged = run("git", "ls-files", "-u", cwd=repo_dir, check=False).stdout.strip()
        if res_3way.returncode == 0 and not unmerged:
            applied.append(f"{patch.name} (3-way)")
            print(f"  Applied via 3-way merge: {patch.name}")
            continue

        detail_parts = [f"### Failed patch: `{patch.name}`"]
        if res.stderr.strip():
            detail_parts.append(f"**Direct `git apply` stderr:**\n```\n{res.stderr.strip()}\n```")
        if res_3way.stderr.strip():
            detail_parts.append(f"**`git apply --3way` stderr:**\n```\n{res_3way.stderr.strip()}\n```")
        if unmerged:
            conflict_files = sorted(
                {line.split("\t", 1)[1] for line in unmerged.splitlines() if "\t" in line}
            )
            detail_parts.append("**Conflicting files:** " + ", ".join(f"`{f}`" for f in conflict_files))
        errors.append("\n\n".join(detail_parts))
        break

    write_github_outputs(
        args.output_file,
        {
            "transnetv2_upstream": "true" if transnetv2_upstream else "false",
            "zig_version": zig_version,
            "applied_patches": ", ".join(applied) if applied else "none",
            "skipped_patches": ", ".join(skipped) if skipped else "none",
        },
    )

    if errors:
        report = "\n\n".join(errors)
        print(report, file=sys.stderr)
        if args.error_file:
            args.error_file.parent.mkdir(parents=True, exist_ok=True)
            args.error_file.write_text(report + "\n", encoding="utf-8")
        return 1

    print(f"All patches applied cleanly (zig={zig_version}, transnetv2_upstream={transnetv2_upstream}).")
    return 0


def cmd_verify_no_ort_zip(args: argparse.Namespace) -> int:
    forbidden = {"directml.dll", "onnxruntime.dll", "transnetv2.onnx"}
    with zipfile.ZipFile(args.zip_path) as zf:
        found = [
            name for name in zf.namelist() if Path(name).name.lower() in forbidden
        ]
    if found:
        print(f"ERROR: forbidden ORT/TransNetV2 files found in archive: {found}", file=sys.stderr)
        return 1
    print(f"Verified {args.zip_path.name} contains no ORT, DirectML, or TransNetV2 model files.")
    return 0


def cmd_release_notes(args: argparse.Namespace) -> int:
    repo_dir = args.repo_dir.resolve()
    zip_path = args.zip_path.resolve()
    upstream_repo = args.upstream_repo
    upstream_sha = args.upstream_sha
    last_sha = args.last_upstream_sha or ""

    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    sha_file = zip_path.with_name(zip_path.name + ".sha256")
    sha_file.write_text(f"{digest}  {zip_path.name}\n", encoding="utf-8")

    commit_subject = run(
        "git", "log", "-1", "--pretty=format:%s", upstream_sha, cwd=repo_dir
    ).stdout.strip()
    commit_date = run(
        "git", "log", "-1", "--pretty=format:%cs", upstream_sha, cwd=repo_dir
    ).stdout.strip()
    commit_author = run(
        "git", "log", "-1", "--pretty=format:%an", upstream_sha, cwd=repo_dir
    ).stdout.strip()

    use_range = False
    if last_sha and last_sha != upstream_sha:
        anc = run(
            "git", "merge-base", "--is-ancestor", last_sha, upstream_sha, cwd=repo_dir, check=False
        )
        use_range = anc.returncode == 0

    if use_range:
        rev_spec = f"{last_sha}..{upstream_sha}"
        heading = f"Changes since [`{last_sha[:8]}`](https://github.com/{upstream_repo}/commit/{last_sha})"
        compare_line = (
            f" ([full diff](https://github.com/{upstream_repo}/compare/{last_sha[:8]}...{upstream_sha[:8]}))"
        )
    else:
        rev_spec = upstream_sha
        heading = "Recent upstream commits"
        compare_line = ""

    log_args = ["git", "log", rev_spec, "--pretty=format:- [`%h`](https://github.com/" + upstream_repo + "/commit/%H) %s (%an)"]
    if not use_range:
        log_args.extend(["-n", "10"])
    commits_raw = run(*log_args, cwd=repo_dir).stdout.strip()
    commit_lines = [line for line in commits_raw.splitlines() if line.strip()]

    first_chunk = commit_lines[:15]
    rest_chunk = commit_lines[15:]

    size_mb = zip_path.stat().st_size / (1024 * 1024)
    patch_note = (
        "Upstream already includes the optional `transnetv2` feature."
        if args.transnetv2_upstream.lower() == "true"
        else "Built with local optional-`transnetv2` patch (`--no-default-features`)."
    )

    lines = [
        f"<!-- upstream-sha: {upstream_sha} -->",
        f"<!-- patches-sha: {args.patches_sha} -->",
        "",
        f"Automated Windows x64 build of [`{upstream_repo}@{upstream_sha[:8]}`](https://github.com/{upstream_repo}/commit/{upstream_sha}) **without ONNX Runtime / DirectML / TransNetV2**.",
        "",
        f"- **Upstream commit:** [`{upstream_sha[:8]}`](https://github.com/{upstream_repo}/commit/{upstream_sha}) ({commit_date}, {commit_author}) — {commit_subject}",
        f"- **Build mode:** `cargo build --release --no-default-features --bin av1an` ({patch_note})",
        f"- **Archive:** `{zip_path.name}` ({size_mb:.2f} MiB)",
        f"- **SHA-256:** `{digest}`",
        "",
        f"### {heading}{compare_line}",
        "",
    ]
    if first_chunk:
        lines.extend(first_chunk)
    else:
        lines.append("- Rebuild of the same upstream commit (workflow or patch update).")

    if rest_chunk:
        lines.extend(
            [
                "",
                "<details>",
                f"<summary>... and {len(rest_chunk)} more commits</summary>",
                "",
                *rest_chunk,
                "",
                "</details>",
            ]
        )

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote release notes to {args.output} (SHA-256: {digest})")
    return 0


def ensure_label(repo: str) -> None:
    res = run(
        "gh", "api", f"repos/{repo}/labels",
        "--method", "POST",
        "-f", f"name={MANUAL_PATCH_LABEL}",
        "-f", f"color={MANUAL_PATCH_COLOR}",
        "-f", f"description={MANUAL_PATCH_DESC}",
        check=False,
    )
    if res.returncode != 0 and "already_exists" not in res.stderr and "HTTP 422" not in res.stderr:
        print(f"Warning: could not create label {MANUAL_PATCH_LABEL}: {res.stderr.strip()}", file=sys.stderr)


def find_open_patch_issues(repo: str) -> list[dict]:
    data = gh_api(
        f"repos/{repo}/issues?state=open&labels={MANUAL_PATCH_LABEL}&per_page=10",
        optional=True,
    )
    if not isinstance(data, list):
        return []
    return [item for item in data if "pull_request" not in item]


def close_resolved_issues(repo: str, upstream_repo: str, upstream_sha: str, run_url: str) -> None:
    issues = find_open_patch_issues(repo)
    for issue in issues:
        num = issue["number"]
        comment = (
            f"Resolved automatically: the no-ort Windows build succeeded on "
            f"[`{upstream_repo}@{upstream_sha[:8]}`](https://github.com/{upstream_repo}/commit/{upstream_sha}) "
            f"([workflow run]({run_url})) and updated the `latest` release."
        )
        run("gh", "issue", "comment", str(num), "--repo", repo, "--body", comment)
        run("gh", "issue", "close", str(num), "--repo", repo)
        print(f"Closed resolved issue #{num}.")


def cmd_publish(args: argparse.Namespace) -> int:
    repo = os.environ["GITHUB_REPOSITORY"]
    tag = args.tag

    # Move or create the rolling tag on THIS fork's commit so GITHUB_TOKEN never
    # attempts to push upstream commits that modify .github/workflows/.
    existing_ref = gh_api(f"repos/{repo}/git/ref/tags/{tag}", optional=True)
    if existing_ref is None:
        gh_api(
            f"repos/{repo}/git/refs",
            "--method", "POST",
            "-f", f"ref=refs/tags/{tag}",
            "-f", f"sha={args.target_sha}",
        )
    else:
        gh_api(
            f"repos/{repo}/git/refs/tags/{tag}",
            "--method", "PATCH",
            "-f", f"sha={args.target_sha}",
            "-F", "force=true",
        )

    existing_release = gh_api(f"repos/{repo}/releases/tags/{tag}", optional=True)
    action = "edit" if existing_release is not None else "create"
    cmd = [
        "gh", "release", action, tag,
        "--repo", repo,
        "--title", "Latest (Windows x64, No ORT)",
        "--notes-file", str(args.notes_file),
        "--prerelease",
    ]
    if action == "create":
        cmd.append("--verify-tag")
    run(*cmd)

    run(
        "gh", "release", "upload", tag,
        "--repo", repo,
        "--clobber",
        "--",
        *[str(p) for p in args.assets],
    )
    print(f"Published rolling `{tag}` release with {len(args.assets)} assets.")

    if args.upstream_sha:
        close_resolved_issues(repo, args.upstream_repo, args.upstream_sha, args.run_url)
    return 0


def cmd_report_failure(args: argparse.Namespace) -> int:
    repo = os.environ["GITHUB_REPOSITORY"]
    upstream_repo = args.upstream_repo
    upstream_sha = args.upstream_sha or "unknown"
    short_sha = upstream_sha[:8] if upstream_sha != "unknown" else "unknown"
    last_sha = args.last_upstream_sha or ""
    stage = args.stage

    ensure_label(repo)
    open_issues = find_open_patch_issues(repo)

    details = ""
    if args.details_file and args.details_file.is_file():
        details = args.details_file.read_text(encoding="utf-8").strip()

    if stage == "patch":
        title = f"Manual patch needed: no-ort patch failed on upstream {short_sha}"
        summary = "One or more patches in `.github/patches/` failed to apply cleanly against the latest upstream commit."
    elif stage == "build":
        title = f"Manual patch needed: Windows no-ort build failed on upstream {short_sha}"
        summary = "Patches applied, but the Windows x64 `--no-default-features` build or bundle verification failed."
    else:
        title = f"No-ort sync/release failed ({stage}) on upstream {short_sha}"
        summary = f"The automated no-ort sync workflow failed during the `{stage}` stage."

    compare_line = ""
    if last_sha and upstream_sha != "unknown" and last_sha != upstream_sha:
        compare_line = (
            f"- **Changes since last good build:** "
            f"[`{last_sha[:8]}...{short_sha}`](https://github.com/{upstream_repo}/compare/{last_sha[:8]}...{short_sha})\n"
        )

    commit_link = (
        f"[`{upstream_repo}@{short_sha}`](https://github.com/{upstream_repo}/commit/{upstream_sha})"
        if upstream_sha != "unknown"
        else f"`{upstream_repo}` (SHA unavailable)"
    )

    body = (
        f"<!-- failed-upstream-sha: {upstream_sha} -->\n"
        f"<!-- failed-stage: {stage} -->\n\n"
        f"{summary}\n\n"
        f"- **Upstream commit:** {commit_link}\n"
        f"{compare_line}"
        f"- **Failed workflow run:** {args.run_url}\n"
    )
    if details:
        body += f"\n## Details\n\n{details}\n"

    body += (
        "\n## How to fix\n\n"
        "1. Check out upstream at the failing commit and update the patch(es) in `.github/patches/` on `build-no-ort`.\n"
        "2. Push the updated patch(es) to `build-no-ort` — the workflow will automatically rebuild, update `latest`, and close this issue.\n"
    )

    if open_issues:
        issue = open_issues[0]
        num = issue["number"]
        existing_body = issue.get("body") or ""
        m_sha = FAILED_SHA_RE.search(existing_body)
        m_stage = FAILED_STAGE_RE.search(existing_body)
        if (
            m_sha and m_sha.group(1) == upstream_sha
            and m_stage and m_stage.group(1) == stage
        ):
            print(f"Open issue #{num} already tracks {stage} failure on {short_sha}; skipping duplicate notification.")
            return 0

        # Update issue title/body markers and post a single concise update comment.
        run("gh", "issue", "edit", str(num), "--repo", repo, "--title", title, "--body", body)
        comment = (
            f"Still failing on {commit_link} (stage: `{stage}`). "
            f"Updated the issue description with the latest details.\n\n"
            f"- **Workflow run:** {args.run_url}"
        )
        run("gh", "issue", "comment", str(num), "--repo", repo, "--body", comment)
        print(f"Updated existing open issue #{num} for {short_sha}.")
        return 0

    created = run(
        "gh", "issue", "create",
        "--repo", repo,
        "--title", title,
        "--label", MANUAL_PATCH_LABEL,
        "--body", body,
    )
    print(f"Opened issue: {created.stdout.strip()}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check")
    p_check.add_argument("--upstream-repo", default="rust-av/Av1an")
    p_check.add_argument("--upstream-branch", default="main")
    p_check.add_argument("--patches-dir", type=Path, required=True)
    p_check.add_argument("--tag", default="latest")
    p_check.add_argument("--force", default="false")
    p_check.add_argument("--output-file", type=Path)

    p_patch = sub.add_parser("apply-patches")
    p_patch.add_argument("--repo-dir", type=Path, required=True)
    p_patch.add_argument("--patches-dir", type=Path, required=True)
    p_patch.add_argument("--output-file", type=Path)
    p_patch.add_argument("--error-file", type=Path)

    p_verify = sub.add_parser("verify-no-ort-zip")
    p_verify.add_argument("--zip-path", type=Path, required=True)

    p_notes = sub.add_parser("release-notes")
    p_notes.add_argument("--repo-dir", type=Path, required=True)
    p_notes.add_argument("--upstream-repo", default="rust-av/Av1an")
    p_notes.add_argument("--upstream-sha", required=True)
    p_notes.add_argument("--last-upstream-sha", default="")
    p_notes.add_argument("--patches-sha", required=True)
    p_notes.add_argument("--transnetv2-upstream", default="false")
    p_notes.add_argument("--zip-path", type=Path, required=True)
    p_notes.add_argument("--output", type=Path, required=True)

    p_pub = sub.add_parser("publish")
    p_pub.add_argument("--tag", default="latest")
    p_pub.add_argument("--target-sha", required=True)
    p_pub.add_argument("--notes-file", type=Path, required=True)
    p_pub.add_argument("--upstream-repo", default="rust-av/Av1an")
    p_pub.add_argument("--upstream-sha", default="")
    p_pub.add_argument("--run-url", default="")
    p_pub.add_argument("--assets", type=Path, nargs="+", required=True)

    p_fail = sub.add_parser("report-failure")
    p_fail.add_argument("--stage", required=True, choices=["patch", "build", "publish", "check"])
    p_fail.add_argument("--upstream-repo", default="rust-av/Av1an")
    p_fail.add_argument("--upstream-sha", default="")
    p_fail.add_argument("--last-upstream-sha", default="")
    p_fail.add_argument("--run-url", required=True)
    p_fail.add_argument("--details-file", type=Path)

    args = parser.parse_args()
    handlers = {
        "check": cmd_check,
        "apply-patches": cmd_apply_patches,
        "verify-no-ort-zip": cmd_verify_no_ort_zip,
        "release-notes": cmd_release_notes,
        "publish": cmd_publish,
        "report-failure": cmd_report_failure,
    }
    try:
        return handlers[args.command](args)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
