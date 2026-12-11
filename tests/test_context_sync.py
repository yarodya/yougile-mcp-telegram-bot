import subprocess

import pytest

from yougile_bot.context_sync import publish


def test_snapshot_publication_failure_keeps_previous_version(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(["git", "init", str(source)], check=True, capture_output=True)
    entry = source / ".claude/skills/task-writing/SKILL.md"
    entry.parent.mkdir(parents=True)
    entry.write_text("[rules](../../../docs/rules.md)")
    (source / "docs").mkdir()
    (source / "docs/rules.md").write_text("Original rules")

    def commit():
        subprocess.run(["git", "-C", str(source), "add", "."], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(source),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-m",
                "snapshot",
            ],
            check=True,
            capture_output=True,
        )

    commit()
    destination = tmp_path / "published"
    revision = publish(source, destination, "HEAD", fetch=False)
    assert (destination / "current/docs/rules.md").read_text() == "Original rules"
    assert (destination / "current/REVISION").read_text().startswith(revision)
    entry.write_text("[missing](../../../docs/missing.md)")
    commit()
    with pytest.raises(FileNotFoundError):
        publish(source, destination, "HEAD", fetch=False)
    assert (destination / "current/REVISION").read_text().startswith(revision)
