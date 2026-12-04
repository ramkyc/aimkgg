"""Perplexity Space → scope mapping, including the git-ignored local override."""

import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

import import_transcripts as it

BASE = """
perplexity_space_scopes:
  default_scope: "global:work"
  spaces:
    "Public": "project:public"
    "Moved": "global:work"
"""


@pytest.fixture
def paths(tmp_path, monkeypatch):
    base, local = tmp_path / "scopes.yaml", tmp_path / "scopes.local.yaml"
    base.write_text(BASE)
    monkeypatch.setattr(it, "_SCOPES_YAML", base)
    monkeypatch.setattr(it, "_SCOPES_LOCAL_YAML", local)
    return base, local


def test_without_local_file(paths):
    assert it.load_space_scope_map() == (
        {"Public": "project:public", "Moved": "global:work"}, "global:work")


def test_local_entries_add_and_override(paths):
    paths[1].write_text(
        'perplexity_space_scopes:\n  spaces:\n'
        '    "Moved": "global:personal"\n    "Private": "project:private"\n')
    assert it.load_space_scope_map() == (
        {"Public": "project:public", "Moved": "global:personal",
         "Private": "project:private"}, "global:work")


def test_broken_local_file_raises(paths):
    paths[1].write_text("perplexity_space_scopes: [unclosed")
    with pytest.raises(yaml.YAMLError):
        it.load_space_scope_map()
