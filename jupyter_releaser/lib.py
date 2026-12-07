"""Library functions for Jupyter Releaser."""
# Copyright (c) Jupyter Development Team.
# Distributed under the terms of the Modified BSD License.
import json
import os
import os.path as osp
import re
import shutil
import tempfile
import uuid
import warnings
from datetime import datetime, timezone
from glob import glob
from pathlib import Path
from subprocess import CalledProcessError
from typing import Type, Union

import mdformat
from packaging.utils import canonicalize_name
from packaging.version import parse as parse_version
from pkginfo import SDist, Wheel

from jupyter_releaser import changelog, npm, python, util

# GitHub can answer a push of many refs with HTTP 500
TAG_PUSH_BATCH_SIZE = 25


def bump_version(version_spec, version_cmd, changelog_path, tag_format, package_name=None):
    """Bump the version and verify new version"""
    util.bump_version(version_spec, version_cmd=version_cmd, changelog_path=changelog_path)

    version = util.get_version()

    # A properly parsed version will have a "major" attribute
    parsed = parse_version(version)

    if util.SETUP_PY.exists() and not hasattr(parsed, "major"):
        msg = f"Invalid version {version}"
        raise ValueError(msg)

    # Bail if tag already exists
    tag_name = tag_format.format(version=version)
    if package_name:
        tag_name = package_name + "-" + tag_name
    if tag_name in util.run("git --no-pager tag", quiet=True).splitlines():
        msg = f"Tag {tag_name} already exists!"
        msg += " To delete run: `git push --delete origin {tag_name}`"
        raise ValueError(msg)

    return version


def draft_changelog(
    version_spec,
    ref,
    branch,
    repo,
    since,
    since_last_stable,
    auth,
    changelog_path,
    dry_run,
    post_version_spec,
    post_version_message,
    silent,
    tag_format,
):
    """Create a changelog entry PR"""
    repo = repo or util.get_repo()
    branch = branch or util.get_branch()
    version = util.get_version()
    prerelease = util.is_prerelease(version)
    tag_name = tag_format.format(version=version)

    current_sha = util.run("git rev-parse HEAD")

    # Check for multiple versions
    npm_versions = None
    if util.PACKAGE_JSON.exists():
        npm_versions = npm.get_package_versions(version)
        util.log(npm_versions)

    tags = util.run("git --no-pager tag", quiet=True)
    if tag_name in tags.splitlines():
        msg = f"Tag {tag_name} already exists"
        raise ValueError(msg)

    current = changelog.extract_current(changelog_path)
    if not silent:
        util.log(f"\n\nCurrent Changelog Entry:\n{current}")

    # Check out all changed files.
    try:
        util.run("git checkout .", echo=True)
    except CalledProcessError as e:
        util.log(str(e))
        return

    util.run("git status", echo=True)
    util.log(f"\n\nCreating draft GitHub release for {version}")
    owner, repo_name = repo.split("/")
    gh = util.get_gh_object(dry_run=dry_run, owner=owner, repo=repo_name, token=auth)

    data = {
        "version_spec": version_spec,
        "ref": ref,
        "branch": branch,
        "repo": repo,
        "since": since,
        "since_last_stable": since_last_stable,
        "version": version,
        "post_version_spec": post_version_spec,
        "post_version_message": post_version_message,
        "expected_sha": current_sha,
        "silent": silent,
    }
    with tempfile.TemporaryDirectory() as d:
        metadata_path = Path(d) / util.METADATA_JSON
        with open(metadata_path, "w") as fid:
            json.dump(data, fid)

        release = gh.create_release(
            tag_name, branch, tag_name, current, True, prerelease, files=[metadata_path]
        )

    # Remove non-silent draft releases over a day old
    if bool(os.environ.get("GITHUB_ACTIONS")):
        for rel in gh.repos.list_releases():
            if str(rel.draft).lower() == "false":
                continue
            created = rel.created_at
            d_created = datetime.strptime(created, r"%Y-%m-%dT%H:%M:%SZ").astimezone(
                tz=timezone.utc
            )
            delta = datetime.now(tz=timezone.utc) - d_created
            if delta.days > 0:
                # Check for silent status here to avoid request to often the GitHub API
                metadata = util.extract_metadata_from_release_url(gh, rel.html_url, auth)
                if metadata.get("silent"):
                    continue
                gh.repos.delete_release(rel.id)

    # Set the GitHub action output for the release url.
    util.actions_output("release_url", release.html_url)


