"""Whether enabled plugin members add nothing the installed environment lacks.

A sealed install (a container image) bakes its venv stamp without plugin members, since the
plugins an operator enables live outside the image. At runtime the expected stamp includes every
enabled member with a pyproject, so the stamp differs even though each member's requirements are
already installed. ``members_satisfied`` answers that one question from the installed
distribution metadata, so ``venv_is_current`` can accept the baked stamp without loosening the
lock check: an unsatisfied requirement, or a member that installs more than requirements, is not
satisfied.
"""
from __future__ import annotations

from collections.abc import Iterable
from importlib import metadata
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from pm.plugin_declarations import read_python_declaration


def _installed_versions(site_packages: Path) -> dict[str, str]:
    return {canonicalize_name(dist.metadata["Name"]): dist.version
            for dist in metadata.distributions(path=[str(site_packages)]) if dist.metadata["Name"]}


def _requirement_satisfied(spec: str, installed: dict[str, str]) -> bool:
    requirement = Requirement(spec)
    if requirement.marker is not None and not requirement.marker.evaluate({"extra": ""}):
        return True  # does not apply to this interpreter
    if requirement.extras:
        return False  # a sync would add the extra's dependencies, which metadata here cannot vouch for
    version = installed.get(canonicalize_name(requirement.name))
    return version is not None and requirement.specifier.contains(version, prereleases=True)


def members_satisfied(members: Iterable[Path], site_packages: Path) -> bool:
    """True when every member only needs distributions already installed in *site_packages*."""
    installed = _installed_versions(site_packages)
    for member in members:
        declaration = read_python_declaration(member)
        if declaration.pyproject_installs:
            return False  # installs the plugin itself, extras or groups: only a sync can supply them
        if not all(_requirement_satisfied(spec, installed) for spec in declaration.install_requirements):
            return False
    return True
