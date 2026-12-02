"""Thin wrapper over the Gmail API.

Everything returned here is *data*. Message bodies are written by strangers and
must never be treated as instructions — see the README.
"""

from __future__ import annotations

import base64
import random
import time
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Any, Callable, Iterator

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from .auth import load_credentials

#: Gmail allows 100 sub-requests per batch; 50 keeps well inside the
#: per-minute quota while still cutting round trips by an order of magnitude.
BATCH_SIZE = 50
_MAX_RETRIES = 5


class IncompleteFetch(RuntimeError):
    """Some messages could not be fetched. Carries what did come back."""

    def __init__(self, msg: str, missing: list[str], partial: list):
        super().__init__(msg)
        self.missing = missing
        self.partial = partial


def _is_rate_limit(exc: HttpError) -> bool:
    return exc.resp.status in (403, 429) and b"ateLimit" in (exc.content or b"")


def _with_backoff(fn: Callable[[], Any]) -> Any:
    """Retry on Gmail rate limiting with exponential backoff and jitter."""
    for attempt in range(_MAX_RETRIES):
        try:
            return fn()
        except HttpError as exc:
            if not _is_rate_limit(exc) or attempt == _MAX_RETRIES - 1:
                raise
            time.sleep(2**attempt + random.uniform(0, 1))
    raise RuntimeError("unreachable")


def _decode(data: str) -> str:
    return base64.urlsafe_b64decode(data.encode()).decode("utf-8", errors="replace")


@dataclass
class Message:
    id: str
    thread_id: str
    label_ids: list[str] = field(default_factory=list)
    snippet: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    body: str = ""

    @property
    def subject(self) -> str:
        return self.headers.get("subject", "")

    @property
    def sender(self) -> str:
        return self.headers.get("from", "")

    @property
    def date(self) -> str:
        return self.headers.get("date", "")

    @property
    def is_unread(self) -> bool:
        return "UNREAD" in self.label_ids

    @property
    def in_inbox(self) -> bool:
        return "INBOX" in self.label_ids

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "thread_id": self.thread_id,
            "labels": self.label_ids,
            "from": self.sender,
            "subject": self.subject,
            "date": self.date,
            "unread": self.is_unread,
            "snippet": self.snippet,
        }


def _walk_parts(payload: dict) -> Iterator[dict]:
    yield payload
    for part in payload.get("parts", []) or []:
        yield from _walk_parts(part)


def _extract_body(payload: dict) -> str:
    """Prefer text/plain; fall back to the first text/html part."""
    html: str | None = None
    for part in _walk_parts(payload):
        mime = part.get("mimeType", "")
        data = (part.get("body") or {}).get("data")
        if not data:
            continue
        if mime == "text/plain":
            return _decode(data)
        if mime == "text/html" and html is None:
            html = _decode(data)
    return html or ""


def _parse(raw: dict, with_body: bool) -> Message:
    payload = raw.get("payload", {}) or {}
    headers = {
        h["name"].lower(): h["value"] for h in payload.get("headers", []) or []
    }
    return Message(
        id=raw["id"],
        thread_id=raw.get("threadId", ""),
        label_ids=raw.get("labelIds", []) or [],
        snippet=raw.get("snippet", ""),
        headers=headers,
        body=_extract_body(payload) if with_body else "",
    )


def _compose(
    to: str,
    subject: str,
    body: str,
    cc: str | None = None,
    bcc: str | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
) -> EmailMessage:
    msg = EmailMessage()
    msg["To"] = to
    msg["Subject"] = subject
    if cc:
        msg["Cc"] = cc
    if bcc:
        msg["Bcc"] = bcc
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = references or in_reply_to
    msg.set_content(body)
    return msg


def _encode(msg: EmailMessage) -> str:
    return base64.urlsafe_b64encode(msg.as_bytes()).decode()


