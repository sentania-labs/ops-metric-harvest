"""The remaining command-line interfaces are launch and offline recipe check."""
from pathlib import Path
import pytest
from ops_metric_harvest.cli import main


def test_offline_recipe_check(capsys):
    example = Path(__file__).resolve().parents[1] / 'examples/sample-recipe.json'
    assert main(['recipe-check', str(example)]) == 0
    assert capsys.readouterr().out == 'Recipe valid\n'


def test_invalid_recipe_reports_failure(tmp_path, capsys):
    path = tmp_path/'bad.json'
    path.write_text('{}')
    assert main(['recipe-check', str(path)]) == 1
    assert 'recipe.schema' in capsys.readouterr().err


@pytest.mark.parametrize('command', ['collect', 'profiles', 'objects', 'metrics', 'connect'])
def test_removed_command_rejected(command):
    with pytest.raises(SystemExit) as exc:
        main([command])
    assert exc.value.code == 2


def test_default_launch(monkeypatch):
    seen = []
    monkeypatch.setattr('ops_metric_harvest.gui.app.run_gui', lambda **kw: seen.append(kw) or 0)
    assert main([]) == 0
    assert seen == [{'theme': 'light', 'screenshot': None}]
