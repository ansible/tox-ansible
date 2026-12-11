# cspell:ignore envlist
"""tox plugin to emit a github matrix."""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import sys
import uuid

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar


try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib  # type: ignore[no-redef]

import yaml

from tox.config.loader.memory import MemoryLoader
from tox.config.loader.section import Section
from tox.config.loader.str_convert import StrConvert
from tox.config.sets import ConfigSet, CoreConfigSet, EnvConfigSet
from tox.plugin import impl
from tox.tox_env.python.api import PY_FACTORS_RE

from tox_ansible.bucketing import (
    apply_matrix_job,
    molecule_scenario_command,
    resolve_matrix_limits,
    write_scenario_matrix,
)
from tox_ansible.impact import ImpactReport, load_impact_report


if TYPE_CHECKING:
    from tox.config.cli.parser import ToxParser
    from tox.config.types import EnvList
    from tox.session.state import State

logger = logging.getLogger(__name__)

ALLOWED_EXTERNALS = [
    "ade",
    "bash",
    "echo",
    "git",
    "sh",
]
ENV_LIST = """
galaxy
{integration, molecule, sanity, unit}-py3.11-{ 2.19 }
{integration, molecule, sanity, unit}-py3.12-{2.19, 2.20, 2.21}
{integration, molecule, sanity, unit}-py3.13-{2.19, 2.20, 2.21, milestone, devel}
{integration, molecule, sanity, unit}-py3.14-{2.20, 2.21, milestone, devel}
"""
# ^ py314 is NOT supported before 2.20! If is in official metadata of the
# release branch, is not supported.
# https://docs.ansible.com/projects/ansible/latest/reference_appendices/release_and_maintenance.html#ansible-core-support-matrix

# Additive AAP/cert cores not already present in ENV_LIST (ADR-001).
# Used when downstream=true -> upstream union DOWNSTREAM_EXTRA.
# Python floor for extras is Hub/partner cert minimum (3.12+), not tox's 3.11 floor.
# https://access.redhat.com/support/policy/updates/ansible-automation-platform
DOWNSTREAM_EXTRA = """
{integration, sanity, unit}-py3.12-{2.16, 2.18}
{integration, sanity, unit}-py3.13-{2.18}
"""

# Installed into collection tox envs (unit/integration/molecule), not tox-ansible itself.
# ansible-compat replaces former pytest-ansible coupling for test-tooling resolution under pip/uv.
OUR_DEPS = [
    "pytest>=7.4.3",  # Oct 2023
    "pytest-xdist>=3.4.0",  # Nov 2023
    "ansible-compat>=25.11.0",  # Nov 2025
]


def _tox_ansible_pytest_plugin_dep() -> str:
    """Pin so collection envs install tox-ansible (pytest11 collection-loader plugin).

    Floor matches the first release that ships ``tox_ansible.pytest_plugin``.

    Returns:
        A setuptools-compatible requirement string for tox-ansible.
    """
    return "tox-ansible>=26.11.0"


COVERAGE_DEPS = [
    "coverage>=7.0.0",  # Dec 2022
    "pytest-cov>=4.1.0",  # May 2023
]

# Paths checked for collection requirements files, keyed by test type.
# From https://github.com/ansible/ansible-compat/blob/main/src/ansible_compat/constants.py#L6-L14
SHARED_REQUIREMENTS_YML = "tests/requirements.yml"
TEST_REQUIREMENTS_YML: dict[str, list[str]] = {
    "unit": [
        SHARED_REQUIREMENTS_YML,
        "tests/unit/requirements.yml",
    ],
    "integration": [
        SHARED_REQUIREMENTS_YML,
        "tests/integration/requirements.yml",
    ],
    # Molecule shares integration collection deps during migration; also
    # accepts a dedicated molecule requirements file when collections split.
    "molecule": [
        SHARED_REQUIREMENTS_YML,
        "tests/integration/requirements.yml",
        "tests/molecule/requirements.yml",
    ],
}

PYTHON_DEPENDENCY_FILES: list[str] = [
    "test-requirements.txt",
    "requirements-test.txt",
    "requirements.txt",
    "tests/unit/requirements.txt",
    "tests/integration/requirements.txt",
    # https://docs.ansible.com/projects/builder/en/latest/collection_metadata/
    "meta/ee-requirements.txt",
]

T = TypeVar("T", bound=ConfigSet)


class AnsibleConfigSet(ConfigSet):
    """The ansible configuration."""

    def register_config(self) -> None:
        """Register the ansible configuration."""
        self.add_config(
            "coverage",
            of_type=bool,
            default=False,
            desc="enable coverage reporting for unit tests",
        )
        self.add_config(
            "skip",
            of_type=list[str],
            default=[],
            desc="ansible configuration",
        )
        self.add_config(
            "downstream",
            of_type=bool,
            default=False,
            desc="union AAP/cert extras onto the upstream matrix (ADR-001)",
        )
        self.add_config(
            "molecule",
            of_type=str,
            default="auto",
            desc="molecule test type: 'auto' (discover), 'true' (force on), 'false' (force off)",
        )
        self.add_config(
            "molecule_append",
            of_type=list[str],
            default=[],
            desc="extra argv appended to the default 'molecule test --all' command",
        )
        self.add_config(
            "molecule_commands",
            of_type=list[str],
            default=[],
            desc="full replacement molecule commands (ignores default and molecule_append)",
        )
        self.add_config(
            "impact_file",
            of_type=str,
            default="",
            desc="path to ImpactReport JSON file from content-plugin-finder for scoped testing",
        )
        self.add_config(
            "matrix_jobs",
            of_type=int,
            default=0,
            desc="time-balanced CI jobs for impact-selected scenarios (0 disables)",
        )
        self.add_config(
            "matrix_max_parallel",
            of_type=int,
            default=0,
            desc="max parallel jobs emitted for GitHub Actions (0 omits the value)",
        )


