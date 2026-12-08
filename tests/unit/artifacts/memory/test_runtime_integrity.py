import pytest

from crewplane.artifacts.memory.asset_acquisition import acquire_bundle
from crewplane.artifacts.memory.runtime_integrity import verify_managed_runtime
from tests.helpers.memory_asset_profile import (
    install_fixture_runtime,
    write_release_bundle,
)
from tests.helpers.platforms import requires_project_memory

pytestmark = requires_project_memory


@pytest.mark.parametrize(
    ("metadata", "error"),
    [
        (b"{}", "missing pinned package files"),
        (b"[]", "Invalid generated installation metadata"),
    ],
)
def test_generated_metadata_is_checked_before_the_final_missing_file_check(
    tmp_path, metadata, error
):
    source, generation = tmp_path / "source", tmp_path / "generation"
    generation.mkdir()
    profile = write_release_bundle(source, matching_interpreter=True)
    runtime = profile.runtime_for_current_platform()
    acquire_bundle(profile, runtime, generation, source)
    install_fixture_runtime(generation, runtime)
    root = generation / "runtime"
    site = root / "lib" / f"python{runtime.python_version}" / "site-packages"
    package = runtime.packages[0]
    generated = site / f"{package.name}-{package.version}.dist-info/direct_url.json"
    generated.write_bytes(b"{}")

    assert verify_managed_runtime(generation, runtime) == root / "bin/python"
    assert generated.read_bytes() == b"{}"

    (site / package.name / "__init__.py").unlink()
    generated.write_bytes(metadata)
    with pytest.raises(ValueError, match=error):
        verify_managed_runtime(generation, runtime)