def make_changelog_pr(auth, branch, repo, title, commit_message, body, dry_run=False):
    """Make a changelog PR."""
    repo = repo or util.get_repo()
    branch = branch or util.get_branch()

    # Make a new branch with a uuid suffix
    pr_branch = f"changelog-{uuid.uuid1().hex}"

    if not dry_run:
        dirty = util.run("git --no-pager diff --stat") != ""
        if dirty:
            util.run("git stash")
        util.run(f"{util.GIT_FETCH_CMD} {branch}")
        util.run(f"git checkout -b {pr_branch} origin/{branch}")
        if dirty:
            util.run("git stash apply")

    # Add a commit with the message
    try:
        util.run(commit_message)
    except CalledProcessError as e:
        util.log(str(e))
        return

    # Create the pull
    owner, repo_name = repo.split("/")
    gh = util.get_gh_object(dry_run=dry_run, owner=owner, repo=repo_name, token=auth)

    base = branch
    head = pr_branch
    maintainer_can_modify = True

    if not dry_run:
        util.run(f"git push origin {pr_branch}", echo=True)

    #  title, head, base, body, maintainer_can_modify, draft, issue
    pull = gh.pulls.create(
        title=title,
        head=head,
        base=base,
        body=body,
        maintainer_can_modify=maintainer_can_modify,
        draf=False,
        issue=None,
    )

    # Try to add the documentation label to the PR.
    number = pull.number
    try:
        gh.issues.add_labels(number, ["documentation"])
    except Exception as e:
        print(e)

    util.actions_output("pr_url", pull.html_url)


def publish_changelog(branch, repo, auth, changelog_path, dry_run):
    """Remove changelog placeholder entries."""
    count = changelog.remove_placeholder_entries(repo, auth, changelog_path, dry_run)

    if count == 0:
        util.log("Changelog did not changed.")
        return

    # Create a forward port PR
    title = f"{changelog.PR_PREFIX} - Remove {count} placeholder entries."
    commit_message = f'git commit -a -m "{title}"'
    body = title

    make_changelog_pr(auth, branch, repo, title, commit_message, body, dry_run)


def tag_release(dist_dir, release_message, tag_format, tag_message, no_git_tag_workspace):
    """Create release commit and tag"""
    # Get the new version
    version = util.get_version()

    # Create the release commit
    util.create_release_commit(version, release_message, dist_dir)

    # Create the annotated release tag
    tag_name = tag_format.format(version=version)
    tag_message = tag_message.format(tag_name=tag_name, version=version)
    util.run(f'git tag {tag_name} -a -m "{tag_message}"')

    # Create release tags for workspace packages if given
    if not no_git_tag_workspace:
        npm.tag_workspace_packages()


def populate_release(
    ref,  # noqa: ARG001
    branch,
    repo,  # noqa: ARG001
    version_cmd,
    auth,
    changelog_path,
    dist_dir,
    dry_run,
    release_url,
    post_version_spec,
    post_version_message,
    assets,
    tag_format,
    silent=False,
):
    """Populate release assets and push tags and commits"""
    branch = branch or util.get_branch()
    assets = assets or glob(f"{dist_dir}/*")
    release_tag = tag_format.format(version=util.get_version())

    match = util.parse_release_url(release_url)
    owner, repo_name = match["owner"], match["repo"]

    # Bump to post version if given.
    if post_version_spec:
        post_version = bump_version(
            post_version_spec,
            version_cmd=version_cmd,
            changelog_path=changelog_path,
            tag_format=tag_format,
        )
        util.log(post_version_message.format(post_version=post_version))
        util.run(f'git commit -a -m "Bump to {post_version}"')

    gh = util.get_gh_object(dry_run=dry_run, owner=owner, repo=repo_name, token=auth)
    release = util.release_for_url(gh, release_url)

    # if the release is silent, the changelog source of truth is the GitHub release
    body = release.body if silent else changelog.extract_current(changelog_path)

    remote_name = util.get_remote_name(dry_run)
    remote_url = util.run(f"git config --get remote.{remote_name}.url")
    if not os.path.exists(remote_url):
        push_release(remote_name, branch, release_tag)

    # Set the body of the release with the changelog contents.
    # Get the new release since the draft release might change urls.
    release = gh.repos.update_release(
        release.id,
        release.tag_name,
        release.target_commitish,
        release.name,
        body,
        True,
        release.prerelease,
    )

    # Upload the assets to the draft release.
    release = util.upload_assets(gh, assets, release, auth)

    # Set the GitHub action output
    util.actions_output("release_url", release.html_url)


