"""Bots in --dm, and `draft --attach`: the draft stores the files, `send` uploads then posts."""

import json
from pathlib import Path

import pytest

from miseenplace.chat import Target
from miseenplace.consent import ConsentError, pending_drafts
from miseenplace.model import MiseError
from miseenplace.sources.base import SourceError
from miseenplace.sources.zulip import Credentials, ZulipSource
from tests.http_server import Seen, serve

ME = "me@example.com"


def member(id_: int, name: str, email: str, bot: bool = False) -> dict[str, object]:
    return {
        "user_id": id_, "full_name": name, "email": email, "delivery_email": None,
        "is_active": True, "is_bot": bot,
    }  # fmt: skip


MEMBERS = [
    member(1, "Me", ME),
    member(2, "Manasa Rao", "manasa@example.com"),
    member(3, "Master Agent", "master-agent-bot@example.com", bot=True),
    member(4, "Alex", "alex@example.com"),
    member(5, "Alex", "alex-bot@example.com", bot=True),
]


def source(tmp_path: Path, base: str) -> ZulipSource:
    return ZulipSource(tmp_path, Credentials(ME, base, "secret-key"))


def scratch(tmp_path: Path, name: str = "report.md", body: bytes = b"hello file\n") -> Path:
    path = tmp_path / name
    path.write_bytes(body)
    return path


def test_a_bot_resolves_by_name_email_and_local_part(tmp_path: Path) -> None:
    with serve(Seen(members=MEMBERS)) as base:
        src = source(tmp_path, base)
        assert src.resolve_users("manasa, Master Agent") == [2, 3]
        assert src.resolve_users("master-agent-bot@example.com") == [3]
        assert src.resolve_users("master-agent-bot") == [3]


def test_a_person_wins_over_a_bot_with_the_same_name(tmp_path: Path) -> None:
    with serve(Seen(members=MEMBERS)) as base:
        assert source(tmp_path, base).resolve_users("alex") == [4]
        assert source(tmp_path, base).resolve_users("alex-bot") == [5]


def test_an_unknown_name_still_fails(tmp_path: Path) -> None:
    with serve(Seen(members=MEMBERS)) as base, pytest.raises(SourceError, match="no match"):
        source(tmp_path, base).resolve_users("nobody")


def test_a_group_dm_with_a_bot_is_drafted_and_sent_to_all_ids(tmp_path: Path) -> None:
    seen = Seen(members=MEMBERS)
    with serve(seen) as base:
        src = source(tmp_path, base)
        d = src.draft(src_target("manasa,Master Agent"), "hi both")
        assert d.target.to == "2,3"
        src.send(d.id)
    assert json.loads(seen.posts[0]["to"][0]) == [2, 3]


def src_target(names: str) -> Target:
    return Target(names)


def test_the_preview_lists_the_attached_file_names(tmp_path: Path) -> None:
    f = scratch(tmp_path)
    with serve(Seen(members=MEMBERS)) as base:
        d = source(tmp_path, base).draft_with_files(src_target("Master Agent"), "x", [str(f)])
    assert d.attachments == [str(f)]
    assert f"attached: report.md ({f})" in d.preview()
    assert "DM: Master Agent" in d.preview()


def test_send_uploads_each_file_then_posts_the_text_with_links(tmp_path: Path) -> None:
    one, two = scratch(tmp_path), scratch(tmp_path, "two.txt", b"second")
    seen = Seen(members=MEMBERS)
    with serve(seen) as base:
        src = source(tmp_path, base)
        d = src.draft_with_files(src_target("Master Agent"), "see files", [str(one), str(two)])
        assert seen.uploads == [] and seen.posts == []  # drafting posts and uploads nothing
        src.send(d.id)
    assert seen.uploads == [("report.md", b"hello file\n"), ("two.txt", b"second")]
    content = seen.posts[0]["content"][0]
    assert content == (
        "see files\n\n[report.md](/user_uploads/1/ab/1/file)\n[two.txt](/user_uploads/1/ab/2/file)"
    )
    assert pending_drafts(tmp_path, "zulip") == []


def test_a_refused_upload_posts_nothing_and_the_draft_stays_sendable(tmp_path: Path) -> None:
    f = scratch(tmp_path)
    seen = Seen(members=MEMBERS, mode="reject")
    with serve(seen) as base:
        src = source(tmp_path, base)
        d = src.draft_with_files(src_target("Master Agent"), "x", [str(f)])
        with pytest.raises(SourceError, match=r"upload of report\.md failed"):
            src.send(d.id)
    assert seen.posts == []
    assert [p.id for p in pending_drafts(tmp_path, "zulip")] == [d.id]


def test_a_file_that_vanished_before_send_posts_nothing(tmp_path: Path) -> None:
    f = scratch(tmp_path)
    seen = Seen(members=MEMBERS)
    with serve(seen) as base:
        src = source(tmp_path, base)
        d = src.draft_with_files(src_target("Master Agent"), "x", [str(f)])
        f.unlink()
        with pytest.raises(SourceError, match=r"upload of report\.md failed"):
            src.send(d.id)
    assert seen.posts == [] and seen.uploads == []
    assert [p.id for p in pending_drafts(tmp_path, "zulip")] == [d.id]


def test_changing_the_file_list_of_a_stored_draft_is_refused(tmp_path: Path) -> None:
    f, other = scratch(tmp_path), scratch(tmp_path, "other.md")
    seen = Seen(members=MEMBERS)
    with serve(seen) as base:
        src = source(tmp_path, base)
        d = src.draft_with_files(src_target("Master Agent"), "x", [str(f)])
        path = tmp_path / "state" / "drafts" / f"{d.id}.json"
        data = json.loads(path.read_text())
        data["attachments"] = [str(other)]
        path.write_text(json.dumps(data))
        with pytest.raises(ConsentError, match="modified"):
            src.send(d.id)
    assert seen.uploads == [] and seen.posts == []


def test_attaching_something_that_is_not_a_file_stores_no_draft(tmp_path: Path) -> None:
    with serve(Seen(members=MEMBERS)) as base, pytest.raises(MiseError, match="not a file"):
        source(tmp_path, base).draft_with_files(src_target("Master Agent"), "x", [str(tmp_path)])
    assert pending_drafts(tmp_path, "zulip") == []


def test_a_draft_without_files_is_unchanged(tmp_path: Path) -> None:
    seen = Seen(members=MEMBERS)
    with serve(seen) as base:
        src = source(tmp_path, base)
        d = src.draft(src_target("Master Agent"), "plain")
        assert "attached:" not in d.preview()
        src.send(d.id)
    assert seen.posts[0]["content"] == ["plain"] and seen.uploads == []