@dataclass
class AnsibleConfiguration:
    """User-provided tox-ansible configuration.

    Attributes:
        coverage: Enable coverage reporting for unit tests.
        skip: Environment name fragments to skip.
        downstream: When true, union DOWNSTREAM_EXTRA onto ENV_LIST.
        molecule: Molecule test type mode ("auto", "true", or "false").
        molecule_append: Extra argv appended to the default molecule command.
        molecule_commands: Full-replacement molecule commands.
        impact_file: Path to ImpactReport JSON file from content-plugin-finder.
        matrix_jobs: Maximum time-balanced jobs for each scenario kind.
        matrix_max_parallel: Optional GitHub Actions max-parallel cap.
    """

    coverage: bool = False
    skip: list[str] = field(default_factory=list)
    downstream: bool = False
    molecule: str = "auto"
    molecule_append: list[str] = field(default_factory=list)
    molecule_commands: list[str] = field(default_factory=list)
    impact_file: str | None = None
    matrix_jobs: int = 0
    matrix_max_parallel: int | None = None


@dataclass
class AnsibleTestConf:  # pylint: disable=too-many-instance-attributes
    """Ansible test configuration.

    Attributes:
        description: The description of the test.
        deps: The dependencies for the test.
        setenv: The set environment variables for the test.
        skip_install: Skip the installation.
        base_python: The base Python interpreter to use.
        allowlist_externals: The allowed external commands.
        commands_pre: The pre-run commands.
        commands: The commands to run.
        passenv: The pass environment
    """

    description: str
    deps: str
    setenv: str
    skip_install: bool
    base_python: list[str] = field(default_factory=list)
    allowlist_externals: list[str] = field(default_factory=list)
    commands_pre: list[str] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    passenv: list[str] = field(default_factory=list)


def custom_sort(string: str) -> tuple[int, ...]:
    """Convert a env name into a tuple of ints.

    In the case of a string, use the ord() of the first two characters.

    Args:
        string: The string to sort.

    Returns:
        The tuple of converted values.
    """
    parts = re.split(r"\.|-|py", string)
    converted = []
    for part in parts:
        if not part:
            continue
        try:
            converted.append(int(part))
        except ValueError:
            num_part = "".join((str(ord(char)).rjust(3, "0")) for char in part[0:2])
            converted.append(int(num_part))
    return tuple(converted)


@impl
def tox_add_option(parser: ToxParser) -> None:
    """Add the --gh-matrix option to the tox CLI.

    Args:
        parser: The tox CLI parser.
    """
    parser.add_argument(
        "--matrix-scope",
        default="all",
        choices=["all", "galaxy", "molecule", "sanity", "integration", "unit"],
        help="Limit Ansible environments and GitHub matrix output to the selected scope",
    )

    parser.add_argument(
        "--gh-matrix",
        action="store_true",
        default=False,
        help="Emit a github matrix",
    )

    parser.add_argument(
        "--ansible",
        action="store_true",
        default=False,
        help="Enable ansible testing",
    )

    parser.add_argument(
        "--coverage",
        action="store_true",
        default=None,
        help="Enable coverage reporting for unit tests",
    )

    parser.add_argument(
        "--no-coverage",
        action="store_false",
        default=None,
        dest="coverage",
        help="Disable coverage reporting for unit tests",
    )

    parser.add_argument(
        "--impact-file",
        type=str,
        default="",
        metavar="PATH",
        help="Path to ImpactReport JSON file from content-plugin-finder for scoped testing",
    )
    parser.add_argument(
        "--matrix-jobs",
        default="",
        metavar="N",
        help="balance impact-selected scenarios across N CI jobs",
    )
    parser.add_argument(
        "--matrix-max-parallel",
        default="",
        metavar="N",
        help="emit max_parallel for the scenario job matrix",
    )
    parser.add_argument(
        "--gh-matrix-jobs",
        action="store_true",
        default=False,
        help="emit a GitHub Actions matrix of time-balanced scenario jobs",
    )
    parser.add_argument(
        "--matrix-job",
        default="",
        metavar="JOB",
        help="run only the scenarios assigned to one job id, such as integration-1",
    )
    parser.add_argument(
        "--matrix-hash",
        default="",
        metavar="SHA256",
        help="fail --matrix-job when the recomputed matrix hash differs",
    )


@impl
def tox_add_core_config(
    core_conf: CoreConfigSet,  # noqa: ARG001 # pylint: disable=unused-argument
    state: State,
) -> None:
    """Dump the environment list and exit.

    Args:
        core_conf: The core configuration object.
        state: The state object.
    """
    options = state.conf.options
    ansible_flags = (
        (options.gh_matrix, "--gh-matrix"),
        (getattr(options, "gh_matrix_jobs", False), "--gh-matrix-jobs"),
        (bool(getattr(options, "matrix_job", "")), "--matrix-job"),
        (bool(getattr(options, "matrix_hash", "")), "--matrix-hash"),
        (bool(options.coverage), "--coverage"),
    )
    if not options.ansible:
        for enabled, flag in ansible_flags:
            if enabled:
                logger.critical("The %s option requires --ansible", flag)
                sys.exit(1)
        return

    if getattr(options, "gh_matrix_jobs", False):
        if options.gh_matrix:
            logger.critical("Use either --gh-matrix or --gh-matrix-jobs")
            sys.exit(1)
        project_dir = state.conf.src_path.parent.resolve()
        config = _load_ansible_config(state)
        write_scenario_matrix(
            project_dir,
            config.impact_file,
            config.matrix_jobs,
            config.matrix_max_parallel,
            get_collection(project_dir / "galaxy.yml"),
        )
        sys.exit(0)

    env_list = add_ansible_matrix(state, scope=options.matrix_scope)

    if not options.gh_matrix:  # pragma: no cover
        return

    generate_gh_matrix(env_list=env_list, section=options.matrix_scope)
    sys.exit(0)


