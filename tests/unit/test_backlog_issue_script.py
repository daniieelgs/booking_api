"""Tests de .claude/skills/backlog/scripts/issue.py: no debe duplicar issues ni abortar si el tablero ya la tiene."""
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / '.claude' / 'skills' / 'backlog' / 'scripts' / 'issue.py'


@pytest.fixture
def issue_script():
    spec = importlib.util.spec_from_file_location('backlog_issue_script', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _completed(returncode=0, stderr=''):
    return subprocess.CompletedProcess([], returncode, stdout='', stderr=stderr)


def test_add_to_project_ignores_already_exists(issue_script, monkeypatch):
    monkeypatch.setattr(issue_script.subprocess, 'run',
                        lambda *a, **k: _completed(1, 'GraphQL: Content already exists in this project'))
    assert issue_script.add_to_project('https://github.com/x/y/issues/1') is None


def test_add_to_project_fails_loudly_on_other_errors(issue_script, monkeypatch):
    monkeypatch.setattr(issue_script.subprocess, 'run', lambda *a, **k: _completed(1, 'boom'))
    with pytest.raises(SystemExit) as exc:
        issue_script.add_to_project('https://github.com/x/y/issues/1')
    assert 'NO reintentes' in str(exc.value)


def test_find_duplicate_matches_exact_title_case_insensitive(issue_script, monkeypatch):
    found = [{'number': 7, 'title': 'feat: Add sweep', 'state': 'CLOSED'},
             {'number': 8, 'title': 'feat: add sweep extra', 'state': 'OPEN'}]
    monkeypatch.setattr(issue_script, 'gh', lambda *a: json.dumps(found))
    assert issue_script.find_duplicate('feat: add sweep') == (7, 'CLOSED')
    assert issue_script.find_duplicate('feat: other') is None
