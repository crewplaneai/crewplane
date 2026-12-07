"""Release-authenticated acquisition metadata, separate from numerical identity."""

from __future__ import annotations

import platform
import re
import sys
from importlib.resources import files
from pathlib import PurePosixPath
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import Field, model_validator

from crewplane.artifacts.memory.scoring_assets import ASSET_LIMIT, AssetManifest
from crewplane.core.memory.models import Digest, FrozenModel, digest_payload


class PinnedSource(FrozenModel):
    path: str
    url: str
    revision: str = Field(min_length=1)
    sha256: Digest
    size: int = Field(strict=True, ge=0, le=ASSET_LIMIT)

    @model_validator(mode="after")
    def validate_source(self) -> Self:
        path = PurePosixPath(self.path)
        if (
            not path.parts
            or path.is_absolute()
            or ".." in path.parts
            or "\\" in self.path
            or str(path) != self.path
        ):
            raise ValueError("Pinned files require canonical relative POSIX paths.")
        url = urlsplit(self.url)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username
            or url.password
            or url.fragment
            or url.query
            or self.revision not in url.path.split("/")
        ):
            raise ValueError(
                "Pinned sources require revision-bound HTTPS URLs without credentials."
            )
        if not re.fullmatch(r"[a-f0-9]{40,64}", self.revision):
            raise ValueError(
                "Pinned source revision must be an immutable content identifier."
            )
        return self


class RuntimePackage(PinnedSource):
    size: int = Field(strict=True, ge=0, le=512 * 1024**2)
    name: str = Field(pattern=r"^[a-z0-9]+(?:[-_.][a-z0-9]+)*$")
    version: str = Field(pattern=r"^[0-9][a-zA-Z0-9.!+_-]*$")

    @model_validator(mode="after")
    def validate_wheel(self) -> Self:
        path = PurePosixPath(self.path)
        if (
            len(path.parts) != 2
            or path.parts[0] != "wheelhouse"
            or path.suffix != ".whl"
        ):
            raise ValueError("Runtime packages must be pinned wheelhouse wheels.")
        from packaging.utils import canonicalize_name, parse_wheel_filename
        from packaging.version import Version

        name, version, _, _ = parse_wheel_filename(path.name)
        if name != canonicalize_name(self.name) or version != Version(self.version):
            raise ValueError(
                "Pinned wheel filename disagrees with its package name or version."
            )
        return self


class RuntimeLock(FrozenModel):
    system: Literal["Linux", "Darwin"]
    machine: str = Field(min_length=1)
    python_version: str = Field(pattern=r"^3\.(13|14)$")
    packages: tuple[RuntimePackage, ...] = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def validate_packages(self) -> Self:
        names = {re.sub(r"[-_.]+", "-", item.name) for item in self.packages}
        if len(names) != len(self.packages) or len(
            {p.path for p in self.packages}
        ) != len(names):
            raise ValueError("Duplicate runtime package or wheel path.")
        if not {"onnxruntime", "onnx", "numpy", "tokenizers"} <= names:
            raise ValueError("Runtime lock lacks required numerical packages.")
        if names & {"torch", "transformers", "safetensors", "sentencepiece"}:
            raise ValueError("Unsupported heavyweight runtime dependency.")
        if "crewplane" in names:
            raise ValueError(
                "The installed client supplies the Crewplane scoring code."
            )
        return self


class ReleaseProfile(FrozenModel):
    schema_version: Literal[1] = 1
    profile: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
    backend: Literal["onnx-cpu"] = "onnx-cpu"
    manifest: AssetManifest
    sources: tuple[PinnedSource, ...]
    runtimes: tuple[RuntimeLock, ...] = Field(min_length=1)
    licenses: tuple[str, ...] = Field(min_length=1)
    required_actions: tuple[str, ...] = ()
    installed_bytes: int = Field(strict=True, gt=0)
    staging_bytes: int = Field(strict=True, gt=0)

    @model_validator(mode="after")
    def validate_profile(self) -> Self:
        inventory = {(f.path, f.sha256, f.size) for f in self.manifest.files}
        if (
            len(self.sources) != len(inventory)
            or {(f.path, f.sha256, f.size) for f in self.sources} != inventory
        ):
            raise ValueError(
                "Release sources must exactly match the numerical inventory."
            )
        keys = {(r.system, r.machine, r.python_version) for r in self.runtimes}
        if len(keys) != len(self.runtimes):
            raise ValueError("Duplicate platform runtime lock.")
        for runtime in self.runtimes:
            packages = {p.name: p.version for p in runtime.packages}
            for name in ("onnxruntime", "numpy", "tokenizers", "onnx"):
                if packages.get(name) != getattr(
                    self.manifest.identity, f"{name}_version"
                ):
                    raise ValueError(
                        f"Runtime {name} disagrees with numerical identity."
                    )
        if self.staging_bytes < max(
            self.download_bytes(r) for r in self.runtimes
        ) or self.installed_bytes < sum(f.size for f in self.manifest.files):
            raise ValueError("Release storage budgets are below their declared assets.")
        return self

    @property
    def digest(self) -> str:
        return digest_payload(self.model_dump(mode="json"))

    def download_bytes(self, runtime: RuntimeLock) -> int:
        return sum(f.size for f in self.sources) + sum(p.size for p in runtime.packages)

    @property
    def disk_requirement(self) -> int:
        return self.staging_bytes + self.installed_bytes

    def runtime_for_current_platform(self) -> RuntimeLock:
        key = (
            platform.system(),
            platform.machine(),
            f"{sys.version_info.major}.{sys.version_info.minor}",
        )
        for runtime in self.runtimes:
            if (runtime.system, runtime.machine, runtime.python_version) == key:
                from packaging.tags import sys_tags
                from packaging.utils import parse_wheel_filename

                supported = frozenset(sys_tags())
                for package in runtime.packages:
                    wheel = PurePosixPath(package.path).name
                    if supported.isdisjoint(parse_wheel_filename(wheel)[3]):
                        raise ValueError(
                            f"Memory runtime wheel is incompatible with this interpreter: {wheel}"
                        )
                return runtime
        raise ValueError(
            f"No trusted memory runtime for {'/'.join(key)}; use a supported release/platform."
        )


def resolve_release_profile() -> ReleaseProfile:
    """Load the trust anchor shipped in the client distribution."""
    resource = files("crewplane").joinpath(
        "resources", "memory", "release-profile.json"
    )
    try:
        payload = resource.read_bytes()
    except FileNotFoundError:
        raise ValueError(
            "This Crewplane distribution lacks the authenticated memory release profile "
            "(model exports and runtime wheel locks). "
            "Install a release containing it and run crewplane memory init."
        ) from None
    try:
        return ReleaseProfile.model_validate_json(payload)
    except ValueError as error:
        raise ValueError(
            "Invalid packaged memory release profile. Reinstall the release and run crewplane memory init."
        ) from error
