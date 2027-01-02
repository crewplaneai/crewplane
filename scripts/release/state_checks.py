from __future__ import annotations

import re
import tomllib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from packaging.markers import InvalidMarker, Marker
from packaging.requirements import InvalidRequirement, Requirement
from packaging.version import InvalidVersion, Version

from .plugins import release_plugins
from .state_types import (
    ArtifactIdentity,
    CommandRunner,
    FormulaState,
    GitState,
    NpmRelease,
    PypiRelease,
    ReleaseContext,
    ReleaseError,
    ReleaseManifest,
    artifact_identity,
    load_json,
)

_HOMEBREW_PYTHON = "3.13"
_KERNEL_COMPARISON = re.compile(
    r'\bplatform_(?:release|version) (?:not in|in|[!=<>~]+) "[^"]*"'
    r'|"[^"]*" (?:not in|in|[!=<>~]+) platform_(?:release|version)\b'
)
HOMEBREW_MARKER_ENVIRONMENTS = tuple(
    {
        "implementation_name": "cpython",
        "os_name": "posix",
        "platform_machine": machine,
        "platform_python_implementation": "CPython",
        "platform_system": system,
        "python_version": _HOMEBREW_PYTHON,
        "sys_platform": system.lower(),
        "extra": "",
    }
    for system, machine in (
        ("Darwin", "arm64"),
        ("Darwin", "x86_64"),
        ("Linux", "aarch64"),
        ("Linux", "x86_64"),
    )
)


def read_formula_state(context: ReleaseContext) -> FormulaState:
    path = (
        context.root
        / "packaging"
        / "homebrew"
        / "Formula"
        / f"{context.package_name}.rb"
    )
    text = path.read_text(encoding="utf-8")
    url = required_regex(text, r'^\s*url "([^"]+)"', path, "Homebrew url")
    version = required_regex(text, r'^\s*version "([^"]+)"', path, "Homebrew version")
    sha256 = required_regex(
        text, r'^\s*sha256 "([a-f0-9]{64})"', path, "Homebrew sha256"
    )
    branch = required_regex(
        text,
        r'^\s*head "https://github\.com/crewplaneai/crewplane\.git", branch: "([^"]+)"',
        path,
        "Homebrew head branch",
    )
    resources = frozenset(re.findall(r'^\s*resource "([^\"]+)" do', text, re.MULTILINE))
    resource_specs = parse_formula_resource_specs(text)
    return FormulaState(
        path=path,
        url=url,
        version=version,
        sha256=sha256,
        head_branch=branch,
        resources=resources,
        resource_specs=resource_specs,
    )


def required_regex(text: str, pattern: str, path: Path, label: str) -> str:
    match = re.search(pattern, text, re.MULTILINE)
    if match is None:
        raise ReleaseError(f"missing {label} in {path}")
    return match.group(1)


def parse_formula_resource_specs(text: str) -> dict[str, tuple[str, str]]:
    pattern = re.compile(
        r'^[ \t]*resource "([^\"]+)" do[ \t]*(?:\n[ \t]*)+'
        r'url "([^"]+)"[ \t]*(?:\n[ \t]*)+'
        r'sha256 "([a-f0-9]{64})"[ \t]*(?:\n[ \t]*)+end',
        re.MULTILINE,
    )
    specs: dict[str, tuple[str, str]] = {}
    for match in pattern.finditer(text):
        specs[match.group(1)] = (match.group(2), match.group(3))
    return specs


def read_clean_source_commit(root: Path, runner: CommandRunner) -> str:
    commit = git_output(runner, root, ["git", "rev-parse", "HEAD"])
    if git_output(runner, root, ["git", "status", "--porcelain=v1"]):
        raise ReleaseError(
            "release source worktree is dirty; commit prepared metadata first"
        )
    return commit