@impl
def tox_add_env_config(env_conf: EnvConfigSet, state: State) -> None:
    """Add the test requirements and ansible-core to the virtual environment.

    Args:
        env_conf: The environment configuration object.
        state: The state object.
    """
    if not state.conf.options.ansible:  # pragma: no cover
        return

    factors = env_conf.name.split("-")
    expected_factors = 3
    if "galaxy" not in factors and (
        len(factors) != expected_factors
        or factors[0]
        not in [
            "integration",
            "molecule",
            "sanity",
            "unit",
        ]
    ):
        return
    # When run nested, work_dir might become .tox instead of cwd and we don't
    # want to use `state.conf.work_dir` to find the galaxy file. PWD is more
    # reliable, even if there is a chance it might be also changed.
    project_dir = state.conf.src_path.parent.resolve()
    galaxy_path = project_dir / "galaxy.yml"
    collection = get_collection(galaxy_path=galaxy_path)
    pos_args = state.conf.pos_args(to_path=None)

    # Load ansible config and impact report
    ansible_config = _load_ansible_config(state)
    impact_report: ImpactReport | None = None
    if ansible_config.impact_file:
        impact_report = load_impact_report(
            ansible_config.impact_file,
            project_dir,
            collection=collection,
        )

    matrix_job = getattr(state.conf.options, "matrix_job", "") or None
    impact_report = apply_matrix_job(
        impact_report,
        project_dir,
        ansible_config.matrix_jobs,
        ansible_config.matrix_max_parallel,
        matrix_job,
        expected_hash=getattr(state.conf.options, "matrix_hash", "") or None,
    )

    # Extract Python version from environment name (e.g., py3.11 from integration-py3.11-2.18)
    # and explicitly set base_python to prevent tox misinterpreting ansible versions as Python
    base_python: list[str] = []
    if len(factors) >= expected_factors and factors[1].startswith("py"):
        base_python = [factors[1]]
    test_type = factors[0]
    ansible_version = factors[-1] if len(factors) == expected_factors else ""
    coverage_enabled = test_type == "unit" and _coverage_enabled(state)
    coverage_config = (
        _write_coverage_config(env_conf=env_conf, collection=collection)
        if coverage_enabled
        else None
    )
    if test_type == "molecule":
        molecule_commands = ansible_config.molecule_commands
        molecule_append = ansible_config.molecule_append
    else:
        molecule_commands = []
        molecule_append = []

    conf = AnsibleTestConf(
        allowlist_externals=ALLOWED_EXTERNALS,
        base_python=base_python,
        commands_pre=conf_commands_pre(
            collection=collection,
            env_conf=env_conf,
            test_type=test_type,
            ansible_version=ansible_version,
        ),
        commands=conf_commands(
            collection=collection,
            env_conf=env_conf,
            pos_args=pos_args,
            test_type=test_type,
            project_dir=project_dir,
            coverage_config=coverage_config,
            molecule_commands=molecule_commands,
            molecule_append=molecule_append,
            impact_report=impact_report,
            matrix_job=matrix_job,
        ),
        description=desc_for_env(env_conf.name),
        deps=conf_deps(test_type=test_type, coverage_enabled=coverage_enabled),
        passenv=conf_passenv(),
        setenv=conf_setenv(env_conf=env_conf, test_type=test_type),
        skip_install=True,
    )
    loader_args = asdict(conf)
    if not base_python:
        del loader_args["base_python"]
    loader = MemoryLoader(**loader_args)
    env_conf.loaders.append(loader)


def desc_for_env(env: str) -> str:
    """Generate a description for an environment.

    Args:
        env: The environment name.

    Returns:
        The environment description.
    """
    if env == "galaxy":
        return "Build collection and run galaxy-importer on it"
    test_type, python, core = env.split("-")
    ansible_pkg = "ansible-core"

    return f"{test_type.capitalize()} tests using {ansible_pkg} {core} and python {python[2:]}"


def in_action() -> bool:
    """Check if running on Github Actions platform.

    Returns:
        True if running on Github Actions platform.
    """
    return os.environ.get("GITHUB_ACTIONS") == "true"


def _load_pyproject_config(project_dir: Path) -> dict[str, Any] | None:
    """Load tox-ansible configuration from pyproject.toml.

    Looks for ``[tool.tox-ansible]`` in the project's ``pyproject.toml``.

    Args:
        project_dir: The project root directory containing pyproject.toml.

    Returns:
        The parsed ``[tool.tox-ansible]`` table, or ``None`` if the file
        or section is not found.
    """
    pyproject_path = project_dir / "pyproject.toml"
    if not pyproject_path.exists():
        return None
    try:
        with pyproject_path.open("rb") as fh:
            data = tomllib.load(fh)
    except tomllib.TOMLDecodeError:
        logger.warning("Failed to parse %s, skipping", pyproject_path)
        return None
    return data.get("tool", {}).get("tox-ansible")


def _coerce_bool(value: object, *, default: bool = False) -> bool:
    """Coerce a config value to bool with explicit string and int handling.

    Args:
        value: Raw value from TOML or similar.
        default: Fallback when the value cannot be interpreted.

    Returns:
        The coerced boolean.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in {0, 1}:
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off", ""}:
            return False
    elif value is None:
        return default
    logger.warning("Invalid boolean config value %r; using %s", value, default)
    return default


def _coerce_molecule_setting(value: object, *, default: str = "auto") -> str:
    """Coerce a pyproject ``molecule`` value to ``auto``, ``true``, or ``false``.

    Args:
        value: Raw value from TOML (bool, int, str) or INI (str).
        default: Fallback when the value cannot be interpreted.

    Returns:
        Normalized molecule mode string.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int) and value in {0, 1}:
        return "true" if value else "false"
    if value is None:
        return default
    if isinstance(value, str):
        normalized = value.strip().lower()
        modes = {
            "true": "true",
            "1": "true",
            "yes": "true",
            "on": "true",
            "false": "false",
            "0": "false",
            "no": "false",
            "off": "false",
            "auto": "auto",
            "": "auto",
        }
        if normalized in modes:
            return modes[normalized]
    logger.warning("Invalid molecule config value %r; using %r", value, default)
    return default


def discover_molecule_scenarios(project_dir: Path) -> bool:
    """Check if molecule scenarios exist in the collection.

    Looks for subdirectories under ``extensions/molecule/`` that contain
    a ``molecule.yml`` file.

    Args:
        project_dir: The project root directory.

    Returns:
        True if at least one molecule scenario is found.
    """
    molecule_dir = project_dir / "extensions" / "molecule"
    if not molecule_dir.is_dir():
        return False
    return any(
        (scenario / "molecule.yml").is_file()
        for scenario in molecule_dir.iterdir()
        if scenario.is_dir()
    )