def push_release(remote_name, branch, release_tag):
    """Push the release commit with its tag, then the other new tags in batches"""
    previous_sha = util.run(f"git rev-parse {remote_name}/{branch}", quiet=True)
    # Read the tags before the branch push moves the remote branch to HEAD
    tags = util.run(f"git tag --merged HEAD --no-merged {remote_name}/{branch}", quiet=True)
    tags = tags.splitlines()

    refs = [f"HEAD:{branch}"]
    if release_tag in tags:
        tags.remove(release_tag)
        refs.append(f"refs/tags/{release_tag}")
    try:
        util.retry(f"git push --atomic {remote_name} {' '.join(refs)}")
    except CalledProcessError:
        util.log(
            f"\nThe push of {branch} to {remote_name} failed. It is atomic, so if {branch} "
            f"on {remote_name} still points to {previous_sha}, nothing was pushed "
            "and the release can be run again.\n"
        )
        raise

    failed_tags = []
    for batch in _batches(tags, TAG_PUSH_BATCH_SIZE):
        refs = [f"refs/tags/{tag}" for tag in batch]
        try:
            util.retry(f"git push {remote_name} {' '.join(refs)}")
        except CalledProcessError:
            failed_tags.extend(batch)

    if failed_tags:
        commands = [f"git fetch {remote_name} {branch}"]
        for tag in failed_tags:
            sha = util.run(f"git rev-list -n 1 {tag}", quiet=True)
            commands.append(f"git tag {tag} {sha}")
        for batch in _batches(failed_tags, TAG_PUSH_BATCH_SIZE):
            refs = [f"refs/tags/{tag}" for tag in batch]
            commands.append(f"git push {remote_name} {' '.join(refs)}")
        message = f"The push of {len(failed_tags)} tags to {remote_name} failed."
        util.log(
            f"\n{message} The release goes on without them. To push them later, run in a "
            "clone of the repository:\n\n" + "\n".join(commands) + "\n"
        )
        if os.environ.get("GITHUB_ACTIONS"):
            # GitHub shows this line as a warning in the summary of the run
            util.log(f"::warning title=Tags not pushed::{message} The log lists the commands.")


def _batches(items, size):
    """Split a list into lists of at most the given size"""
    return [items[start : start + size] for start in range(0, len(items), size)]


def delete_release(auth, release_url, dry_run=False):
    """Delete a draft GitHub release by url to the release page"""
    pattern = util.RELEASE_HTML_PATTERN % util.get_mock_github_url()
    match = re.match(pattern, release_url)
    match = match or re.match(util.RELEASE_API_PATTERN, release_url)
    if not match:
        msg = f"Release url is not valid: {release_url}"
        raise ValueError(msg)

    gh = util.get_gh_object(dry_run=dry_run, owner=match["owner"], repo=match["repo"], token=auth)
    release = util.release_for_url(gh, release_url)
    for asset in release.assets:
        gh.repos.delete_release_asset(asset.id)

    gh.repos.delete_release(release.id)


def extract_release(auth, dist_dir, dry_run, release_url):
    """Download and verify assets from a draft GitHub release"""
    match = util.parse_release_url(release_url)
    owner, repo = match["owner"], match["repo"]

    gh = util.get_gh_object(dry_run=dry_run, owner=owner, repo=repo, token=auth)
    release = util.release_for_url(gh, release_url)
    branch = release.target_commitish
    assets = release.assets

    # Prepare a git checkout
    prep_git(None, branch, f"{owner}/{repo}", auth, None, None)

    orig_dir = os.getcwd()
    os.chdir(util.CHECKOUT_NAME)

    # Clean the dist folder
    dist = Path(dist_dir)
    if dist.exists():
        shutil.rmtree(dist, ignore_errors=True)
    os.makedirs(dist)

    # Fetch, validate, and publish assets
    for asset in assets:
        util.fetch_release_asset(dist_dir, asset, auth)

    # Validate the shas of all the files
    asset_shas_file = dist / "asset_shas.json"
    with open(asset_shas_file) as fid:
        asset_shas = json.load(fid)
    asset_shas_file.unlink()

    for asset in assets:
        if asset.name.endswith(".json"):
            continue
        if asset.name not in asset_shas:
            msg = f"{asset.name} was not found in asset_shas file"
            raise ValueError(msg)
        if util.compute_sha256(dist / asset.name) != asset_shas[asset.name]:
            msg = f"sha for {asset.name} does not match asset_shas file"
            raise ValueError(msg)

    os.chdir(orig_dir)