def inspect_git_state(context: ReleaseContext, runner: CommandRunner) -> GitState:
    root = context.root
    branch = git_output(runner, root, ["git", "branch", "--show-current"])
    default_branch = remote_default_branch(runner, root)
    head_commit = git_output(runner, root, ["git", "rev-parse", "HEAD"])
    head_reachable = head_reachable_from_origin_master(runner, root)
    dirty = bool(git_output(runner, root, ["git", "status", "--porcelain=v1"]))
    ahead, behind = upstream_counts(runner, root)
    tag_commit = git_tag_commit(runner, root, context.version.tag)
    remote_tag_commit = remote_git_tag_commit(runner, root, context.version.tag)
    return GitState(
        branch=branch,
        default_branch=default_branch,
        head_commit=head_commit,
        head_reachable_from_origin_master=head_reachable,
        upstream_ahead=ahead,
        upstream_behind=behind,
        dirty=dirty,
        tag_commit=tag_commit,
        remote_tag_commit=remote_tag_commit,
    )


def inspect_release_tag_state(
    context: ReleaseContext, runner: CommandRunner, expected_tag: str | None = None
) -> GitState:
    root = context.root
    tag = expected_tag or context.version.tag
    if expected_tag is not None and expected_tag != context.version.tag:
        raise ReleaseError(
            f"expected workflow tag {expected_tag!r} but context declares {context.version.tag!r}"
        )
    head_commit = git_output(runner, root, ["git", "rev-parse", "HEAD"])
    head_reachable = head_reachable_from_origin_master(runner, root)
    tag_commit = git_tag_commit(runner, root, tag)
    remote_tag_commit = remote_git_tag_commit(runner, root, tag)
    return GitState(
        branch="",
        default_branch="",
        head_commit=head_commit,
        head_reachable_from_origin_master=head_reachable,
        upstream_ahead=0,
        upstream_behind=0,
        dirty=False,
        tag_commit=tag_commit,
        remote_tag_commit=remote_tag_commit,
    )


def head_reachable_from_origin_master(runner: CommandRunner, root: Path) -> bool:
    runner.run(
        ["git", "fetch", "--quiet", "--no-tags", "origin", "refs/heads/master"],
        cwd=root,
        timeout=120,
    )
    result = runner.run(
        ["git", "merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD"],
        cwd=root,
        timeout=60,
        capture_output=True,
        check=False,
    )
    if result.returncode in {0, 1}:
        return result.returncode == 0
    raise ReleaseError("could not verify release commit ancestry against origin/master")


def git_output(runner: CommandRunner, root: Path, command: Sequence[str]) -> str:
    result = runner.run(command, cwd=root, timeout=60, capture_output=True, check=True)
    return result.stdout.strip()


def remote_default_branch(runner: CommandRunner, root: Path) -> str:
    result = runner.run(
        ["git", "ls-remote", "--symref", "origin", "HEAD"],
        cwd=root,
        timeout=60,
        capture_output=True,
        check=True,
    )
    for line in result.stdout.splitlines():
        if line.startswith("ref: "):
            ref = line.split()[1]
            return ref.rsplit("/", 1)[-1]
    raise ReleaseError("could not determine origin default branch")


