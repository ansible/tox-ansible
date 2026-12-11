"""Unit plugin tests."""

from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import re
import typing

from pathlib import Path

import pytest
import yaml

from tox.config.cli.parse import Options
from tox.config.cli.parser import Parsed
from tox.config.loader.memory import MemoryLoader
from tox.config.main import Config
from tox.config.source import discover_source
from tox.config.types import EnvList
from tox.report import ToxHandler
from tox.session.state import State

from tox_ansible.plugin import (
    PYTHON_DEPENDENCY_FILES,
    Collection,
    _collection_install_path,
    _coverage_enabled,
    _env_in_scope,
    _load_ansible_config,
    _load_pyproject_config,
    _write_coverage_config,
    add_ansible_matrix,
    conf_commands,
    conf_commands_pre,
    conf_deps,
    conf_setenv,
    generate_gh_matrix,
    get_collection,
    tox_add_env_config,
)


if typing.TYPE_CHECKING:
    from collections.abc import Generator


def _parsed(**kwargs: object) -> Parsed:
    kwargs.setdefault("override", [])
    kwargs.setdefault("result_json", None)
    return Parsed(**kwargs)


@pytest.mark.parametrize(
    "scope",
    ("all", "galaxy", "integration", "sanity", "unit"),
)
def test_env_in_scope(scope: str) -> None:
    """Test matching an environment against every supported matrix scope.

    Args:
        scope: The matrix scope to test.
    """
    assert _env_in_scope("unit-py3.13-2.21", scope) is (scope in ("all", "unit"))


def test_galaxy_env_in_scope() -> None:
    """Test matching the single-name galaxy environment."""
    assert _env_in_scope("galaxy", "galaxy")
    assert not _env_in_scope("galaxy_import", "galaxy")


