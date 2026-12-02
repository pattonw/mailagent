"""Drafts: a reply must carry what Gmail needs to thread it."""

from mailagent.client import Message, _compose, reply_fields


def _original(**headers):
    return Message(id="m1", thread_id="t1", headers=headers)


def test_reply_goes_to_sender_in_the_same_thread():
    fields = reply_fields(
        _original(**{"from": "Jen <jen@example.com>", "subject": "class exchange",
                     "message-id": "<b@x>", "references": "<a@x>"})
    )
    assert fields == {
        "to": "Jen <jen@example.com>",
        "subject": "Re: class exchange",
        "thread_id": "t1",
        "in_reply_to": "<b@x>",
        "references": "<a@x> <b@x>",
    }


def test_reply_keeps_an_existing_re_prefix_and_honours_reply_to():
    fields = reply_fields(
        _original(**{"from": "list@example.com", "reply-to": "jen@example.com",
                     "subject": "RE: class exchange", "message-id": "<b@x>"})
    )
    assert fields["to"] == "jen@example.com"
    assert fields["subject"] == "RE: class exchange"
    assert fields["references"] == "<b@x>"


def test_reply_without_a_message_id_still_names_the_thread():
    fields = reply_fields(_original(**{"from": "a@example.com", "subject": "Hi"}))
    assert "in_reply_to" not in fields
    assert fields["thread_id"] == "t1"


def test_compose_sets_threading_headers_only_for_replies():
    plain = _compose("a@example.com", "Hi", "body")
    assert plain["In-Reply-To"] is None and plain["References"] is None
    reply = _compose("a@example.com", "Re: Hi", "body",
                     in_reply_to="<b@x>", references="<a@x> <b@x>")
    assert reply["In-Reply-To"] == "<b@x>"
    assert reply["References"] == "<a@x> <b@x>"