def upstream_counts(runner: CommandRunner, root: Path) -> tuple[int, int]:
    result = runner.run(
        ["git", "rev-list", "--left-right", "--count", "@{u}...HEAD"],
        cwd=root,
        timeout=60,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise ReleaseError("current branch has no usable upstream tracking branch")
    parts = result.stdout.split()
    if len(parts) != 2:
        raise ReleaseError("could not parse upstream divergence")
    behind = int(parts[0])
    ahead = int(parts[1])
    return ahead, behind


def git_tag_commit(runner: CommandRunner, root: Path, tag: str) -> str:
    result = runner.run(
        ["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}^{{}}"],
        cwd=root,
        timeout=60,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def remote_git_tag_commit(runner: CommandRunner, root: Path, tag: str) -> str:
    result = runner.run(
        ["git", "ls-remote", "--tags", "origin", f"refs/tags/{tag}*"],
        cwd=root,
        timeout=60,
        capture_output=True,
        check=True,
    )
    direct = ""
    peeled_ref = f"refs/tags/{tag}^{{}}"
    direct_ref = f"refs/tags/{tag}"
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        if parts[1] == peeled_ref:
            return parts[0]
        if parts[1] == direct_ref:
            direct = parts[0]
    return direct


def verified_release_notes_start_tag(
    context: ReleaseContext,
    runner: CommandRunner,
) -> str:
    parent_commit = _release_commit_first_parent(context.root, runner)
    if not parent_commit:
        return ""
    predecessor = _nearest_reachable_version_tag(
        context.root,
        runner,
        parent_commit,
    )
    if not predecessor:
        return ""
    _verify_release_notes_predecessor(context, runner, predecessor)
    return predecessor


def _release_commit_first_parent(root: Path, runner: CommandRunner) -> str:
    ancestry = git_output(
        runner,
        root,
        ["git", "rev-list", "--parents", "-n", "1", "HEAD"],
    ).split()
    if not ancestry:
        raise ReleaseError("could not determine the release commit ancestry")
    return ancestry[1] if len(ancestry) > 1 else ""


def _nearest_reachable_version_tag(
    root: Path,
    runner: CommandRunner,
    parent_commit: str,
) -> str:
    reachable_tags = frozenset(
        git_output(
            runner,
            root,
            ["git", "tag", "--merged", parent_commit, "--list", "v*"],
        ).splitlines()
    )
    if not reachable_tags:
        return ""
    predecessor = git_output(
        runner,
        root,
        ["git", "describe", "--tags", "--abbrev=0", "--match", "v*", parent_commit],
    )
    if predecessor not in reachable_tags:
        raise ReleaseError("could not verify the release notes predecessor tag")
    return predecessor


def _verify_release_notes_predecessor(
    context: ReleaseContext,
    runner: CommandRunner,
    predecessor: str,
) -> None:
    try:
        predecessor_version = Version(predecessor.removeprefix("v"))
    except InvalidVersion as error:
        raise ReleaseError(
            f"release notes predecessor is not a valid version tag: {predecessor!r}"
        ) from error
    if not predecessor.startswith("v") or predecessor_version >= Version(
        context.version.python
    ):
        raise ReleaseError(
            f"release notes predecessor is not older than {context.version.tag}: {predecessor!r}"
        )

    local_commit = git_tag_commit(runner, context.root, predecessor)
    remote_commit = remote_git_tag_commit(runner, context.root, predecessor)
    if not local_commit or remote_commit != local_commit:
        raise ReleaseError(
            f"release notes predecessor tag does not match origin: {predecessor!r}"
        )
    ancestry = runner.run(
        ["git", "merge-base", "--is-ancestor", local_commit, "HEAD"],
        cwd=context.root,
        timeout=60,
        capture_output=True,
        check=False,
    )
    if ancestry.returncode == 1:
        raise ReleaseError(
            f"release notes predecessor tag is not reachable from HEAD: {predecessor!r}"
        )
    if ancestry.returncode != 0:
        raise ReleaseError("could not verify release notes predecessor ancestry")


def verify_generated_metadata(
    context: ReleaseContext, manifest: ReleaseManifest | None
) -> list[str]:
    issues: list[str] = []
    issues.extend(verify_npm_package_json(context))
    issues.extend(verify_uv_lock(context))
    issues.extend(verify_docs_snippets(context))
    issues.extend(verify_homebrew_formula(context, manifest))
    return issues


def verify_npm_package_json(context: ReleaseContext) -> list[str]:
    path = context.root / "packaging" / "npm" / "package.json"
    package = load_json(path)
    issues: list[str] = []
    if package.get("version") != context.version.npm:
        issues.append("packaging/npm/package.json has a stale npm package version")
    crewplane = package.get("crewplane")
    if not isinstance(crewplane, dict):
        issues.append("packaging/npm/package.json is missing crewplane metadata")
        return issues
    if crewplane.get("pythonPackageVersion") != context.version.project:
        issues.append("packaging/npm/package.json has a stale Python package version")
    return issues


def verify_uv_lock(context: ReleaseContext) -> list[str]:
    path = context.root / "uv.lock"
    lock = tomllib.loads(path.read_text(encoding="utf-8"))
    packages = lock.get("package")
    if not isinstance(packages, list):
        return ["uv.lock is missing package entries"]
    editable = [
        package
        for package in packages
        if isinstance(package, dict) and package.get("source") == {"editable": "."}
    ]
    if len(editable) != 1:
        return ["uv.lock must contain one editable crewplane package"]
    package = editable[0]
    if package.get("name") != context.package_name:
        return ["uv.lock editable package has the wrong name"]
    if package.get("version") != context.version.python:
        return ["uv.lock editable package version is stale"]
    return []


def verify_docs_snippets(context: ReleaseContext) -> list[str]:
    issues: list[str] = []
    public_docs = [
        context.root / "README.md",
        context.root / "docs" / "getting-started" / "installation.md",
        context.root / "packaging" / "npm" / "README.md",
    ]
    for path in public_docs:
        text = path.read_text(encoding="utf-8")
        if "crewplane@alpha" in text:
            issues.append(
                f"{path.relative_to(context.root)} still documents npm @alpha"
            )
        if "raw.githubusercontent.com/crewplaneai/crewplane/main/" in text:
            issues.append(
                f"{path.relative_to(context.root)} still references main install URL"
            )
    return issues


def verify_homebrew_formula(
    context: ReleaseContext, manifest: ReleaseManifest | None
) -> list[str]:
    formula = read_formula_state(context)
    issues: list[str] = []
    if formula.version != context.version.project:
        issues.append("Homebrew formula has a stale version")
    if formula.url != context.sdist_url:
        issues.append("Homebrew formula has a stale sdist URL")
    if formula.head_branch != "master":
        issues.append("Homebrew formula head branch must be master")
    if manifest is not None:
        expected_sha = manifest.artifact("pypi_sdist").sha256
        if formula.sha256 != expected_sha:
            issues.append(
                "Homebrew formula sdist SHA does not match the release manifest"
            )
    issues.extend(_verify_required_homebrew_resource_specs(context, formula))
    return issues


def resource_specs_from_lock(
    context: ReleaseContext,
    required_resources: set[str] | None = None,
    allow_missing: bool = False,
) -> dict[str, tuple[str, str]]:
    lock = _homebrew_lock(context)
    required = required_resources if required_resources is not None else lock.required
    specs = _resource_specs_from_lock(
        lock, required, declared_homebrew_build_resources(context)
    )
    if allow_missing:
        return specs
    missing = required - specs.keys()
    if missing:
        missing_names = ", ".join(sorted(missing))
        raise ReleaseError(
            f"uv.lock is missing pin metadata for required Homebrew resources: {missing_names}"
        )
    return specs


def _resource_specs_from_lock(
    lock: HomebrewLock, required_resources: set[str], declared: set[str]
) -> dict[str, tuple[str, str]]:
    prefer_wheel = lock.build | declared
    specs: dict[str, tuple[str, str]] = {}
    for package in lock.packages:
        name = package.name
        if not name or name not in required_resources:
            continue
        package_url, package_sha = _lock_package_resource_spec(
            package.entry,
            prefer_wheel=name in prefer_wheel,
        )
        package_sha = _normalize_hash_value(package_sha)
        if not package_url or not package_sha:
            continue
        pin = (package_url, package_sha)
        if name in specs and specs[name] != pin:
            raise ReleaseError(
                f"uv.lock has conflicting pins for Homebrew resource {name}"
            )
        specs[name] = pin
    return specs


def _lock_package_resource_spec(
    package: dict[str, Any],
    prefer_wheel: bool,
) -> tuple[str, str]:
    if prefer_wheel:
        return _wheel_spec(package) or _sdist_spec(package) or ("", "")
    return _sdist_spec(package) or _wheel_spec(package) or ("", "")


def _sdist_spec(package: dict[str, Any]) -> tuple[str, str] | None:
    sdist = package.get("sdist")
    if not isinstance(sdist, dict):
        return None
    package_url = str(sdist.get("url", ""))
    package_sha = str(sdist.get("hash", ""))
    if not package_url or not package_sha:
        return None
    return package_url, package_sha


def _wheel_spec(package: dict[str, Any]) -> tuple[str, str] | None:
    wheels = package.get("wheels")
    if not isinstance(wheels, list) or not wheels:
        return None
    wheel = next(
        (
            candidate
            for candidate in wheels
            if isinstance(candidate, dict)
            and str(candidate.get("url", "")).endswith("-py3-none-any.whl")
        ),
        wheels[0],
    )
    if not isinstance(wheel, dict):
        return None
    package_url = str(wheel.get("url", ""))
    package_sha = str(wheel.get("hash", ""))
    if not package_url or not package_sha:
        return None
    return package_url, package_sha


def _normalize_hash_value(raw: str) -> str:
    if raw.startswith("sha256:"):
        return raw.removeprefix("sha256:")
    return raw


# The second component distinguishes a base package (""), a named extra, or dev groups (None).
type _LockNode = tuple[str, str | None]
type _LockGraph = dict[_LockNode, set[_LockNode]]


@dataclass(frozen=True)
class LockPackage:
    """A uv.lock entry with its resolution markers and conditional dependencies."""

    name: str
    entry: dict[str, Any]
    resolutions: list[str]
    edges: list[tuple[_LockNode, _LockNode, str | None]]


@dataclass(frozen=True)
class HomebrewLock:
    """Keep applicable pins separate from required runtime and build resources."""

    packages: list[LockPackage]
    required: set[str]
    build: set[str]


def required_homebrew_resources(context: ReleaseContext) -> set[str]:
    return _homebrew_lock(context).required


def declared_homebrew_build_resources(context: ReleaseContext) -> set[str]:
    formula = (
        context.root
        / "packaging"
        / "homebrew"
        / "Formula"
        / f"{context.package_name}.rb"
    )
    text = formula.read_text(encoding="utf-8")
    match = re.search(r"build_resources\s*=\s*%w\[(.*?)\]", text, re.DOTALL)
    if match is None:
        return set()
    return {
        resource_name_from_requirement(resource)
        for resource in match.group(1).split()
        if resource.strip()
    }


def _homebrew_lock(context: ReleaseContext) -> HomebrewLock:
    packages = _read_lock_packages(context)
    requirements = _build_requirements(context)
    project = context.package_name
    roots, markers = _lock_roots_and_markers(packages, project)
    markers.update(marker for _, marker in requirements)

    included: set[int] = set()
    runtime: set[str] = set()
    build: set[str] = set()
    for matches in _matching_homebrew_markers(markers):
        active, graph = _target_graph(packages, matches)
        reached = _reachable_packages(graph, roots)
        available = reached.intersection(active.values())
        build_roots = {
            node
            for node, marker in requirements
            if node[0] in available and marker in matches
        }
        target_build = _reachable_packages(graph, build_roots)
        reached.update(target_build)
        included.update(index for index, name in active.items() if name in reached)
        runtime.update(_reachable_packages(graph, {(project, "")}))
        build.update(target_build)

    build.discard(project)
    required = runtime | build
    required.discard(project)
    required.difference_update(
        plugin.context.package_name for plugin in release_plugins(context)
    )
    return HomebrewLock([packages[i] for i in sorted(included)], required, build)


def _read_lock_packages(context: ReleaseContext) -> list[LockPackage]:
    lock = tomllib.loads((context.root / "uv.lock").read_text(encoding="utf-8"))
    entries = lock.get("package")
    if not isinstance(entries, list):
        raise ReleaseError("uv.lock is missing package entries")
    packages = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = resource_name_from_requirement(str(entry.get("name", "")))
        packages.append(
            LockPackage(
                name, entry, _resolution_markers(entry), list(_lock_edges(name, entry))
            )
        )
    if not any(
        package.name == context.package_name
        and package.entry.get("source") == {"editable": "."}
        for package in packages
    ):
        raise ReleaseError("uv.lock is missing the editable crewplane package")
    return packages


def _lock_roots_and_markers(
    packages: list[LockPackage], project: str
) -> tuple[set[_LockNode], set[str | None]]:
    roots: set[_LockNode] = {(project, "")}
    referenced: set[str] = set()
    markers: set[str | None] = set()
    for package in packages:
        markers.update(package.resolutions)
        for parent, child, marker in package.edges:
            # All project groups can supply pins without becoming runtime dependencies.
            if parent[0] == project:
                roots.add(parent)
            referenced.add(child[0])
            markers.add(marker)
    # An inactive reference still prevents its child from becoming a standalone pin.
    roots.update((p.name, "") for p in packages if p.name not in referenced)
    return roots, markers


def _target_graph(
    packages: list[LockPackage], matches: set[str | None]
) -> tuple[dict[int, str], _LockGraph]:
    active: dict[int, str] = {}
    graph: _LockGraph = {}
    for index, package in enumerate(packages):
        if package.resolutions and matches.isdisjoint(package.resolutions):
            continue
        active[index] = package.name
        for parent, child, marker in package.edges:
            if marker in matches:
                graph.setdefault(parent, set()).add(child)
    return active, graph


def _resolution_markers(package: dict[str, Any]) -> list[str]:
    markers = package.get("resolution-markers", [])
    if not isinstance(markers, list) or not all(
        isinstance(marker, str) for marker in markers
    ):
        raise ReleaseError("uv.lock resolution-markers must be a list of strings")
    return markers


def _build_requirements(context: ReleaseContext) -> list[tuple[_LockNode, str | None]]:
    pyproject = tomllib.loads(
        (context.root / "pyproject.toml").read_text(encoding="utf-8")
    )
    build_system = pyproject.get("build-system", {})
    if not isinstance(build_system, dict):
        return []
    requirements = build_system.get("requires", [])
    if not isinstance(requirements, list):
        raise ReleaseError("pyproject.toml build-system.requires must be a list")
    return list(_dependency_targets(requirements))


def _lock_edges(
    name: str, package: dict[str, Any]
) -> Iterator[tuple[_LockNode, _LockNode, str | None]]:
    # An extra has its own outgoing edges, activated by references requesting it.
    for child, marker in _dependency_targets(package.get("dependencies", [])):
        yield (name, ""), child, marker
    for extra, group in package.get("optional-dependencies", {}).items():
        for child, marker in _dependency_targets(group):
            yield (name, extra), child, marker
    for group in package.get("dev-dependencies", {}).values():
        for child, marker in _dependency_targets(group):
            yield (name, None), child, marker


def _dependency_targets(
    dependencies: Sequence[object],
) -> Iterator[tuple[_LockNode, str | None]]:
    for dependency in dependencies:
        if isinstance(dependency, str):
            try:
                requirement = Requirement(dependency)
            except InvalidRequirement as error:
                raise ReleaseError(f"invalid dependency: {dependency}") from error
            name = resource_name_from_requirement(requirement.name)
            marker = str(requirement.marker) if requirement.marker else None
            extras = requirement.extras
        elif isinstance(dependency, dict):
            name = resource_name_from_requirement(str(dependency.get("name", "")))
            marker = str(dependency["marker"]) if "marker" in dependency else None
            extras = dependency.get("extra", [])
        else:
            continue
        yield (name, ""), marker
        for extra in extras:
            yield (name, extra), marker


def _reachable_packages(graph: _LockGraph, roots: set[_LockNode]) -> set[str]:
    reached: set[_LockNode] = set()
    pending = roots.copy()
    while pending:
        node = pending.pop()
        reached.add(node)
        pending.update(graph.get(node, set()) - reached)
    return {name for name, _ in reached}


def _matching_homebrew_markers(
    markers: set[str | None],
) -> Iterator[set[str | None]]:
    parsed = {text: _homebrew_marker(text) for text in markers if text is not None}
    for version in _homebrew_python_versions("\n".join(parsed)):
        for target in HOMEBREW_MARKER_ENVIRONMENTS:
            environment = {
                **target,
                "python_full_version": version,
                "implementation_version": version,
            }
            yield {None} | {
                text for text, marker in parsed.items() if marker.evaluate(environment)
            }


def _homebrew_marker(marker_text: str) -> Marker:
    try:
        marker = Marker(marker_text)
        # Both targets are POSIX. A kernel comparison can match on another host.
        expression, count = _KERNEL_COMPARISON.subn('os_name == "posix"', str(marker))
        return Marker(expression) if count else marker
    except InvalidMarker as error:
        raise ReleaseError(f"invalid environment marker: {marker_text}") from error


def _homebrew_python_versions(marker_text: str) -> list[str]:
    # A comparison can change at a named patch or at the next patch for strict bounds.
    patches = {0}
    pattern = rf"\b{re.escape(_HOMEBREW_PYTHON)}\b(?:\.(\d+))?"
    for patch in re.findall(pattern, marker_text):
        boundary = int(patch or 0)
        patches.update((boundary, boundary + 1))
    return [f"{_HOMEBREW_PYTHON}.{patch}" for patch in sorted(patches)]


def resource_name_from_requirement(requirement: str) -> str:
    name = re.split(r"[<>=!~;\[]", requirement, maxsplit=1)[0].strip()
    return name.lower().replace("_", "-")


def verify_pypi_artifacts(
    context: ReleaseContext, release: PypiRelease, manifest: ReleaseManifest
) -> list[str]:
    if not release.exists:
        return ["PyPI version is missing"]
    issues = verify_present_pypi_artifacts(context, release, manifest)
    for key in missing_pypi_artifact_keys(release, manifest):
        issues.append(f"PyPI is missing {manifest.artifact(key).filename}")
    return issues


def missing_pypi_artifact_keys(
    release: PypiRelease, manifest: ReleaseManifest
) -> tuple[str, ...]:
    return tuple(
        key
        for key in ("pypi_sdist", "pypi_wheel")
        if manifest.artifact(key).filename not in release.files
    )


def verify_present_pypi_artifacts(
    context: ReleaseContext, release: PypiRelease, manifest: ReleaseManifest
) -> list[str]:
    issues: list[str] = []
    for key in ("pypi_sdist", "pypi_wheel"):
        artifact = manifest.artifact(key)
        remote = release.files.get(artifact.filename)
        if remote is None:
            continue
        if remote.yanked:
            issues.append(f"PyPI artifact is yanked: {artifact.filename}")
        if remote.sha256 != artifact.sha256:
            issues.append(f"PyPI hash mismatch for {artifact.filename}")
        if remote.size and remote.size != artifact.size:
            issues.append(f"PyPI size mismatch for {artifact.filename}")
    expected_names = {context.sdist_filename, context.wheel_filename}
    unexpected_names = sorted(release.files.keys() - expected_names)
    if unexpected_names:
        issues.append(f"PyPI has unexpected files: {', '.join(unexpected_names)}")
    return issues


def verify_npm_artifact(
    context: ReleaseContext, release: NpmRelease, manifest: ReleaseManifest
) -> list[str]:
    if not release.exists:
        return ["npm version is missing"]
    artifact = manifest.artifact("npm_tarball")
    issues: list[str] = []
    expected_identity = {
        "name": context.package_name,
        "version": context.version.npm,
        "python_package": context.package_name,
        "python_package_version": context.version.project,
    }
    actual_identity = {
        "name": release.name,
        "version": release.version,
        "python_package": release.python_package,
        "python_package_version": release.python_package_version,
    }
    if actual_identity != expected_identity:
        issues.append("npm package identity does not match pyproject.toml metadata")
    if release.shasum != artifact.sha1:
        issues.append("npm shasum does not match the release manifest")
    if release.integrity != artifact.integrity:
        issues.append("npm integrity does not match the release manifest")
    return issues


def verify_local_manifest_artifacts(
    context: ReleaseContext, manifest: ReleaseManifest, keys: tuple[str, ...]
) -> list[str]:
    issues: list[str] = []
    for key in keys:
        expected = manifest.artifact(key)
        artifact_path = Path(expected.path)
        if artifact_path.is_absolute():
            issues.append(f"release manifest artifact {key} uses an absolute path")
            continue
        root = context.root.resolve(strict=False)
        local_path = (context.root / artifact_path).resolve(strict=False)
        if not local_path.is_relative_to(root):
            issues.append(
                f"release manifest artifact {key} escapes the repository root"
            )
            continue
        if not local_path.is_file():
            issues.append(f"release artifact is missing: {expected.path}")
            continue
        actual = artifact_identity(local_path, context.root, key)
        issues.extend(local_artifact_identity_issues(key, expected, actual))
    return issues


def local_artifact_identity_issues(
    key: str, expected: ArtifactIdentity, actual: ArtifactIdentity
) -> list[str]:
    issues: list[str] = []
    if actual.filename != expected.filename:
        issues.append(f"{key} filename does not match the release manifest")
    if actual.size != expected.size:
        issues.append(f"{key} size does not match the release manifest")
    if actual.sha256 != expected.sha256:
        issues.append(f"{key} sha256 does not match the release manifest")
    if expected.sha1 and actual.sha1 != expected.sha1:
        issues.append(f"{key} sha1 does not match the release manifest")
    if expected.integrity and actual.integrity != expected.integrity:
        issues.append(f"{key} integrity does not match the release manifest")
    return issues


def formula_resource_specs(
    context: ReleaseContext, resources: frozenset[str]
) -> tuple[dict[str, tuple[str, str]], list[str]]:
    """Collect formula pins and report resources that need manual review."""
    lock = _homebrew_lock(context)
    declared = declared_homebrew_build_resources(context)
    required = lock.required
    specs = _resource_specs_from_lock(lock, required | resources, declared)
    issues: list[str] = []
    missing = required - specs.keys()
    if missing:
        issues.append(
            "uv.lock is missing pin metadata for required Homebrew resources: "
            + ", ".join(sorted(missing))
        )
    removed = resources - required - specs.keys() - declared
    if removed:
        issues.append(
            "Homebrew resources missing from uv.lock: "
            + ", ".join(sorted(removed))
            + ". Remove obsolete resource blocks from the formula."
        )
    return specs, issues


def _verify_required_homebrew_resource_specs(
    context: ReleaseContext, formula: FormulaState
) -> list[str]:
    specs, issues = formula_resource_specs(context, formula.resources)
    for resource_name, expected in specs.items():
        actual = formula.resource_specs.get(resource_name)
        if actual is None:
            issues.append(
                f"Homebrew formula resource {resource_name} is missing expected pin metadata"
            )
            continue
        if actual != expected:
            issues.append(
                f"Homebrew formula resource {resource_name} does not match uv.lock pins"
            )
    return issues
