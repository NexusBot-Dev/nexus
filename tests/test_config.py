"""config.Settings: Secrets und Umgebungswerte erst bei settings() lesen, alle Probleme auf einmal melden."""
import ast
import dataclasses
import os
import subprocess
import sys

import pytest

import config
from tests.conftest import ROOT


@pytest.fixture
def environment(tmp_path, monkeypatch):
    """Vollständige, eigene Umgebung: jede Secret-Datei mit eigenem Wert, jede Variable gesetzt."""
    for name, (env_var, _) in {**config.SECRET_FILES, **config.OPTIONAL_SECRET_FILES}.items():
        path = tmp_path / name
        path.write_text(f"  {name}-wert\n")
        monkeypatch.setenv(env_var, str(path))
    for number, (name, (env_var, typ)) in enumerate(config.ENV_VARS.items(), start=1):
        monkeypatch.setenv(env_var, str(number) if typ is int else f"{name}-wert")
    previous = config._current
    config.use_settings(None)
    yield tmp_path
    config.use_settings(previous)


def test_tables_cover_every_field_exactly_once():
    tables = [config.SECRET_FILES, config.OPTIONAL_SECRET_FILES, config.ENV_VARS]
    names = [name for table in tables for name in table]
    assert len(names) == len(set(names))
    assert set(names) == {f.name for f in dataclasses.fields(config.Settings)}


def test_import_reads_nothing():
    """Ohne Secrets und Umgebungsvariablen lässt sich config importieren — erst settings() bricht ab."""
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(ROOT)}
    code = ("import config\n"
            "try:\n    config.settings()\nexcept RuntimeError as e:\n    print('ABBRUCH', str(e).count('\\n'))\n")
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    expected = len(config.SECRET_FILES) + len(config.ENV_VARS)   # eine Zeile je Problem
    assert result.stdout.strip() == f"ABBRUCH {expected}"


def test_loads_all_values_stripped_and_typed(environment):
    s = config.settings()
    assert s.discord_token == "discord_token-wert"
    assert s.youtube_webhook_secret == "youtube_webhook_secret-wert"
    assert (s.premium_sku_id, s.db_port) == (1, 6) and isinstance(s.owner_id, int)
    assert s.db_host == "db_host-wert"


def test_reports_every_problem_at_once(environment, monkeypatch):
    os.remove(os.environ["DISCORD_TOKEN_FILE"])
    os.remove(os.environ["NEXUS_DB_PASSWORD_FILE"])
    monkeypatch.delenv("OWNER_ID")
    monkeypatch.setenv("DB_PORT", "dreitausend")
    with pytest.raises(RuntimeError) as error:
        config.Settings.from_environment()
    message = str(error.value)
    for part in ("discord_token", "db_password", "Umgebungsvariable fehlt: OWNER_ID", "DB_PORT ist keine Zahl"):
        assert part in message
    assert message.count("\n") == 4


def test_optional_secrets_are_empty_without_file(environment):
    os.remove(os.environ["YOUTUBE_WEBHOOK_SECRET_FILE"])
    os.remove(os.environ["TOPGG_WEBHOOK_SECRET_FILE"])
    s = config.Settings.from_environment()
    assert (s.youtube_webhook_secret, s.topgg_webhook_secret) == ("", "")


def test_secrets_never_show_in_repr(environment):
    text = repr(config.settings())
    secret_fields = {*config.SECRET_FILES, *config.OPTIONAL_SECRET_FILES}
    assert not any(f"{name}-wert" in text for name in secret_fields)
    assert "db_host-wert" in text                                     # Nicht-Geheimes bleibt sichtbar


def test_settings_is_loaded_once_and_can_be_replaced(environment):
    first = config.settings()
    assert config.settings() is first
    fixed = dataclasses.replace(first, dev_guild_id=42)
    config.use_settings(fixed)
    assert config.settings() is fixed
    config.use_settings(None)
    assert config.settings() is not fixed and config.settings().dev_guild_id == first.dev_guild_id


def test_old_names_are_gone(environment):
    with pytest.raises(AttributeError):
        getattr(config, "DISCORD_TOKEN")                        # per getattr: der Wächter unten soll hier nicht anschlagen
    with pytest.raises(ImportError):
        exec("from config import OWNER_ID", {})                 # als String: dito
    assert config.NEXUS_FOOTER and config.APPLICATION_ID                # Konstanten unverändert


LEGACY_NAMES = {f.name.upper() for f in dataclasses.fields(config.Settings)}


def legacy_uses(tree: ast.AST) -> list[tuple[int, str]]:
    """`from config import DISCORD_TOKEN` oder `config.DISCORD_TOKEN` — beides gibt es nicht mehr."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "config":
            found += [(node.lineno, a.name) for a in node.names if a.name in LEGACY_NAMES]
        elif (isinstance(node, ast.Attribute) and node.attr in LEGACY_NAMES
              and isinstance(node.value, ast.Name) and node.value.id == "config"):
            found.append((node.lineno, node.attr))
    return found


def test_guard_finds_old_names():
    code = "from config import OWNER_ID, settings\nimport config\nconfig.DB_PORT\nconfig.NEXUS_FOOTER\nx.DB_PORT\n"
    assert legacy_uses(ast.parse(code)) == [(1, "OWNER_ID"), (3, "DB_PORT")]


def test_no_code_uses_the_old_names():
    found = []
    for path in sorted(ROOT.rglob("*.py")):
        if any(part.startswith(".") or part in {"venv", "node_modules", "__pycache__"} for part in path.relative_to(ROOT).parts):
            continue
        found += [f"{path.relative_to(ROOT)}:{line} {name}" for line, name in legacy_uses(ast.parse(path.read_text(), str(path)))]
    assert found == [], "Alte config-Namen — settings().<feld> verwenden:\n" + "\n".join(found)