def publish_assets(
    auth,
    dist_dir,
    npm_token,
    npm_cmd,
    twine_cmd,
    npm_registry,
    twine_repository_url,
    npm_tag,
    dry_run,
    release_url,
    python_package,
):
    """Publish release asset(s)"""
    os.environ["NPM_REGISTRY"] = npm_registry
    os.environ["TWINE_REPOSITORY_URL"] = twine_repository_url
    twine_token = ""

    if len(glob(f"{dist_dir}/*.tgz")):
        npm.handle_npm_config(npm_token)
        if npm_token:
            util.run("npm whoami")
        # check if this is a prerelease
        match = util.parse_release_url(release_url)
        owner, repo = match["owner"], match["repo"]

        gh = util.get_gh_object(dry_run=dry_run, owner=owner, repo=repo, token=auth)
        release = util.release_for_url(gh, release_url)
        is_prerelease = release.prerelease

        if " --tag " not in npm_cmd:
            npm_tag = npm_tag or ("next" if is_prerelease else "latest")
            npm_cmd = f"{npm_cmd} --tag {npm_tag}"
        elif npm_tag:
            warnings.warn(
                f"The NPM tag '{npm_tag}' will be ignored as at tag option is set in NPM command; '{npm_cmd}'.",
                stacklevel=2,
            )

    res = python_package.split(":")
    python_package_path = res[0]
    python_package_name = canonicalize_name(res[1]) if len(res) == 2 else ""

    if release_url and len(glob(f"{dist_dir}/*.whl")):
        twine_token = python.get_pypi_token(release_url, python_package_path)

        if twine_token:
            # tell GitHub Actions to mask the token in any console logs,
            # to avoid leaking it
            util.run(f'echo "::add-mask::{twine_token}"')

    if dry_run:
        # Start local pypi server with no auth, allowing overwrites,
        # in a temporary directory
        if len(glob(f"{dist_dir}/*.whl")):
            python.start_local_pypi()
            twine_cmd = "python -m twine upload --repository-url=http://0.0.0.0:8081"
            os.environ["TWINE_USERNAME"] = "foo"
            twine_token = twine_token or "bar"
        # Preserve --tag flag if it was added for prereleases
        if " --tag " in npm_cmd:
            # Extract the tag and add --dry-run while preserving it
            tag_match = re.search(r"--tag\s+(\S+)", npm_cmd)
            if tag_match:
                npm_cmd = f"npm publish --dry-run --tag {tag_match.group(1)}"
            else:
                npm_cmd = "npm publish --dry-run"
        else:
            npm_cmd = "npm publish --dry-run"
    else:
        os.environ.setdefault("TWINE_USERNAME", "__token__")

    # PyPI only accepts attestations on trusted publishing uploads,
    # see https://docs.pypi.org/attestations/producing-attestations/
    use_attestations = False
    if not dry_run and twine_token and os.environ.get(util.GH_ID_TOKEN_TOKEN_VAR, ""):
        if "twine upload" in twine_cmd:
            util.log("Turning on PyPI attestations as id-token permission is set.")
            twine_cmd = f"{twine_cmd} --attestations"
            use_attestations = True
        else:
            util.log(f"Not producing PyPI attestations for custom twine command: {twine_cmd}")

    found = False
    for path in sorted(glob(f"{dist_dir}/*.*")):
        name = Path(path).name
        util.log(f"Handling dist file {path}")
        suffix = Path(path).suffix
        if suffix in [".gz", ".whl"]:
            dist: Union[Type[SDist], Type[Wheel]]
            dist = SDist if suffix == ".gz" else Wheel
            pkg = dist(path)
            pkg_name = canonicalize_name(pkg.name or "")
            if not python_package_name or python_package_name == pkg_name:
                upload_files = name
                if use_attestations:
                    # Without a name in python_packages, each package uploads every dist,
                    # so sign each dist only once
                    if not Path(f"{path}.publish.attestation").exists():
                        util.retry_call(python.sign_dist, path)
                    # twine only attaches attestation files given on its command line
                    upload_files = f"{name} {name}.publish.attestation"
                env = os.environ.copy()
                env["TWINE_PASSWORD"] = twine_token
                # NOTE: Do not print the env since a twine token extracted from
                # a PYPI_TOKEN_MAP will not be sanitized in output
                util.retry(f"{twine_cmd} {upload_files}", cwd=dist_dir, env=env, echo=True)
                found = True
            else:
                warnings.warn(
                    f"Python package name {pkg_name} does not match with name in "
                    f"jupyter releaser config: {python_package_name}. Skipping uploading dist file {path}",
                    stacklevel=2,
                )
        elif suffix == ".tgz":
            for attempt in range(3):
                try:
                    util.run(
                        f"{npm_cmd} {name}", cwd=dist_dir, quiet=True, quiet_error=True, echo=True
                    )
                except CalledProcessError as e:
                    stderr = e.stderr
                    # Ignore already published versions
                    if (
                        "E409" in stderr
                        or "EPUBLISHCONFLICT" in stderr
                        or "previously published versions" in stderr
                    ):
                        break
                    util.log(stderr)
                    # npm writes to the transparency log before it uploads the tarball,
                    # so a new attempt is safe (https://github.com/npm/cli/issues/10078)
                    if "TLOG_CREATE_ENTRY_ERROR" in stderr and attempt < 2:
                        continue
                    raise e
                found = True
                break
        else:
            util.log(f"Nothing to upload for {name}")
    if not found:
        util.log("No files to upload")