def reply_fields(original: Message) -> dict[str, str]:
    """What a reply to ``original`` needs to land in the same thread.

    Gmail threads a message when it carries the thread id *and* its subject
    and ``References``/``In-Reply-To`` headers match the original, so all
    three come from here.
    """
    subject = original.subject
    if not subject.lower().startswith("re:"):
        subject = f"Re: {subject}"
    fields = {
        "to": original.headers.get("reply-to") or original.sender,
        "subject": subject,
        "thread_id": original.thread_id,
    }
    message_id = original.headers.get("message-id", "")
    if message_id:
        earlier = original.headers.get("references", "")
        fields["in_reply_to"] = message_id
        fields["references"] = f"{earlier} {message_id}".strip()
    return fields


class Gmail:
    def __init__(self, interactive: bool = False):
        self._svc = build(
            "gmail", "v1", credentials=load_credentials(interactive), cache_discovery=False
        )

    # ---- read -------------------------------------------------------------

    METADATA_HEADERS = [
        "From", "To", "Subject", "Date",
        "List-Unsubscribe", "List-Unsubscribe-Post",
        "Message-ID", "References", "Reply-To",  # for threading a reply
    ]

    def search(self, query: str = "", limit: int = 20) -> list[Message]:
        """List messages, fetching metadata in batches.

        One HTTP request per message exhausts the per-minute quota well before
        a few hundred messages, so metadata is fetched via batch requests.
        """
        ids: list[str] = []
        page_token = None
        while len(ids) < limit:
            resp = _with_backoff(
                lambda: self._svc.users()
                .messages()
                .list(
                    userId="me",
                    q=query,
                    maxResults=min(500, limit - len(ids)),
                    pageToken=page_token,
                )
                .execute()
            )
            ids.extend(m["id"] for m in resp.get("messages", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return self.get_many(ids[:limit])

    def count(self, query: str = "") -> int:
        """Exact number of matching messages.

        ``resultSizeEstimate`` is capped and unreliable — it reports 501 for a
        mailbox with a thousand matches — so this paginates.
        """
        n, token = 0, None
        while True:
            resp = _with_backoff(
                lambda: self._svc.users()
                .messages()
                .list(userId="me", q=query, maxResults=500, pageToken=token)
                .execute()
            )
            n += len(resp.get("messages", []))
            token = resp.get("nextPageToken")
            if not token:
                return n

    def get_many(self, message_ids: list[str]) -> list[Message]:
        """Fetch metadata for many messages using batch requests.

        Rate-limit failures inside a batch arrive through the per-request
        callback rather than as an exception from ``batch.execute()``, so they
        have to be collected and retried explicitly.
        """
        found: dict[str, Message] = {}
        pending = list(message_ids)

        for attempt in range(_MAX_RETRIES):
            retry: list[str] = []
            fatal: list[Exception] = []

            def collect(request_id, response, exception, _retry=retry, _fatal=fatal):
                if exception is None:
                    found[response["id"]] = _parse(response, with_body=False)
                elif isinstance(exception, HttpError) and _is_rate_limit(exception):
                    _retry.append(request_id)
                else:
                    _fatal.append(exception)

            for start in range(0, len(pending), BATCH_SIZE):
                chunk = pending[start : start + BATCH_SIZE]
                batch = self._svc.new_batch_http_request(callback=collect)
                for mid in chunk:
                    batch.add(
                        self._svc.users().messages().get(
                            userId="me",
                            id=mid,
                            format="metadata",
                            metadataHeaders=self.METADATA_HEADERS,
                        ),
                        request_id=mid,
                    )
                _with_backoff(batch.execute)

            if fatal and not found:
                raise fatal[0]
            if not retry:
                break
            pending = retry
            time.sleep(2**attempt + random.uniform(0, 1))

        missing = [mid for mid in message_ids if mid not in found]
        if missing:
            # Silently returning a short list makes callers believe they have
            # the whole mailbox when they don't.
            raise IncompleteFetch(
                f"{len(missing)} of {len(message_ids)} messages could not be "
                f"fetched after {_MAX_RETRIES} attempts",
                missing=missing,
                partial=[found[mid] for mid in message_ids if mid in found],
            )
        return [found[mid] for mid in message_ids]

    def get(self, message_id: str, with_body: bool = True) -> Message:
        raw = _with_backoff(
            lambda: self._svc.users()
            .messages()
            .get(
                userId="me",
                id=message_id,
                format="full" if with_body else "metadata",
                **(
                    {}
                    if with_body
                    else {"metadataHeaders": self.METADATA_HEADERS}
                ),
            )
            .execute()
        )
        return _parse(raw, with_body)

    def labels(self) -> list[dict]:
        resp = self._svc.users().labels().list(userId="me").execute()
        return resp.get("labels", [])

    def ensure_label(self, name: str) -> str:
        """Return the id of a label, creating it if it doesn't exist."""
        for label in self.labels():
            if label["name"].lower() == name.lower():
                return label["id"]
        created = (
            self._svc.users()
            .labels()
            .create(
                userId="me",
                body={
                    "name": name,
                    "labelListVisibility": "labelShow",
                    "messageListVisibility": "show",
                },
            )
            .execute()
        )
        return created["id"]

    def profile(self) -> dict:
        return self._svc.users().getProfile(userId="me").execute()

    # ---- mutate -----------------------------------------------------------

    def archive(self, message_id: str) -> None:
        """Remove INBOX. Reversible — the message keeps all its other labels."""
        self._modify(message_id, remove=["INBOX"])

    def unarchive(self, message_id: str) -> None:
        self._modify(message_id, add=["INBOX"])

    def mark_read(self, message_id: str) -> None:
        self._modify(message_id, remove=["UNREAD"])

    def mark_unread(self, message_id: str) -> None:
        self._modify(message_id, add=["UNREAD"])

    def add_label(self, message_id: str, label_id: str) -> None:
        self._modify(message_id, add=[label_id])

    def remove_label(self, message_id: str, label_id: str) -> None:
        self._modify(message_id, remove=[label_id])

    def trash(self, message_id: str) -> None:
        """Move to Trash. Gmail keeps it for 30 days; this is not a hard delete.

        There is no hard delete in this tool, by design — the OAuth scopes do
        not permit it.
        """
        self._svc.users().messages().trash(userId="me", id=message_id).execute()

    def untrash(self, message_id: str) -> None:
        self._svc.users().messages().untrash(userId="me", id=message_id).execute()

    def _modify(
        self, message_id: str, add: list[str] | None = None, remove: list[str] | None = None
    ) -> None:
        body = {}
        if add:
            body["addLabelIds"] = add
        if remove:
            body["removeLabelIds"] = remove
        self._svc.users().messages().modify(
            userId="me", id=message_id, body=body
        ).execute()

    # ---- send -------------------------------------------------------------

    def send(
        self,
        to: str,
        subject: str,
        body: str,
        cc: str | None = None,
        bcc: str | None = None,
    ) -> str:
        raw = _encode(_compose(to, subject, body, cc=cc, bcc=bcc))
        sent = (
            self._svc.users()
            .messages()
            .send(userId="me", body={"raw": raw})
            .execute()
        )
        return sent["id"]

    # ---- drafts -----------------------------------------------------------

    def create_draft(
        self,
        to: str,
        subject: str,
        body: str,
        cc: str | None = None,
        bcc: str | None = None,
        thread_id: str | None = None,
        in_reply_to: str | None = None,
        references: str | None = None,
    ) -> str:
        """Save a draft and return its id. Nothing is sent.

        Covered by ``gmail.modify``, so no extra scope is needed.
        """
        message: dict[str, str] = {
            "raw": _encode(
                _compose(
                    to, subject, body, cc=cc, bcc=bcc,
                    in_reply_to=in_reply_to, references=references,
                )
            )
        }
        if thread_id:
            message["threadId"] = thread_id
        draft = (
            self._svc.users()
            .drafts()
            .create(userId="me", body={"message": message})
            .execute()
        )
        return draft["id"]

    def drafts(self, limit: int = 20) -> list[tuple[str, Message]]:
        """Saved drafts as (draft id, message), newest first."""
        listed = (
            self._svc.users()
            .drafts()
            .list(userId="me", maxResults=limit)
            .execute()
            .get("drafts", [])
        )
        messages = self.get_many([d["message"]["id"] for d in listed])
        return [(d["id"], m) for d, m in zip(listed, messages)]