def _declares_collection_requirements(requirement: Path) -> bool:
    """Check whether a requirements file declares collection requirements.

    ADE only understands the ``collections`` key, while Molecule also accepts
    role-only requirements files. Passing a role-only file to ADE raises a
    ``KeyError``, so those files must be left to Molecule's role dependency
    handling.

    Args:
        requirement: The requirements file path.

    Returns:
        True when the file declares a ``collections`` list.
    """
    try:
        with requirement.open() as fileh:
            data = yaml.safe_load(fileh)
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("Cannot read molecule requirements file %s: %s", requirement, exc)
        return False
    return isinstance(data, dict) and isinstance(data.get("collections"), list)


def discover_molecule_requirements(project_dir: Path) -> list[str]:
    """Discover scenario-local collection requirement files.

    Molecule keeps a scenario's collection dependencies in
    ``extensions/molecule/<scenario>/requirements.yml``. tox-ansible scopes
    the collections path for molecule environments, so Molecule's own
    dependency step does not install them; the pre-commands install the
    discovered files explicitly. Role-only files are not returned because
    ADE cannot install roles and Molecule handles them itself.

    Args:
        project_dir: The project root directory.

    Returns:
        Relative POSIX paths to the scenario requirement files that declare
        collections, ordered by scenario name.
    """
    molecule_dir = project_dir / "extensions" / "molecule"
    if not molecule_dir.is_dir():
        return []
    requirements = []
    for scenario in sorted(molecule_dir.iterdir(), key=lambda path: path.name):
        requirement = scenario / "requirements.yml"
        if (
            scenario.is_dir()
            and requirement.is_file()
            and _declares_collection_requirements(requirement)
        ):
            requirements.append(requirement.relative_to(project_dir).as_posix())
    return requirements


def discover_integration_tests(project_dir: Path) -> bool:
    """Check if ansible-test or pytest-style integration tests exist.

    Looks for non-empty ``tests/integration/targets/`` (ansible-test) or
    pytest modules under ``tests/integration/`` (``test_*.py`` / ``*_test.py``).

    Args:
        project_dir: The project root directory.

    Returns:
        True if integration test content is found.
    """
    targets = project_dir / "tests" / "integration" / "targets"
    if targets.is_dir() and any(targets.iterdir()):
        return True

    integration_dir = project_dir / "tests" / "integration"
    if not integration_dir.is_dir():
        return False

    return any(
        path.name.startswith("test_") or path.name.endswith("_test.py")
        for path in integration_dir.rglob("*.py")
    )


def _should_include_molecule(
    molecule_setting: str,
    project_dir: Path,
) -> bool:
    """Determine whether molecule environments should be included.

    Args:
        molecule_setting: The molecule config value ("auto", "true", or "false").
        project_dir: The project root directory.

    Returns:
        True if molecule environments should be included.
    """
    if molecule_setting == "true":
        return True
    if molecule_setting == "false":
        return False
    return discover_molecule_scenarios(project_dir)


def _load_ansible_config(state: State) -> AnsibleConfiguration:
    """Load tox-ansible configuration using TOML-over-INI precedence.

    CLI options take precedence over file configuration.

    Args:
        state: The tox state object.

    Returns:
        The resolved tox-ansible configuration.
    """
    project_dir = state.conf.src_path.parent.resolve()
    pyproject_config = _load_pyproject_config(project_dir)

    # CLI impact_file takes precedence (empty string treated as not set)
    cli_impact_file_raw = getattr(state.conf.options, "impact_file", "")
    cli_impact_file: str | None = cli_impact_file_raw or None
    cli_matrix_jobs = getattr(state.conf.options, "matrix_jobs", None)
    cli_matrix_parallel = getattr(state.conf.options, "matrix_max_parallel", None)

    if pyproject_config is not None:
        matrix_jobs, matrix_max_parallel = resolve_matrix_limits(
            pyproject_config.get("matrix_jobs", 0),
            pyproject_config.get("matrix_max_parallel", 0),
            cli_matrix_jobs,
            cli_matrix_parallel,
        )
        return AnsibleConfiguration(
            coverage=_coerce_bool(pyproject_config.get("coverage", False)),
            skip=pyproject_config.get("skip", []),
            downstream=_coerce_bool(pyproject_config.get("downstream", False)),
            molecule=_coerce_molecule_setting(
                pyproject_config.get("molecule", "auto"),
            ),
            molecule_append=pyproject_config.get("molecule_append", []),
            molecule_commands=pyproject_config.get("molecule_commands", []),
            impact_file=cli_impact_file or pyproject_config.get("impact_file") or None,
            matrix_jobs=matrix_jobs,
            matrix_max_parallel=matrix_max_parallel,
        )

    ansible_config = state.conf.get_section_config(
        Section(None, "ansible"),
        base=[],
        of_type=AnsibleConfigSet,
        for_env=None,
    )
    matrix_jobs, matrix_max_parallel = resolve_matrix_limits(
        ansible_config["matrix_jobs"],
        ansible_config["matrix_max_parallel"],
        cli_matrix_jobs,
        cli_matrix_parallel,
    )
    return AnsibleConfiguration(
        coverage=ansible_config["coverage"],
        skip=ansible_config["skip"],
        downstream=ansible_config["downstream"],
        molecule=_coerce_molecule_setting(ansible_config["molecule"]),
        molecule_append=ansible_config["molecule_append"],
        molecule_commands=ansible_config["molecule_commands"],
        impact_file=cli_impact_file or ansible_config["impact_file"] or None,
        matrix_jobs=matrix_jobs,
        matrix_max_parallel=matrix_max_parallel,
    )


def _coverage_enabled(state: State) -> bool:
    """Resolve coverage from the CLI and project configuration.

    Explicit CLI options take precedence over project configuration.

    Args:
        state: The tox state object.

    Returns:
        Whether unit test coverage is enabled.
    """
    cli_coverage: bool | None = getattr(state.conf.options, "coverage", None)
    if cli_coverage is not None:
        return cli_coverage
    return _load_ansible_config(state).coverage


def _env_in_scope(env_name: str, scope: str) -> bool:
    """Return whether an environment belongs to the requested scope.

    Args:
        env_name: The tox environment name.
        scope: The requested matrix scope.

    Returns:
        Whether the environment belongs to the scope.
    """
    return scope in ("all", env_name) or env_name.startswith(f"{scope}-")