def publish_release(auth, dry_run, release_url, silent):
    """Publish GitHub release"""
    util.log(f"Publishing {release_url}")

    match = util.parse_release_url(release_url)

    # Take the release out of draft
    gh = util.get_gh_object(dry_run=dry_run, owner=match["owner"], repo=match["repo"], token=auth)
    release = util.release_for_url(gh, release_url)

    release = gh.repos.update_release(
        release.id,
        release.tag_name,
        release.target_commitish,
        release.name,
        release.body,
        silent,  # In silent mode the release will stay in draft mode
        release.prerelease,
    )

    # Set the GitHub action output
    util.actions_output("release_url", release.html_url)
    util.actions_output("release_tag", release.tag_name)


def prep_git(ref, branch, repo, auth, username, url):
    """Set up git"""
    repo = repo or util.get_repo()

    # Set up the repository
    checkout_dir = os.environ.get("RH_CHECKOUT_DIR", util.CHECKOUT_NAME)
    checkout_exists = False
    if osp.exists(osp.join(checkout_dir, ".git")):
        util.log("Git checkout already exists")
        checkout_exists = True

    if not checkout_exists:
        util.run(f"git init {checkout_dir}")

    orig_dir = os.getcwd()
    os.chdir(checkout_dir)

    if not url:
        if auth:
            url = f"https://{username}:{auth}@github.com/{repo}.git"
        else:
            url = f"https://github.com/{repo}.git"

    if osp.exists(url):
        url = util.normalize_path(url)

    if not checkout_exists:
        util.run(f"git remote add origin {url}")

    # Make sure we have *all* tags
    util.run(f"{util.GIT_FETCH_CMD} --tags --force")

    # Handle the ref
    ref = ref or ""
    if ref.startswith("refs/pull/"):
        pull = ref[len("refs/pull/") :]
        ref_alias = f"refs/pull/{pull}"
    elif ref.startswith("refs/heads/") and not branch:
        branch = ref[len("refs/heads/") :]
        util.run(f"git fetch origin {branch}")
        ref = None
    else:
        ref = None

    # Handle the branch.
    branch = branch or util.get_default_branch()

    # Reuse existing branch if possible
    if ref:
        util.run(f"{util.GIT_FETCH_CMD} +{ref}:{ref_alias}")
        util.run(f"{util.GIT_FETCH_CMD} {ref}")
        checkout_cmd = f"git checkout -B {branch} {ref_alias}"
    else:
        util.run(f"{util.GIT_FETCH_CMD} {branch}")
        checkout_cmd = f"git checkout {branch}"

    if checkout_exists:
        try:
            util.run(f"git checkout {branch}")
        except Exception:
            util.run(checkout_cmd)
    else:
        util.run(checkout_cmd)

    # Check for detached head state, create branch if needed
    try:
        util.run("git symbolic-ref -q HEAD")
    except Exception:
        util.run(f"git switch -c {branch}")

    try:
        has_git_config = util.run("git config user.email").strip()
    except Exception:
        has_git_config = False

    if not has_git_config:
        # Default to the GitHub Actions bot
        # https://github.community/t/github-actions-bot-email-address/17204/6
        git_user_name = username or "41898282+github-actions[bot]"
        util.run(f'git config user.email "{git_user_name}@users.noreply.github.com"', echo=True)
        util.run(f'git config user.name "{git_user_name}"', echo=True)

    os.chdir(orig_dir)

    return branch