def test_commands_pre_unit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Test pre-command generation for unit tests.

    Args:
        monkeypatch: Pytest fixture.
        tmp_path: Pytest fixture.
    """
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.chdir(tmp_path)

    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    source = discover_source(ini_file, None)

    conf = Config.make(
        _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("unit-py3.13-2.19")

    conf.add_config(
        keys=["env_dir", "envdir"],
        of_type=Path,
        default=tmp_path,
        desc="",
    )

    result = conf_commands_pre(
        env_conf=conf,
        collection=Collection(name="test", namespace="test", version="1.0.0"),
        test_type="unit",
        ansible_version="2.19",
    )
    expected_commands = 3
    assert len(result) == expected_commands, result
    assert result[0] == "echo ::group::Install collection with ade"
    assert "ade install -e --venv" in result[1]
    assert "--acv stable-2.19 --no-seed --im none ." in result[1]
    assert result[2] == "echo ::endgroup::"


def test_commands_pre_molecule_installs_scenario_requirements(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A scenario-local requirements.yml is installed for molecule envs (#591).

    Args:
        monkeypatch: Pytest fixture.
        tmp_path: Pytest fixture.
    """
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.chdir(tmp_path)
    scenario_req = tmp_path / "extensions" / "molecule" / "default" / "requirements.yml"
    scenario_req.parent.mkdir(parents=True)
    scenario_req.write_text("---\ncollections:\n  - name: community.general\n", encoding="utf-8")

    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    source = discover_source(ini_file, None)

    conf = Config.make(
        _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("molecule-py3.13-2.19")

    conf.add_config(
        keys=["env_dir", "envdir"],
        of_type=Path,
        default=tmp_path,
        desc="",
    )

    result = conf_commands_pre(
        env_conf=conf,
        collection=Collection(name="test", namespace="test", version="1.0.0"),
        test_type="molecule",
        ansible_version="2.19",
    )
    installed = [cmd for cmd in result if "requirements.yml" in cmd]
    assert any("extensions/molecule/default/requirements.yml" in cmd for cmd in installed), result


def test_commands_pre_sanity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Test pre-command generation for sanity tests includes git init.

    Args:
        monkeypatch: Pytest fixture.
        tmp_path: Pytest fixture.
    """
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.chdir(tmp_path)

    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    source = discover_source(ini_file, None)

    conf = Config.make(
        _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("sanity-py3.13-2.19")

    conf.add_config(
        keys=["env_dir", "envdir"],
        of_type=Path,
        default=tmp_path,
        desc="",
    )

    result = conf_commands_pre(
        env_conf=conf,
        collection=Collection(name="test", namespace="test", version="1.0.0"),
        test_type="sanity",
        ansible_version="2.19",
    )
    expected_commands = 6
    assert len(result) == expected_commands, result
    assert "ade install --venv" in result[1]
    assert "ade install -e" not in result[1]
    assert "git init" in result[4]
    assert "lib/python3.13/site-packages/ansible_collections/test/test" in result[4]


def test_commands_pre_galaxy() -> None:
    """Test pre-command generation for galaxy returns empty list."""
    result = conf_commands_pre(
        env_conf=None,  # type: ignore[arg-type]
        collection=Collection(name="test", namespace="test", version="1.0.0"),
        test_type="galaxy",
        ansible_version="",
    )
    assert not result


def test_commands_pre_devel(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Test pre-command generation passes devel as-is to --acv.

    Args:
        monkeypatch: Pytest fixture.
        tmp_path: Pytest fixture.
    """
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.chdir(tmp_path)

    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    source = discover_source(ini_file, None)

    conf = Config.make(
        _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("unit-py3.13-devel")

    conf.add_config(
        keys=["env_dir", "envdir"],
        of_type=Path,
        default=tmp_path,
        desc="",
    )

    result = conf_commands_pre(
        env_conf=conf,
        collection=Collection(name="test", namespace="test", version="1.0.0"),
        test_type="unit",
        ansible_version="devel",
    )
    assert len(result) == 1
    assert "ade install -e" in result[0]
    assert "--acv devel --no-seed" in result[0]


def test_commands_pre_milestone(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Test pre-command generation passes milestone as-is to --acv.

    Args:
        monkeypatch: Pytest fixture.
        tmp_path: Pytest fixture.
    """
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.chdir(tmp_path)

    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    source = discover_source(ini_file, None)

    conf = Config.make(
        _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("unit-py3.13-milestone")

    conf.add_config(
        keys=["env_dir", "envdir"],
        of_type=Path,
        default=tmp_path,
        desc="",
    )

    result = conf_commands_pre(
        env_conf=conf,
        collection=Collection(name="test", namespace="test", version="1.0.0"),
        test_type="unit",
        ansible_version="milestone",
    )
    assert len(result) == 1
    assert "ade install -e" in result[0]
    assert "--acv milestone --no-seed" in result[0]


def test_commands_pre_unit_with_requirements(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Test pre-command generation discovers unit requirements.yml files.

    Args:
        monkeypatch: Pytest fixture.
        tmp_path: Pytest fixture.
    """
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.chdir(tmp_path)

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "requirements.yml").write_text("collections: []")
    (tmp_path / "tests" / "unit").mkdir()
    (tmp_path / "tests" / "unit" / "requirements.yml").write_text("collections: []")

    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    source = discover_source(ini_file, None)

    conf = Config.make(
        _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("unit-py3.13-2.19")

    conf.add_config(
        keys=["env_dir", "envdir"],
        of_type=Path,
        default=tmp_path,
        desc="",
    )

    result = conf_commands_pre(
        env_conf=conf,
        collection=Collection(name="test", namespace="test", version="1.0.0"),
        test_type="unit",
        ansible_version="2.19",
    )
    expected_commands = 7
    assert len(result) == expected_commands, result
    assert result[3] == "echo ::group::Install collection requirements with ade"
    assert "ade install -r tests/requirements.yml" in result[4]
    assert "ade install -r tests/unit/requirements.yml" in result[5]
    assert result[6] == "echo ::endgroup::"


def test_commands_pre_integration_with_requirements(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Test pre-command generation discovers integration requirements.yml files.

    Args:
        monkeypatch: Pytest fixture.
        tmp_path: Pytest fixture.
    """
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.chdir(tmp_path)

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "requirements.yml").write_text("collections: []")
    (tmp_path / "tests" / "integration").mkdir()
    (tmp_path / "tests" / "integration" / "requirements.yml").write_text("collections: []")

    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    source = discover_source(ini_file, None)

    conf = Config.make(
        _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("integration-py3.13-2.19")

    conf.add_config(
        keys=["env_dir", "envdir"],
        of_type=Path,
        default=tmp_path,
        desc="",
    )

    result = conf_commands_pre(
        env_conf=conf,
        collection=Collection(name="test", namespace="test", version="1.0.0"),
        test_type="integration",
        ansible_version="2.19",
    )
    expected_commands = 7
    assert len(result) == expected_commands, result
    assert "ade install -r tests/requirements.yml" in result[4]
    assert "ade install -r tests/integration/requirements.yml" in result[5]


def test_commands_pre_unit_partial_requirements(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Test pre-command generation with only shared tests/requirements.yml.

    Args:
        monkeypatch: Pytest fixture.
        tmp_path: Pytest fixture.
    """
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.chdir(tmp_path)

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "requirements.yml").write_text("collections: []")

    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    source = discover_source(ini_file, None)

    conf = Config.make(
        _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("unit-py3.13-2.19")

    conf.add_config(
        keys=["env_dir", "envdir"],
        of_type=Path,
        default=tmp_path,
        desc="",
    )

    result = conf_commands_pre(
        env_conf=conf,
        collection=Collection(name="test", namespace="test", version="1.0.0"),
        test_type="unit",
        ansible_version="2.19",
    )
    expected_commands = 2
    assert len(result) == expected_commands, result
    assert "ade install -r tests/requirements.yml" in result[1]
    assert "tests/unit/requirements.yml" not in str(result)


def test_commands_pre_sanity_ignores_requirements(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Test that sanity pre-commands do not install test requirements.

    Args:
        monkeypatch: Pytest fixture.
        tmp_path: Pytest fixture.
    """
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.chdir(tmp_path)

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "requirements.yml").write_text("collections: []")

    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    source = discover_source(ini_file, None)

    conf = Config.make(
        _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("sanity-py3.13-2.19")

    conf.add_config(
        keys=["env_dir", "envdir"],
        of_type=Path,
        default=tmp_path,
        desc="",
    )

    result = conf_commands_pre(
        env_conf=conf,
        collection=Collection(name="test", namespace="test", version="1.0.0"),
        test_type="sanity",
        ansible_version="2.19",
    )
    expected_commands = 6
    assert len(result) == expected_commands, result
    assert not any("ade install -r" in cmd for cmd in result)


def test_commands_pre_no_requirements(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Test pre-command generation with no requirements files present.

    Args:
        monkeypatch: Pytest fixture.
        tmp_path: Pytest fixture.
    """
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.chdir(tmp_path)

    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    source = discover_source(ini_file, None)

    conf = Config.make(
        _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("unit-py3.13-2.19")

    conf.add_config(
        keys=["env_dir", "envdir"],
        of_type=Path,
        default=tmp_path,
        desc="",
    )

    result = conf_commands_pre(
        env_conf=conf,
        collection=Collection(name="test", namespace="test", version="1.0.0"),
        test_type="unit",
        ansible_version="2.19",
    )
    assert len(result) == 1
    assert "ade install -e" in result[0]
    assert not any("ade install -r" in cmd for cmd in result)


def test_check_num_candidates_2(caplog: pytest.LogCaptureFixture) -> None:
    """Test the number of candidates check.

    Args:
        caplog: Pytest fixture.
    """
    environment_list = EnvList(envs=["integration-py3.14-py3.14"])
    with pytest.raises(SystemExit, match="1"):
        generate_gh_matrix(environment_list, "all")
    logs = caplog.text
    assert "Multiple python versions found" in logs


def test_check_num_candidates_0(caplog: pytest.LogCaptureFixture) -> None:
    """Test the number of candidates check.

    Args:
        caplog: Pytest fixture.
    """
    environment_list = EnvList(envs=["integration-foo-foo"])
    with pytest.raises(SystemExit, match="1"):
        generate_gh_matrix(environment_list, "all")
    logs = caplog.text
    assert "No python version found" in logs


@pytest.mark.parametrize("python", ("py314", "py3.14"))
def test_gen_version_matrix(python: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test the version matrix generation.

    Args:
        python: Python version.
        tmp_path: Pytest fixture.
        monkeypatch: Pytest fixture.
    """
    av = "2.19"
    environment_list = EnvList(envs=[f"integration-{python}-{av}"])
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    gh_output = tmp_path / "matrix.json"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_output))
    generate_gh_matrix(environment_list, "all")
    result = gh_output.read_text()
    json_string = re.match(r"envlist=(?P<json>.*)$", result)
    assert json_string
    json_result = json.loads(json_string.group("json"))
    assert json_result[0] == {
        "description": f"Integration tests using ansible-core {av} and python {python[2:]}",
        "factors": ["integration", python, av],
        "name": f"integration-{python}-{av}",
        "python": "3.14",
    }


def test_gen_version_matrix_with_nl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test the version matrix generation when it contains a newline.

    Args:
        tmp_path: Pytest fixture.
        monkeypatch: Pytest fixture.
    """
    environment_list = EnvList(envs=["integration-py3.14-2.19"])
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    gh_output = tmp_path / "matrix.json"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_output))

    json_dumps = json.dumps

    def json_dumps_mock(result: list[dict[str, str]]) -> str:
        """Mock json.dumps.

        Args:
            result: Result.

        Returns:
            str: JSON string.
        """
        return json_dumps(result, indent=4)

    monkeypatch.setattr("json.dumps", json_dumps_mock)

    generate_gh_matrix(environment_list, "all")
    result = gh_output.read_text()
    assert result.startswith("envlist<<EOF")


def test_get_collection_file_missing(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the collection name retrieval when the file is missing.

    Args:
        tmp_path: Pytest fixture.
        caplog: Pytest fixture for log capture
    """
    with pytest.raises(SystemExit, match="1"):
        get_collection(tmp_path / "galaxy.yml")
    logs = caplog.text
    assert "Unable to find galaxy.yml" in logs


def test_get_collection_broken(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the collection name retrieval when the file is missing.

    Args:
        tmp_path: Pytest fixture.
        caplog: Pytest fixture for log capture
    """
    galaxy_file = tmp_path / "galaxy.yml"
    contents = {"namespace": "test", "no_name": "test"}
    galaxy_file.write_text(yaml.dump(contents))
    with pytest.raises(SystemExit, match="1"):
        get_collection(tmp_path / "galaxy.yml")
    logs = caplog.text
    assert "Unable to find 'name' in galaxy.yml" in logs


def test_get_collection_success(
    tmp_path: Path,
) -> None:
    """Test the collection name retrieval when the file is missing.

    Args:
        tmp_path: Pytest fixture.
    """
    galaxy_file = tmp_path / "galaxy.yml"
    contents = {"namespace": "test", "name": "test", "version": "1.0.0"}
    galaxy_file.write_text(yaml.dump(contents))
    collection = get_collection(tmp_path / "galaxy.yml")
    assert collection.name == "test"
    assert collection.namespace == "test"
    assert collection.version == "1.0.0"


def test_conf_commands_unit(tmp_path: Path) -> None:
    """Test the conf_commands function.

    Args:
        tmp_path: Pytest fixture.
    """
    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    source = discover_source(ini_file, None)

    conf = Config.make(
        _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("unit-py3.14-2.19")

    result = conf_commands(
        env_conf=conf,
        collection=Collection(name="test", namespace="test", version="1.0.0"),
        test_type="unit",
        pos_args=None,
    )
    assert len(result) == 1
    assert result[0] == "python3 -m pytest ./tests/unit"


def test_conf_commands_unit_coverage(tmp_path: Path) -> None:
    """Test coverage arguments are added to unit test commands.

    Args:
        tmp_path: Pytest fixture.
    """
    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    source = discover_source(ini_file, None)
    conf = Config.make(
        _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("unit-py3.14-2.19")
    coverage_config = tmp_path / "coverage.ini"

    result = conf_commands(
        env_conf=conf,
        collection=Collection(name="test", namespace="test", version="1.0.0"),
        test_type="unit",
        pos_args=("--cov-report=xml", "-v"),
        coverage_config=coverage_config,
    )

    assert result == [
        (
            f"python3 -m pytest --cov --cov-config={coverage_config} "
            "--cov-report=xml -v ./tests/unit"
        ),
    ]


def test_conf_commands_unit_ignores_matrix_job(tmp_path: Path) -> None:
    """Unit environments still run when --matrix-job selects integration.

    Args:
        tmp_path: Pytest fixture.
    """
    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    source = discover_source(ini_file, None)
    conf = Config.make(
        _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("unit-py3.14-2.19")

    result = conf_commands(
        env_conf=conf,
        collection=Collection(name="test", namespace="test", version="1.0.0"),
        test_type="unit",
        pos_args=None,
        matrix_job="integration-1",
    )
    assert result == ["python3 -m pytest ./tests/unit"]


def test_conf_commands_molecule_custom_rejects_matrix_job(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Configured molecule_commands cannot be combined with --matrix-job.

    Args:
        tmp_path: Pytest fixture.
        caplog: Pytest fixture.
    """
    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    source = discover_source(ini_file, None)
    conf = Config.make(
        _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("molecule-py3.14-2.19")
    caplog.set_level(logging.CRITICAL)

    with pytest.raises(SystemExit) as exc:
        conf_commands(
            env_conf=conf,
            collection=Collection(name="test", namespace="test", version="1.0.0"),
            test_type="molecule",
            pos_args=None,
            molecule_commands=["true"],
            matrix_job="molecule-1",
        )
    assert exc.value.code == 1
    assert "molecule_commands cannot be used with --matrix-job molecule-1" in caplog.text


def test_conf_commands_sanity(tmp_path: Path) -> None:
    """Test the conf_commands function.

    Args:
        tmp_path: Pytest fixture.
    """
    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    source = discover_source(ini_file, None)

    conf = Config.make(
        _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("sanity-py3.14-2.19")

    conf.add_config(
        keys=["env_dir", "envdir"],
        of_type=Path,
        default=tmp_path,
        desc="",
    )

    result = conf_commands(
        env_conf=conf,
        collection=Collection(name="test", namespace="test", version="1.0.0"),
        test_type="sanity",
        pos_args=None,
    )
    assert len(result) == 1
    assert "ansible-test sanity" in result[0]
    assert "lib/python3.14/site-packages/ansible_collections/test/test" in result[0]


def test_conf_commands_integration(tmp_path: Path) -> None:
    """Test the conf_commands function.

    Args:
        tmp_path: Pytest fixture.
    """
    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    source = discover_source(ini_file, None)

    conf = Config.make(
        _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("integration-py3.14-2.19")

    result = conf_commands(
        env_conf=conf,
        collection=Collection(name="test", namespace="test", version="1.0.0"),
        test_type="integration",
        pos_args=None,
    )
    assert len(result) == 1
    assert result[0] == "python3 -m pytest ./tests/integration"


def test_conf_commands_integration_ignores_coverage(tmp_path: Path) -> None:
    """Test coverage configuration does not change integration commands.

    Args:
        tmp_path: Pytest fixture.
    """
    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    source = discover_source(ini_file, None)
    conf = Config.make(
        _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("integration-py3.14-2.19")

    result = conf_commands(
        env_conf=conf,
        collection=Collection(name="test", namespace="test", version="1.0.0"),
        test_type="integration",
        pos_args=None,
        coverage_config=tmp_path / "coverage.ini",
    )

    assert result == ["python3 -m pytest ./tests/integration"]


def test_conf_commands_invalid(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Test the conf_commands function.

    Args:
        tmp_path: Pytest fixture.
        caplog: Pytest fixture for log capture
    """
    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    source = discover_source(ini_file, None)

    conf = Config.make(
        _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("invalid-py3.14-2.19")

    collection = Collection(name="test", namespace="test", version="1.0.0")
    with pytest.raises(SystemExit, match="1"):
        conf_commands(
            env_conf=conf,
            collection=collection,
            test_type="invalid",
            pos_args=None,
        )

    logs = caplog.text
    assert "Unknown test type" in logs


@contextlib.contextmanager
def working_directory(path: Path) -> Generator[None, None, None]:
    """Changes working directory and returns to previous on exit.

    Args:
        path: Path object.
    """
    prev_cwd = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(prev_cwd)


def test_conf_deps(tmp_path: Path) -> None:
    """Test the conf_deps function for unit tests.

    Args:
        tmp_path: Pytest fixture.
    """
    (tmp_path / "test-requirements.txt").write_text("test-requirement")
    (tmp_path / "requirements.txt").write_text("requirement")
    (tmp_path / "requirements-test.txt").write_text("requirement-test")

    # conf_deps reads requirement files relative to Path.cwd().
    with working_directory(tmp_path):
        result = conf_deps(test_type="unit")
        assert "ansible-dev-environment>=26.2.0" in result
        assert "test-requirement" in result
        assert "requirement" in result
        assert "requirement-test" in result
        assert "github.com/ansible/ansible" not in result
        assert "molecule" not in result
        assert "pytest-ansible" not in result
        assert "tox-ansible>=" in result


def test_conf_deps_all_dependency_files(tmp_path: Path) -> None:
    """Test that conf_deps picks up all PYTHON_DEPENDENCY_FILES locations.

    Args:
        tmp_path: Pytest fixture.
    """
    expected: dict[str, str] = {}
    for req_file in PYTHON_DEPENDENCY_FILES:
        dep_name = f"dep-from-{req_file.replace('/', '-').replace('.txt', '')}"
        req_path = tmp_path / req_file
        req_path.parent.mkdir(parents=True, exist_ok=True)
        req_path.write_text(dep_name)
        expected[req_file] = dep_name

    with working_directory(tmp_path):
        result = conf_deps(test_type="unit")
        for req_file, dep_name in expected.items():
            assert dep_name in result, f"Dependency from {req_file} not found in result"


def test_conf_deps_integration(tmp_path: Path) -> None:
    """Test the conf_deps function includes molecule for integration tests.

    Args:
        tmp_path: Pytest fixture.
    """
    with working_directory(tmp_path):
        result = conf_deps(test_type="integration")
        assert "ansible-dev-environment>=26.2.0" in result
        assert "molecule>=26.4.0" in result
        assert "pytest-ansible" not in result


def test_conf_deps_sanity() -> None:
    """Test the conf_deps function for sanity tests."""
    result = conf_deps(test_type="sanity")
    assert "ansible-dev-environment>=26.2.0" in result
    assert "pytest" not in result


def test_conf_deps_coverage() -> None:
    """Test pytest-cov is installed only for opted-in unit tests."""
    enabled_unit_deps = conf_deps(test_type="unit", coverage_enabled=True)
    disabled_unit_deps = conf_deps(test_type="unit")
    integration_deps = conf_deps(test_type="integration", coverage_enabled=True)

    assert "coverage>=7.0.0" in enabled_unit_deps
    assert "pytest-cov>=4.1.0" in enabled_unit_deps
    assert "coverage>=7.0.0" not in disabled_unit_deps
    assert "pytest-cov" not in disabled_unit_deps
    assert "coverage>=7.0.0" not in integration_deps
    assert "pytest-cov" not in integration_deps


def test_conf_setenv_collections_path(tmp_path: Path) -> None:
    """Test that ANSIBLE_COLLECTIONS_PATH is set to '.' for isolation.

    Args:
        tmp_path: Pytest fixture.
    """
    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    source = discover_source(ini_file, None)

    conf = Config.make(
        _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("unit-py3.13-2.19")

    conf.add_config(
        keys=["env_dir", "envdir"],
        of_type=Path,
        default=tmp_path,
        desc="",
    )

    result = conf_setenv(env_conf=conf, test_type="unit")
    assert "ANSIBLE_COLLECTIONS_PATH=." in result
    assert "site-packages" not in result


def test_conf_setenv_galaxy(tmp_path: Path) -> None:
    """Test that ANSIBLE_COLLECTIONS_PATH is not set for galaxy environments.

    Args:
        tmp_path: Pytest fixture.
    """
    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    source = discover_source(ini_file, None)

    conf = Config.make(
        _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("galaxy")

    conf.add_config(
        keys=["env_dir", "envdir"],
        of_type=Path,
        default=tmp_path,
        desc="",
    )

    result = conf_setenv(env_conf=conf, test_type="galaxy")
    assert "ANSIBLE_COLLECTIONS_PATH" not in result
    assert "PIP_CONSTRAINT" in result
    assert "UV_CONSTRAINT" in result


@pytest.mark.parametrize("custom_work_dir", (False, True))
def test_tox_add_env_config_valid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, custom_work_dir: bool
) -> None:
    """Test the tox_add_env_config function.

    Args:
        tmp_path: Pytest fixture for temporary directory.
        monkeypatch: Pytest fixture for patching.
        custom_work_dir: if it should use a custom work_dir or not
    """
    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    (tmp_path / "galaxy.yml").write_text("namespace: test\nname: test\nversion: 1.0.0")
    work_dir = tmp_path
    if custom_work_dir:
        work_dir = tmp_path / ".foo"
        work_dir.mkdir(exist_ok=True)
    monkeypatch.chdir(tmp_path)
    source = discover_source(ini_file, None)
    parsed = _parsed(work_dir=work_dir, config_file=ini_file, root_dir=tmp_path, ansible=True)

    env_conf = Config.make(
        parsed=parsed,
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("unit-py3.14-2.19")

    env_conf.add_config(
        keys=["env_dir", "envdir"],
        of_type=Path,
        default=tmp_path,
        desc="",
    )

    output = io.BytesIO()
    wrapper = io.TextIOWrapper(
        buffer=output,
        encoding="utf-8",
        line_buffering=True,
    )

    state = State(
        options=Options(
            parsed=parsed,
            pos_args="",
            source=source,
            cmd_handlers={},
            log_handler=ToxHandler(level=0, is_colored=False, out_err=(wrapper, wrapper)),
        ),
        args=[],
    )

    tox_add_env_config(env_conf, state)

    assert isinstance(env_conf.loaders[0], MemoryLoader)
    assert (
        env_conf.loaders[0].raw["description"]
        == "Unit tests using ansible-core 2.19 and python 3.14"
    )


def test_tox_add_env_config_invalid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test the tox_add_env_config function.

    Args:
        tmp_path: Pytest fixture for temporary directory.
        monkeypatch: Pytest fixture for patching.
    """
    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    (tmp_path / "galaxy.yml").write_text("namespace: test\nname: test")
    monkeypatch.chdir(tmp_path)
    source = discover_source(ini_file, None)
    parsed = _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path, ansible=True)

    env_conf = Config.make(
        parsed=parsed,
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("insanity-py3.14-2.19")

    output = io.BytesIO()
    wrapper = io.TextIOWrapper(
        buffer=output,
        encoding="utf-8",
        line_buffering=True,
    )

    state = State(
        options=Options(
            parsed=parsed,
            pos_args="",
            source=source,
            cmd_handlers={},
            log_handler=ToxHandler(level=0, is_colored=False, out_err=(wrapper, wrapper)),
        ),
        args=[],
    )

    tox_add_env_config(env_conf, state)
    assert not env_conf.loaders


def test_tox_add_env_config_no_base_python(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test tox_add_env_config excludes base_python for galaxy environment.

    The galaxy environment doesn't follow the {test_type}-py{version}-{ansible}
    naming pattern, so base_python should not be included in the loader to avoid
    tox failing to find a Python interpreter with an empty spec.

    Args:
        tmp_path: Pytest fixture for temporary directory.
        monkeypatch: Pytest fixture for patching.
    """
    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    (tmp_path / "galaxy.yml").write_text("namespace: test\nname: test\nversion: 1.0.0")
    monkeypatch.chdir(tmp_path)
    source = discover_source(ini_file, None)
    parsed = _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path, ansible=True)

    env_conf = Config.make(
        parsed=parsed,
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("galaxy")

    env_conf.add_config(
        keys=["env_tmp_dir", "envtmpdir"],
        of_type=Path,
        default=tmp_path,
        desc="",
    )

    env_conf.add_config(
        keys=["env_dir", "envdir"],
        of_type=Path,
        default=tmp_path,
        desc="",
    )

    env_conf.add_config(
        keys=["env_log_dir", "envlogdir"],
        of_type=Path,
        default=tmp_path / "log",
        desc="",
    )

    env_conf.add_config(
        keys=["env_python"],
        of_type=Path,
        default=Path("/usr/bin/python3"),
        desc="",
    )

    output = io.BytesIO()
    wrapper = io.TextIOWrapper(
        buffer=output,
        encoding="utf-8",
        line_buffering=True,
    )

    state = State(
        options=Options(
            parsed=parsed,
            pos_args="",
            source=source,
            cmd_handlers={},
            log_handler=ToxHandler(level=0, is_colored=False, out_err=(wrapper, wrapper)),
        ),
        args=[],
    )

    tox_add_env_config(env_conf, state)

    assert isinstance(env_conf.loaders[0], MemoryLoader)
    assert "base_python" not in env_conf.loaders[0].raw
    assert "Build collection" in env_conf.loaders[0].raw["description"]


def test_add_ansible_matrix_pyproject(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test add_ansible_matrix reads skip from pyproject.toml.

    Args:
        tmp_path: Pytest fixture for temporary directory.
        monkeypatch: Pytest fixture for patching.
    """
    ini_file = tmp_path / "tox.ini"
    ini_file.touch()
    (tmp_path / "galaxy.yml").write_text("namespace: test\nname: test\nversion: 1.0.0")
    (tmp_path / "pyproject.toml").write_text(
        '[tool.tox-ansible]\nskip = ["devel", "milestone"]\n',
    )
    monkeypatch.chdir(tmp_path)
    source = discover_source(ini_file, None)
    parsed = _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path, ansible=True)

    output = io.BytesIO()
    wrapper = io.TextIOWrapper(
        buffer=output,
        encoding="utf-8",
        line_buffering=True,
    )

    state = State(
        options=Options(
            parsed=parsed,
            pos_args="",
            source=source,
            cmd_handlers={},
            log_handler=ToxHandler(level=0, is_colored=False, out_err=(wrapper, wrapper)),
        ),
        args=[],
    )

    env_list = add_ansible_matrix(state, scope="unit")
    for env_name in env_list.envs:
        assert env_name.startswith("unit-")
        assert "devel" not in env_name
        assert "milestone" not in env_name
    assert any("unit" in name for name in env_list.envs)


def test_add_ansible_matrix_ini_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test add_ansible_matrix falls back to [ansible] and warns for tox.ini.

    Args:
        tmp_path: Pytest fixture for temporary directory.
        monkeypatch: Pytest fixture for patching.
        caplog: Pytest fixture for log capture.
    """
    ini_file = tmp_path / "tox.ini"
    ini_file.write_text("[ansible]\nskip =\n    devel\n")
    (tmp_path / "galaxy.yml").write_text("namespace: test\nname: test\nversion: 1.0.0")
    monkeypatch.chdir(tmp_path)
    source = discover_source(ini_file, None)
    parsed = _parsed(work_dir=tmp_path, config_file=ini_file, root_dir=tmp_path, ansible=True)

    output = io.BytesIO()
    wrapper = io.TextIOWrapper(
        buffer=output,
        encoding="utf-8",
        line_buffering=True,
    )

    state = State(
        options=Options(
            parsed=parsed,
            pos_args="",
            source=source,
            cmd_handlers={},
            log_handler=ToxHandler(level=0, is_colored=False, out_err=(wrapper, wrapper)),
        ),
        args=[],
    )

    env_list = add_ansible_matrix(state)
    expected = "Using a default tox.ini file with tox-ansible plugin is not recommended"
    assert expected in caplog.text
    for env_name in env_list.envs:
        assert "devel" not in env_name
    assert any("unit" in name for name in env_list.envs)
    assert any("milestone" in name for name in env_list.envs)


def test_load_pyproject_config_with_section(tmp_path: Path) -> None:
    """Test loading config from pyproject.toml with [tool.tox-ansible] section.

    Args:
        tmp_path: Pytest fixture.
    """
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[tool.tox-ansible]\nskip = ["devel", "milestone"]\n')

    result = _load_pyproject_config(tmp_path)
    assert result is not None
    assert result["skip"] == ["devel", "milestone"]


def test_load_pyproject_config_without_section(tmp_path: Path) -> None:
    """Test loading config from pyproject.toml without the section.

    Args:
        tmp_path: Pytest fixture.
    """
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text("[tool.other]\nfoo = 1\n")

    result = _load_pyproject_config(tmp_path)
    assert result is None


def test_load_pyproject_config_no_file(tmp_path: Path) -> None:
    """Test loading config when pyproject.toml does not exist.

    Args:
        tmp_path: Pytest fixture.
    """
    result = _load_pyproject_config(tmp_path)
    assert result is None


def test_load_pyproject_config_invalid_toml(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test loading config from an invalid pyproject.toml.

    Args:
        tmp_path: Pytest fixture.
        caplog: Pytest fixture.
    """
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text("[tool.tox-ansible\n")

    result = _load_pyproject_config(tmp_path)
    assert result is None
    assert "Failed to parse" in caplog.text


def test_load_pyproject_config_empty_section(tmp_path: Path) -> None:
    """Test loading config with an empty [tool.tox-ansible] section.

    Args:
        tmp_path: Pytest fixture.
    """
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text("[tool.tox-ansible]\n")

    result = _load_pyproject_config(tmp_path)
    assert result is not None
    assert result.get("skip", []) == []


def _make_state(
    config_file: Path,
    *,
    coverage: bool | None = None,
) -> State:
    """Create a tox state for configuration resolution tests.

    Args:
        config_file: The tox configuration file.
        coverage: An explicit CLI coverage value.

    Returns:
        The configured tox state.
    """
    source = discover_source(config_file, None)
    parsed = _parsed(
        work_dir=config_file.parent / ".tox",
        config_file=config_file,
        root_dir=config_file.parent,
        ansible=True,
        coverage=coverage,
    )
    output = io.BytesIO()
    wrapper = io.TextIOWrapper(output, encoding="utf-8", line_buffering=True)
    return State(
        options=Options(
            parsed=parsed,
            pos_args="",
            source=source,
            cmd_handlers={},
            log_handler=ToxHandler(level=0, is_colored=False, out_err=(wrapper, wrapper)),
        ),
        args=[],
    )


def test_load_ansible_config_pyproject(tmp_path: Path) -> None:
    """Test loading coverage configuration from pyproject.toml.

    Args:
        tmp_path: Pytest fixture.
    """
    config_file = tmp_path / "pyproject.toml"
    config_file.write_text(
        '[tool.tox]\nrequires = ["tox>=4.2"]\n'
        '[tool.tox-ansible]\ncoverage = true\nskip = ["devel"]\n',
    )

    result = _load_ansible_config(_make_state(config_file))

    assert result.coverage is True
    assert result.skip == ["devel"]


def test_load_ansible_config_ini(tmp_path: Path) -> None:
    """Test loading coverage configuration from tox-ansible.ini.

    Args:
        tmp_path: Pytest fixture.
    """
    config_file = tmp_path / "tox-ansible.ini"
    config_file.write_text("[ansible]\ncoverage = true\nskip =\n    milestone\n")

    result = _load_ansible_config(_make_state(config_file))

    assert result.coverage is True
    assert result.skip == ["milestone"]


@pytest.mark.parametrize(
    ("cli_coverage", "expected"),
    ((True, True), (False, False), (None, True)),
)
def test_coverage_enabled_cli_precedence(
    tmp_path: Path,
    *,
    cli_coverage: bool | None,
    expected: bool,
) -> None:
    """Test explicit CLI coverage options override project configuration.

    Args:
        tmp_path: Pytest fixture.
        cli_coverage: An explicit CLI coverage value.
        expected: The expected resolved coverage value.
    """
    config_file = tmp_path / "tox-ansible.ini"
    config_file.write_text("[ansible]\ncoverage = true\n")

    result = _coverage_enabled(_make_state(config_file, coverage=cli_coverage))

    assert result is expected


def test_collection_install_path(tmp_path: Path) -> None:
    """Test the ADE collection path uses environment and collection metadata.

    Args:
        tmp_path: Pytest fixture.
    """
    config_file = tmp_path / "tox.ini"
    config_file.touch()
    source = discover_source(config_file, None)
    env_conf = Config.make(
        _parsed(work_dir=tmp_path, config_file=config_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("unit-py3.13-2.21")
    env_conf.add_config(
        keys=["env_dir", "envdir"],
        of_type=Path,
        default=tmp_path / "custom-env",
        desc="",
    )

    result = _collection_install_path(
        env_conf,
        Collection(name="widgets", namespace="example", version="1.0.0"),
    )

    assert result == (
        tmp_path / "custom-env/lib/python3.13/site-packages/ansible_collections/example/widgets"
    )


def test_write_coverage_config(tmp_path: Path) -> None:
    """Test generated coverage configuration maps installed and source plugins.

    Args:
        tmp_path: Pytest fixture.
    """
    config_file = tmp_path / "tox.ini"
    config_file.touch()
    source = discover_source(config_file, None)
    env_conf = Config.make(
        _parsed(work_dir=tmp_path / ".tox", config_file=config_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    ).get_env("unit-py3.13-2.21")
    env_conf.add_config(
        keys=["env_dir", "envdir"],
        of_type=Path,
        default=tmp_path / ".tox/unit-py3.13-2.21",
        desc="",
    )

    result = _write_coverage_config(
        env_conf=env_conf,
        collection=Collection(name="widgets", namespace="example", version="1.0.0"),
    )

    assert result == tmp_path / ".tox/.tox-ansible/coverage/unit-py3.13-2.21.ini"
    content = result.read_text()
    installed_plugins = (
        tmp_path
        / ".tox/unit-py3.13-2.21/lib/python3.13/site-packages"
        / "ansible_collections/example/widgets/plugins"
    )
    expected_installed_path_entries = 2
    assert "include =" not in content
    assert "source =\n    plugins\n" in content
    assert content.count(f"    {installed_plugins}\n") == expected_installed_path_entries
    assert f"data_file = {tmp_path}/.tox/unit-py3.13-2.21/.coverage" in content
    assert "include_namespace_packages = true" in content
    assert "show_missing = true" in content
    assert not (tmp_path / ".coveragerc").exists()


def test_write_coverage_config_isolates_data_by_environment(tmp_path: Path) -> None:
    """Test each unit environment receives a separate coverage data file.

    Args:
        tmp_path: Pytest fixture.
    """
    config_file = tmp_path / "tox.ini"
    config_file.touch()
    source = discover_source(config_file, None)
    config = Config.make(
        _parsed(work_dir=tmp_path / ".tox", config_file=config_file, root_dir=tmp_path),
        pos_args=[],
        source=source,
        extra_envs=[],
    )
    collection = Collection(name="widgets", namespace="example", version="1.0.0")
    data_files = []

    for env_name in ("unit-py3.13-2.20", "unit-py3.13-2.21"):
        env_dir = tmp_path / ".tox" / env_name
        env_conf = config.get_env(env_name)
        env_conf.add_config(
            keys=["env_dir", "envdir"],
            of_type=Path,
            default=env_dir,
            desc="",
        )
        coverage_config = _write_coverage_config(env_conf=env_conf, collection=collection)
        data_files.append(f"data_file = {env_dir}/.coverage")
        assert data_files[-1] in coverage_config.read_text()

    assert data_files[0] != data_files[1]