def _filter_env_list(
    envs: list[str],
    impact_report: ImpactReport | None,
    ansible_config: AnsibleConfiguration,
    project_dir: Path,
) -> list[str]:
    """Filter molecule/integration environments based on impact or discovery.

    Args:
        envs: The current environment list.
        impact_report: Optional impact report.
        ansible_config: The ansible configuration.
        project_dir: The project root directory.

    Returns:
        The filtered environment list.
    """
    if impact_report is not None:
        if not impact_report.molecule_scenarios:
            envs = [e for e in envs if not e.startswith("molecule-")]
        if not impact_report.integration_targets:
            envs = [e for e in envs if not e.startswith("integration-")]
    else:
        if not _should_include_molecule(ansible_config.molecule, project_dir):
            envs = [e for e in envs if not e.startswith("molecule-")]
        if not discover_integration_tests(project_dir):
            envs = [e for e in envs if not e.startswith("integration-")]
    return envs


def add_ansible_matrix(state: State, scope: str = "all") -> EnvList:
    """Add the ansible matrix to the state.

    When ``downstream`` is enabled in project config, unions ``DOWNSTREAM_EXTRA``
    onto the upstream ``ENV_LIST`` before applying ``skip``.

    When ``impact_file`` is configured, environments are filtered:
    - molecule-* environments are omitted if molecule_scenarios is empty/absent
    - integration-* environments are omitted if integration_targets is empty/absent
    - unit, sanity, and galaxy environments are unaffected

    Args:
        state: The state object.
        scope: The matrix scope to add.

    Returns:
        The environment list.
    """
    project_dir = state.conf.src_path.parent.resolve()
    pyproject_config = _load_pyproject_config(project_dir)

    if state.conf.src_path.name == "tox.ini" and pyproject_config is None:
        msg = (
            "Using a default tox.ini file with tox-ansible plugin is not recommended."
            " Consider adding a [tool.tox-ansible] section to pyproject.toml or using"
            " a tox-ansible.ini file (`tox --ansible -c tox-ansible.ini`) to avoid"
            " unintentionally overriding the tox-ansible environment configurations."
        )
        logger.warning(msg)

    ansible_config = _load_ansible_config(state)

    # Load impact report if configured (collection validation deferred until
    # we have galaxy.yml loaded, which happens per-environment)
    impact_report: ImpactReport | None = None
    if ansible_config.impact_file:
        impact_report = load_impact_report(
            ansible_config.impact_file,
            project_dir,
            collection=None,  # Validate collection name later per-env
        )

    env_list = StrConvert().to_env_list(ENV_LIST)
    if ansible_config.downstream:
        extra = StrConvert().to_env_list(DOWNSTREAM_EXTRA)
        # Deduplicate extras against the upstream env list (final order is
        # set by custom_sort below).
        seen = set(env_list.envs)
        for env_name in extra.envs:
            if env_name not in seen:
                env_list.envs.append(env_name)
                seen.add(env_name)
    env_list.envs = [
        env
        for env in env_list.envs
        if _env_in_scope(env, scope) and all(skip not in env for skip in ansible_config.skip)
    ]

    # Filter based on impact report if present
    env_list.envs = _filter_env_list(env_list.envs, impact_report, ansible_config, project_dir)

    env_list.envs = sorted(env_list.envs, key=custom_sort)
    state.conf.core.loaders.insert(
        0,
        MemoryLoader(
            env_list=env_list,
            ignore_base_python_conflict=True,
        ),
    )
    return env_list


def _check_num_candidates(candidates: list[str], env_name: str) -> None:
    """Check the number of candidates.

    Args:
        candidates: The candidates.
        env_name: The environment name.
    """
    if env_name == "galaxy":
        return
    if len(candidates) > 1:
        err = f"Multiple python versions found in {env_name}"
        logger.critical(err)
        sys.exit(1)
    if len(candidates) == 0:
        err = f"No python version found in {env_name}"
        logger.critical(err)
        sys.exit(1)


def _gen_version(candidates: list[str]) -> str:
    """Generate the version from the candidates.

    Args:
        candidates: The candidates.

    Returns:
        The version.
    """
    if "." in candidates[0]:
        return candidates[0]
    return f"{candidates[0][0]}.{candidates[0][1:]}"


def _extract_py_candidates(env_name: str) -> list[str]:
    """Extract Python version candidates from an environment name.

    Args:
        env_name: The tox environment name (e.g. "unit-py3.11-2.19").

    Returns:
        A list of Python version strings found in the environment factors.
    """
    if env_name == "galaxy":
        return ["3.14"]
    candidates = []
    for factor in env_name.split("-"):
        match = PY_FACTORS_RE.match(factor)
        if match:
            candidates.append(match[2])
    return candidates


def generate_gh_matrix(env_list: EnvList, section: str) -> None:
    """Generate the github matrix.

    Args:
        env_list: The environment list.
        section: The test section to be generated.
    """
    results = []
    for env_name in env_list.envs:
        if not _env_in_scope(env_name, section):  # pragma: no cover
            continue
        factors = env_name.split("-")
        candidates = _extract_py_candidates(env_name)

        _check_num_candidates(candidates=candidates, env_name=env_name)
        version = _gen_version(candidates=candidates)

        results.append(
            {
                "description": desc_for_env(env_name),
                "factors": factors,
                "name": env_name,
                "python": version,
            },
        )

    gh_output = os.getenv("GITHUB_OUTPUT")
    if not gh_output and not in_action():
        value = json.dumps(results, indent=2, sort_keys=True)
        print(value)  # noqa: T201
        return

    if not gh_output:  # pragma: no cover
        err = "GITHUB_OUTPUT environment variable not set"
        logger.critical(err)
        sys.exit(1)

    value = json.dumps(results)

    if "\n" in value:
        eof = f"EOF-{uuid.uuid4()}"
        encoded = f"envlist<<{eof}\n{value}\n{eof}\n"
    else:
        encoded = f"envlist={value}\n"

    with Path(gh_output).open("a", encoding="utf-8") as fileh:
        fileh.write(encoded)