def extract_changelog(dry_run, auth, changelog_path, release_url, silent=False):
    """Extract the changelog from the draft GH release body and update it.

    > If the release must is silent, the changelog entry will be replaced by
    > a placeholder
    """
    match = util.parse_release_url(release_url)
    gh = util.get_gh_object(dry_run=dry_run, owner=match["owner"], repo=match["repo"], token=auth)
    release = util.release_for_url(gh, release_url)

    changelog_text = mdformat.text(release.body)
    changelog.update_changelog(changelog_path, changelog_text, silent=silent)


def forwardport_changelog(auth, ref, branch, repo, username, changelog_path, dry_run, release_url):  # noqa: ARG001
    """Forwardport Changelog Entries to the Default Branch"""
    # Set up the git repo with the branch
    match = util.parse_release_url(release_url)

    gh = util.get_gh_object(dry_run=dry_run, owner=match["owner"], repo=match["repo"], token=auth)
    release = util.release_for_url(gh, release_url)
    tag = release.tag_name
    source_branch = release.target_commitish

    repo = f'{match["owner"]}/{match["repo"]}'

    # switch to main branch here
    branch = branch or util.get_default_branch()
    util.run(f"{util.GIT_FETCH_CMD} {branch}")
    util.run(f"git checkout {branch}")

    # Bail if the tag has been merged to the branch
    tags = util.run(f"git --no-pager tag --merged {branch}", quiet=True)
    if tag in tags.splitlines():
        util.log(f"Skipping since tag is already merged into {branch}")
        return

    # Get the entry for the tag
    util.run(f"git checkout {tag}")
    entry = changelog.extract_current(changelog_path)

    # Get the previous header for the branch
    full_log = Path(changelog_path).read_text(encoding="utf-8")
    start = full_log.index(changelog.END_MARKER)

    prev_header = ""
    for line in full_log[start:].splitlines():
        if line.strip().startswith("#"):
            prev_header = line
            break

    if not prev_header:
        msg = "No anchor for previous entry"
        raise ValueError(msg)

    # Check out the branch again
    util.run(f"git checkout -B {branch} origin/{branch}")

    default_entry = changelog.extract_current(changelog_path)

    # Look for the previous header
    default_log = Path(changelog_path).read_text(encoding="utf-8")
    if prev_header not in default_log:
        util.log(
            f'Could not find previous header "{prev_header}" in {changelog_path} on branch {branch}'
        )
        return

    # If the previous header is the current entry in the default branch, we need to move the change markers
    if prev_header in default_entry:
        default_log = changelog.insert_entry(default_log, entry)

    # Otherwise insert the new entry ahead of the previous header
    else:
        insertion_point = default_log.index(prev_header)
        default_log = changelog.format(
            default_log[:insertion_point] + entry + default_log[insertion_point:]
        )

    Path(changelog_path).write_text(default_log, encoding="utf-8")

    # Create a forward port PR
    title = f"{changelog.PR_PREFIX} Forward Ported from {tag}"
    commit_message = f'git commit -a -m "{title}"'
    body = title

    make_changelog_pr(auth, branch, repo, title, commit_message, body, dry_run=dry_run)

    # Clean up after ourselves
    util.run(f"git checkout {source_branch}")