@dataclass
class Collection:
    """Collection information.

    Attributes:
        name: The collection name.
        namespace: The collection namespace.
        version: The collection version.
    """

    name: str
    namespace: str
    version: str


def get_collection(galaxy_path: Path) -> Collection:
    """Extract collection information from the galaxy.yml file.

    Args:
        galaxy_path: The path to the galaxy.yml file.

    Returns:
        The collection name and namespace.
    """
    try:
        with galaxy_path.open() as galaxy_file:
            galaxy = yaml.safe_load(galaxy_file)
    except FileNotFoundError:
        err = f"Unable to find galaxy.yml file at {galaxy_path}"
        logger.critical(err)
        sys.exit(1)

    try:
        c_name = galaxy["name"]
        c_namespace = galaxy["namespace"]
        c_version = galaxy["version"]
    except KeyError as exc:
        err = f"Unable to find {exc} in galaxy.yml"
        logger.critical(err)
        sys.exit(1)
    return Collection(name=c_name, namespace=c_namespace, version=c_version)


def _collection_install_path(env_conf: EnvConfigSet, collection: Collection) -> Path:
    """Build the collection installation path inside a tox environment.

    Args:
        env_conf: The tox environment configuration object.
        collection: The collection info.

    Returns:
        The installed collection path.
    """
    py_ver = env_conf.name.split("-")[1].replace("py", "")
    return (
        Path(env_conf["env_dir"])
        / "lib"
        / f"python{py_ver}"
        / "site-packages"
        / "ansible_collections"
        / collection.namespace
        / collection.name
    )


def _write_coverage_config(
    env_conf: EnvConfigSet,
    collection: Collection,
) -> Path:
    """Write an environment-specific coverage configuration.

    Args:
        env_conf: The tox environment configuration object.
        collection: The collection info.

    Returns:
        The generated coverage configuration path.
    """
    coverage_dir = Path(env_conf["env_dir"]).parent / ".tox-ansible" / "coverage"
    coverage_dir.mkdir(parents=True, exist_ok=True)
    coverage_config = coverage_dir / f"{env_conf.name}.ini"
    installed_plugins = _collection_install_path(env_conf, collection) / "plugins"
    coverage_data = Path(env_conf["env_dir"]).resolve() / ".coverage"
    coverage_config.write_text(
        "[run]\n"
        f"data_file = {coverage_data}\n"
        "source =\n"
        "    plugins\n"
        f"    {installed_plugins}\n"
        "\n"
        "[paths]\n"
        "source =\n"
        "    plugins\n"
        f"    {installed_plugins}\n"
        "\n"
        "[report]\n"
        "include_namespace_packages = true\n"
        "show_missing = true\n",
        encoding="utf-8",
    )
    return coverage_config


def conf_commands(  # noqa: PLR0913
    collection: Collection,
    env_conf: EnvConfigSet,
    pos_args: tuple[str, ...] | None,
    test_type: str,
    *,
    project_dir: Path | None = None,
    coverage_config: Path | None = None,
    molecule_commands: list[str] | None = None,
    molecule_append: list[str] | None = None,
    impact_report: ImpactReport | None = None,
    matrix_job: str | None = None,
) -> list[str]:
    """Build the commands for the tox environment.

    Args:
        collection: The collection info.
        env_conf: The tox environment configuration object.
        pos_args: Positional arguments passed to tox command.
        test_type: The test type.
        project_dir: The project root directory.
        coverage_config: The generated coverage configuration path.
        molecule_commands: Full-replacement molecule commands from config.
        molecule_append: Extra argv appended to the default molecule command.
        impact_report: Optional ImpactReport for scoped testing.
        matrix_job: Scenario job id selected with ``--matrix-job``.

    Returns:
        The commands to run.
    """
    if matrix_job and test_type in {"integration", "molecule"}:
        job_kind = matrix_job.split("-", 1)[0]
        if test_type != job_kind:
            logger.warning(
                "Skipping %s environment; --matrix-job %s selects %s scenarios",
                test_type,
                matrix_job,
                job_kind,
            )
            return [f"echo skipping {test_type} for --matrix-job {shlex.quote(matrix_job)}"]
    if test_type == "integration":
        return conf_commands_for_integration(
            collection=collection,
            env_conf=env_conf,
            pos_args=pos_args,
            project_dir=project_dir,
            impact_report=impact_report,
            strict_scope=matrix_job is not None,
        )
    if test_type == "unit":
        return conf_commands_for_integration_unit(
            pos_args=pos_args,
            test_type=test_type,
            coverage_config=coverage_config,
        )
    if test_type == "molecule":
        if matrix_job and molecule_commands:
            logger.critical(
                "molecule_commands cannot be used with --matrix-job %s; "
                "remove molecule_commands so the selected scenarios can run",
                matrix_job,
            )
            sys.exit(1)
        return conf_commands_for_molecule(
            pos_args=pos_args,
            molecule_commands=molecule_commands,
            molecule_append=molecule_append,
            impact_report=impact_report,
        )
    if test_type == "sanity":
        return conf_commands_for_sanity(
            collection=collection,
            env_conf=env_conf,
            pos_args=pos_args,
        )
    if test_type == "galaxy":
        return conf_commands_for_galaxy(
            collection=collection,
            env_conf=env_conf,
        )
    err = f"Unknown test type {test_type}"
    logger.critical(err)
    sys.exit(1)


def conf_commands_for_integration_unit(
    pos_args: tuple[str, ...] | None,
    test_type: str,
    coverage_config: Path | None = None,
) -> list[str]:
    """Build the commands for integration and unit tests.

    Args:
        pos_args: Positional arguments passed to tox command.
        test_type: The test type, either "integration" or "unit".
        coverage_config: The generated coverage configuration path.

    Returns:
        The commands to run.
    """
    args = f" {' '.join(pos_args)} " if pos_args else " "
    coverage_args = (
        f" --cov --cov-config={coverage_config}"
        if test_type == "unit" and coverage_config is not None
        else ""
    )

    command = f"python3 -m pytest{coverage_args}{args}{Path()}/tests/{test_type}"
    return [command]


def conf_commands_for_molecule(
    pos_args: tuple[str, ...] | None,
    molecule_commands: list[str] | None = None,
    molecule_append: list[str] | None = None,
    impact_report: ImpactReport | None = None,
) -> list[str]:
    """Build the commands for molecule tests.

    Default is ``python3 -m molecule test --all``. ``molecule_append`` adds
    argv after that default. Non-empty ``molecule_commands`` fully replaces the
    default (and ignores ``molecule_append`` / ``pos_args`` / ``impact_report``).

    When ``impact_report`` provides ``molecule_scenarios``, the command is scoped
    to run only those specific scenarios instead of ``--all``.

    Args:
        pos_args: Positional arguments passed to tox command.
        molecule_commands: Full-replacement molecule commands from config.
        molecule_append: Extra argv appended to the default molecule command.
        impact_report: Optional ImpactReport for scoped testing.

    Returns:
        The commands to run.
    """
    if molecule_commands:
        return list(molecule_commands)

    if impact_report and impact_report.molecule_scenarios:
        return [
            molecule_scenario_command(scenario_path, molecule_append, pos_args)
            for scenario_path in impact_report.molecule_scenarios
        ]

    # Default: run all scenarios
    parts = ["python3", "-m", "molecule", "test", "--all"]
    if molecule_append:
        parts.extend(molecule_append)
    if pos_args:
        parts.extend(pos_args)
    return [" ".join(parts)]


def _resolve_ansible_test_targets(
    integration_targets: list[str],
    targets_dir: Path,
) -> tuple[list[str], list[str]]:
    """Split impact targets into found and missing ansible-test target names.

    Args:
        integration_targets: Paths from the impact report.
        targets_dir: The collection's tests/integration/targets directory.

    Returns:
        A tuple of (valid_targets, missing_targets).
    """
    found = []
    missing = []
    for target_path in integration_targets:
        target_name = Path(target_path).name
        if (targets_dir / target_name).is_dir():
            found.append(target_name)
        else:
            missing.append(target_name)
    return found, missing


def conf_commands_for_integration(  # noqa: PLR0913
    collection: Collection,
    env_conf: EnvConfigSet,
    pos_args: tuple[str, ...] | None,
    project_dir: Path | None = None,
    impact_report: ImpactReport | None = None,
    *,
    strict_scope: bool = False,
) -> list[str]:
    """Build the commands for integration tests.

    When ``impact_report`` provides ``integration_targets`` and the collection
    uses ansible-test style targets (tests/integration/targets/), uses ansible-test
    to run only those specific targets. Otherwise falls back to pytest behavior.

    Args:
        collection: The collection info.
        env_conf: The tox environment configuration object.
        pos_args: Positional arguments passed to tox command.
        project_dir: The project root directory.
        impact_report: Optional ImpactReport for scoped testing.
        strict_scope: When true, fail if an assigned target is missing instead of
            running a partial list or the full integration suite.

    Returns:
        The commands to run.
    """
    # If we have an impact report with integration targets, check if ansible-test style
    if impact_report and impact_report.integration_targets:
        base_dir = project_dir or Path.cwd()
        targets_dir = base_dir / "tests" / "integration" / "targets"
        ansible_test_targets, missing_targets = _resolve_ansible_test_targets(
            impact_report.integration_targets, targets_dir
        )

        # Warn about missing targets
        for target in missing_targets:
            logger.warning(
                "Integration target '%s' from impact report not found at %s/%s",
                target,
                targets_dir,
                target,
            )

        if strict_scope and missing_targets:
            logger.critical(
                "Assigned integration targets not found under %s: %s",
                targets_dir,
                ", ".join(missing_targets),
            )
            sys.exit(1)

        # Use ansible-test only if we found valid ansible-test style targets
        if ansible_test_targets:
            py_ver = env_conf.name.split("-")[1].replace("py", "")
            collection_path = _collection_install_path(env_conf, collection)

            # Build ansible-test integration command with specific targets
            # Quote target names for shell safety (validated during load, but defense in depth)
            args = f" {' '.join(pos_args)}" if pos_args else ""
            targets_str = " ".join(shlex.quote(t) for t in ansible_test_targets)
            command = (
                f"ansible-test integration --local --requirements "
                f"--python {py_ver}{args} {targets_str}"
            )
            full_command = f"bash -c 'cd {collection_path} && {command}'"
            return [full_command]

        # All targets were missing - warn about fallback to pytest
        # (missing_targets is guaranteed non-empty here since we had targets
        # but none were found, otherwise we'd have returned above)
        logger.warning(
            "No valid ansible-test targets found from impact report; "
            "falling back to pytest integration tests"
        )

    if strict_scope:
        logger.critical("Matrix job has no integration targets to run")
        sys.exit(1)

    # Default pytest-based integration test command
    return conf_commands_for_integration_unit(
        pos_args=pos_args,
        test_type="integration",
        coverage_config=None,
    )


def conf_commands_for_sanity(
    collection: Collection,
    env_conf: EnvConfigSet,
    pos_args: tuple[str, ...] | None,
) -> list[str]:
    """Add commands for sanity tests.

    Args:
        collection: The collection info.
        env_conf: The tox environment configuration object.
        pos_args: Positional arguments passed to tox command.

    Returns:
        The commands to run.
    """
    commands = []

    args = f" {' '.join(pos_args)}" if pos_args else ""

    py_ver = env_conf.name.split("-")[1].replace("py", "")
    collection_path = _collection_install_path(env_conf, collection)

    command = f"ansible-test sanity --local --requirements --python {py_ver}{args}"
    full_command = f"bash -c 'cd {collection_path} && {command}'"
    commands.append(full_command)
    return commands


def conf_commands_for_galaxy(
    collection: Collection,  # noqa: ARG001
    env_conf: EnvConfigSet,
) -> list[str]:
    """Add commands for sanity tests.

    Args:
        collection: The collection info.
        env_conf: The tox environment configuration object.

    Returns:
        The commands to run.
    """
    commands = []
    env_tmp_dir = env_conf["env_tmp_dir"]
    env_log_dir = env_conf["env_log_dir"]
    env_python = env_conf["env_python"]
    config_dir = env_conf._conf.src_path.parent.resolve()
    commands.append(
        f"bash -c 'cd {env_log_dir} && "
        f"{env_python} -m galaxy_importer.main "
        f"--git-clone-path {config_dir} --output-path {env_tmp_dir}'"
    )

    return commands


def _add_collection_req_commands(
    commands: list[str],
    found_reqs: list[str],
    envdir: str,
    acv: str,
    end_group: str,
) -> None:
    """Append ade install commands for each discovered requirements file.

    Args:
        commands: The command list to append to.
        found_reqs: Requirement file paths that exist on disk.
        envdir: The tox environment directory.
        acv: The ansible-core version specifier.
        end_group: The CI group-close command string.
    """
    if in_action():
        commands.append("echo ::group::Install collection requirements with ade")
    for req_path in found_reqs:
        ade_req_cmd = (
            f"ade install -r {shlex.quote(req_path)} "
            f"--venv {envdir} --acv {acv} --no-seed --im none"
        )
        script = f"{ade_req_cmd}; rc=$?; if [ $rc -ne 0 ] && [ $rc -ne 2 ]; then exit $rc; fi"
        commands.append(f"bash -c {shlex.quote(script)}")
    if in_action():
        commands.append(end_group)


def _add_sanity_git_init(
    commands: list[str],
    env_conf: EnvConfigSet,
    collection: Collection,
    end_group: str,
) -> None:
    """Append git-init commands needed to work around ansible/ansible#68499.

    Args:
        commands: The command list to append to.
        env_conf: The tox environment configuration object.
        collection: The collection info.
        end_group: The CI group-close command string.
    """
    collection_path = _collection_install_path(env_conf, collection)
    if in_action():  # pragma: no cover
        commands.append("echo ::group::Initialize the collection to avoid ansible #68499")
    git_cfg = "git config --global init.defaultBranch main"
    git_init = "git init ."
    commands.append(f"bash -c 'cd {collection_path} && {git_cfg} && {git_init}'")
    if in_action():  # pragma: no cover
        commands.append(end_group)


def conf_commands_pre(
    env_conf: EnvConfigSet,
    collection: Collection,
    test_type: str,
    ansible_version: str,
) -> list[str]:
    """Install the collection using ade (ansible-dev-environment).

    Args:
        env_conf: The tox environment configuration object.
        collection: The collection info.
        test_type: The test type, either "integration", "unit", "sanity", or "galaxy".
        ansible_version: The ansible version factor from the env name.

    Returns:
        The commands to pre run.
    """
    if test_type == "galaxy":
        return []

    commands = []
    envdir = env_conf["env_dir"]
    end_group = "echo ::endgroup::"

    if ansible_version in ("devel", "milestone"):
        acv = ansible_version
    else:
        acv = f"stable-{ansible_version}"

    if in_action():
        commands.append("echo ::group::Install collection with ade")
    editable = " -e" if test_type != "sanity" else ""
    ade_cmd = f"ade install{editable} --venv {envdir} --acv {acv} --no-seed --im none ."
    commands.append(
        f"bash -c '{ade_cmd}; rc=$?; if [ $rc -ne 0 ] && [ $rc -ne 2 ]; then exit $rc; fi'",
    )
    if in_action():
        commands.append(end_group)

    cwd = Path.cwd()
    req_paths = list(TEST_REQUIREMENTS_YML.get(test_type, []))
    if test_type == "molecule":
        req_paths.extend(discover_molecule_requirements(cwd))
    found_reqs = [p for p in req_paths if (cwd / p).is_file()]
    if found_reqs:
        _add_collection_req_commands(commands, found_reqs, envdir, acv, end_group)

    if test_type == "sanity":
        _add_sanity_git_init(commands, env_conf, collection, end_group)

    return commands


def _test_deps(test_type: str, *, coverage_enabled: bool) -> list[str]:
    """Assemble dependencies for integration and unit test environments.

    Args:
        test_type: The test type, either "integration" or "unit".
        coverage_enabled: Whether unit test coverage is enabled.

    Returns:
        The dependencies as a list of requirement strings.
    """
    deps = list(OUR_DEPS)
    deps.append(_tox_ansible_pytest_plugin_dep())
    if test_type == "unit" and coverage_enabled:
        deps.extend(COVERAGE_DEPS)
    if test_type in ("integration", "molecule"):
        deps.append("molecule>=26.4.0")
    cwd = Path.cwd()
    for req_file in PYTHON_DEPENDENCY_FILES:
        try:
            with (cwd / req_file).open() as fileh:
                deps.extend(fileh.read().splitlines())
        except FileNotFoundError:
            pass
    return deps


def conf_deps(test_type: str, *, coverage_enabled: bool = False) -> str:
    """Add dependencies to the tox environment.

    Args:
        test_type: The test type, either "integration", "unit", or "sanity".
        coverage_enabled: Whether unit test coverage is enabled.

    Returns:
        The dependencies.
    """
    deps: list[str] = []
    if test_type == "galaxy":
        deps.append("galaxy-importer>=0.4.31")
    else:
        deps.append("ansible-dev-environment>=26.2.0")
        if test_type in ("integration", "molecule", "unit"):
            deps.extend(_test_deps(test_type, coverage_enabled=coverage_enabled))
    return "\n".join(deps)


def conf_passenv() -> list[str]:
    """Build the pass environment variables for the tox environment.

    Returns:
        The pass environment variables.
    """
    passenv = []
    passenv.append("GITHUB_TOKEN")
    return passenv


def conf_setenv(env_conf: EnvConfigSet, test_type: str) -> str:
    """Build the set environment variables for the tox environment.

    Set the XDG_CACHE_HOME to the environment directory to isolate it

    Args:
        env_conf: The tox environment configuration object.
        test_type: The test type.

    Returns:
        The set environment variables.
    """
    setenv = [
        f"XDG_CACHE_HOME={env_conf['env_dir']}/.cache",
    ]

    if test_type != "galaxy":
        setenv.insert(0, "ANSIBLE_COLLECTIONS_PATH=.")

    # due to the ceilings used by galaxy-importer, use of constraints will
    # likely cause installation failures.
    if test_type == "galaxy":
        setenv.append("PIP_CONSTRAINT=/dev/null")
        setenv.append("UV_CONSTRAINT=/dev/null")
    return "\n".join(setenv)
