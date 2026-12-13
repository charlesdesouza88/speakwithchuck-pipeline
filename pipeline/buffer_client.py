"""Swappable Buffer client supporting Official GraphQL API, Zapier Webhooks, and Dry-Run.

Guardrails enforced here:
- NEVER schedules/publishes without Chuck's approval: always uses `schedule_draft`
  (falling back to plain `draft` with intended time logged if `schedule_draft` fails).
- Respects Buffer's 10-post free-plan cap per channel.
- Idempotent slot detection across both queued posts and drafts in America/Sao_Paulo.
- Every external call is limited to 2 attempts max via `retry_twice`.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Protocol

import requests

from .config import (
    BUFFER_IG_CHANNEL_ID,
    BUFFER_MAX_QUEUE_PER_CHANNEL,
    BUFFER_ORG_ID,
    BUFFER_TT_CHANNEL_ID,
    CHANNEL_IDS,
    SAO_PAULO_TZ,
    env_str,
    format_slot_iso,
    retry_twice,
)

logger = logging.getLogger(__name__)

BUFFER_GRAPHQL_URL = env_str("BUFFER_GRAPHQL_URL", "https://api.buffer.com")


@dataclass(frozen=True)
class BufferPost:
    """Normalized representation of a queued, drafted, or sent Buffer post."""

    post_id: str
    channel: str  # "instagram" | "tiktok"
    status: str  # "queue" | "draft" | "sent"
    text: str
    scheduled_at_sp: datetime | None = None
    likes: int = 0
    comments: int = 0
    views: int = 0
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DraftReceipt:
    """Result of creating a scheduled (or fallback plain) draft in Buffer."""

    channel: str
    channel_id: str
    slot: str
    scheduled_at: str
    method_used: str  # "schedule_draft" | "draft" | "dry_run"
    post_id: str | None
    payload: dict[str, Any]
    fallback_note: str | None = None


@dataclass(frozen=True)
class SlotAssignment:
    """An empty slot on target_date that needs a reel and the target channels."""

    slot: str  # e.g. "12:00" or "19:00"
    scheduled_at: str  # ISO 8601 with -03:00
    channels: tuple[str, ...]  # e.g. ("instagram",) or ("instagram", "tiktok")


def parse_buffer_timestamp(value: Any) -> datetime | None:
    """Parse Buffer epoch seconds, epoch millis, or ISO 8601 string into America/Sao_Paulo."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:  # milliseconds
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=SAO_PAULO_TZ)
    if isinstance(value, str):
        raw = value.strip()
        if raw.isdigit():
            return parse_buffer_timestamp(int(raw))
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
        if dt.tzinfo is None:
            return dt.replace(tzinfo=SAO_PAULO_TZ)
        return dt.astimezone(SAO_PAULO_TZ)
    return None


def normalize_post(item: dict[str, Any], channel: str, default_status: str) -> BufferPost:
    """Normalize either a Zapier Buffer item or a GraphQL Buffer Post node."""
    post_id = str(item.get("id") or item.get("_id") or "")
    text = str(item.get("text") or "")
    ts = (
        item.get("dueAt")
        or item.get("scheduled_at")
        or item.get("due_at")
        or item.get("sentAt")
        or item.get("sent_at")
    )
    dt_sp = parse_buffer_timestamp(ts)
    stats = item.get("statistics") or item.get("stats") or {}
    likes = int(stats.get("likes") or stats.get("favorites") or 0)
    comments = int(stats.get("comments") or 0)
    views = int(stats.get("views") or stats.get("reach") or stats.get("impressions") or 0)
    raw_status = str(item.get("status") or default_status).lower()
    if raw_status in ("buffer", "scheduled", "queue"):
        status = "queue"
    elif "draft" in raw_status:
        status = "draft"
    elif raw_status == "sent":
        status = "sent"
    else:
        status = default_status
    return BufferPost(
        post_id=post_id,
        channel=channel,
        status=status,
        text=text,
        scheduled_at_sp=dt_sp,
        likes=likes,
        comments=comments,
        views=views,
        raw=item,
    )


def build_zapier_payload(
    *,
    channel: str,
    video_url: str,
    text: str,
    scheduled_at: str,
    method: str = "schedule_draft",
    organization_id: str = BUFFER_ORG_ID,
) -> dict[str, Any]:
    """Build the exact Zapier Buffer 'Add to Queue' payload verified against BufferCLIAPI.

    Only 'schedule_draft' and 'draft' methods are allowed (approval guardrail).
    """
    if method not in ("schedule_draft", "draft"):
        raise ValueError(
            f"Refusing method={method!r}: guardrail requires drafts only ('schedule_draft' or 'draft')."
        )
    if channel not in CHANNEL_IDS:
        raise ValueError(f"Unsupported channel: {channel!r}")
    channel_id = CHANNEL_IDS[channel]

    payload: dict[str, Any] = {
        "organizationId": organization_id,
        "channelId": channel_id,
        "method": method,
        "attachment": "video",
        "video": video_url,
        "text": text,
        "scheduling_type": "direct",
    }
    if method == "schedule_draft":
        payload["scheduled_at"] = scheduled_at
    if channel == "instagram":
        payload["ig_post_type"] = "reels"
        payload["ig_share_to_feed"] = True
    return payload


class BufferBackend(Protocol):
    name: str

    def list_posts(self, channel: str, status: str) -> list[BufferPost]: ...

    def create_draft(
        self,
        *,
        channel: str,
        video_url: str,
        text: str,
        scheduled_at: str,
        method: str,
        local_video_path: Path | None = None,
    ) -> dict[str, Any]: ...


class GraphQLBufferBackend:
    """Official Buffer GraphQL API backend (https://api.buffer.com)."""

    name = "graphql"

    def __init__(
        self,
        api_key: str,
        organization_id: str = BUFFER_ORG_ID,
        endpoint: str = BUFFER_GRAPHQL_URL,
        timeout: int = 30,
    ) -> None:
        self.api_key = api_key
        self.organization_id = organization_id
        self.endpoint = endpoint
        self.timeout = timeout

    def _query(self, query: str, variables: dict[str, Any], label: str) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        def _do() -> dict[str, Any]:
            resp = requests.post(
                self.endpoint,
                json={"query": query, "variables": variables},
                headers=headers,
                timeout=self.timeout,
            )
            resp.raise_for_status()
            data = resp.json()
            if data.get("errors"):
                raise RuntimeError(f"Buffer GraphQL errors: {data['errors']}")
            return data.get("data") or {}

        return retry_twice(_do, label=label)

    def list_posts(self, channel: str, status: str) -> list[BufferPost]:
        channel_id = CHANNEL_IDS[channel]
        status_map = {"queue": "scheduled", "draft": "draft", "sent": "sent"}
        gql_status = status_map[status]
        query = """
        query ListChannelPosts($orgId: OrganizationId!, $channelIds: [ChannelId!], $status: [PostStatus!]) {
          posts(
            first: 50
            input: {
              organizationId: $orgId
              filter: { channelIds: $channelIds, status: $status }
            }
          ) {
            edges {
              node {
                id
                text
                status
                dueAt
                sentAt
                channelId
              }
            }
          }
        }
        """
        data = self._query(
            query,
            {"orgId": self.organization_id, "channelIds": [channel_id], "status": [gql_status]},
            label=f"buffer.graphql.list_{status}.{channel}",
        )
        edges = ((data.get("posts") or {}).get("edges")) or []
        return [normalize_post(edge.get("node") or {}, channel, status) for edge in edges]

    def create_draft(
        self,
        *,
        channel: str,
        video_url: str,
        text: str,
        scheduled_at: str,
        method: str,
        local_video_path: Path | None = None,
    ) -> dict[str, Any]:
        if method not in ("schedule_draft", "draft"):
            raise ValueError(f"Refusing non-draft method: {method!r}")
        channel_id = CHANNEL_IDS[channel]
        mutation = """
        mutation CreateDraftPost($input: CreatePostInput!) {
          createPost(input: $input) {
            ... on PostActionSuccess {
              post {
                id
                status
                dueAt
                text
              }
            }
            ... on MutationError {
              message
            }
          }
        }
        """
        asset_id: str | None = None
        if video_url.startswith("buffer-asset://"):
            asset_id = video_url.removeprefix("buffer-asset://")
        elif local_video_path is not None and local_video_path.is_file():
            from .host import _upload_buffer_tus

            tus_res = _upload_buffer_tus(local_video_path)
            asset_id = tus_res.public_url.removeprefix("buffer-asset://")

        if asset_id:
            assets_payload: Any = [
                {
                    "video": {
                        "id": asset_id,
                        "metadata": {"thumbnailOffset": 50},
                    }
                }
            ]
        else:
            assets_payload = {"videos": [{"url": video_url}]}

        post_input: dict[str, Any] = {
            "channelId": channel_id,
            "text": text,
            "schedulingType": "automatic",
            "saveToDraft": True,
            "assets": assets_payload,
        }
        if method == "schedule_draft":
            post_input["mode"] = "customScheduled"
            post_input["dueAt"] = scheduled_at
        else:
            post_input["mode"] = "addToQueue"

        if channel == "instagram":
            post_input["metadata"] = {
                "instagram": {
                    "type": "reel",
                    "shouldShareToFeed": True,
                }
            }

        data = self._query(
            mutation,
            {"input": post_input},
            label=f"buffer.graphql.create_{method}.{channel}",
        )
        res = data.get("createPost") or {}
        if "message" in res and "post" not in res:
            raise RuntimeError(f"Buffer createPost MutationError: {res['message']}")
        return res.get("post") or res


class ZapierWebhookBufferBackend:
    """Zapier Webhook / Zap wrapper backend for Buffer's Zapier app.

    Env vars:
      - ZAPIER_BUFFER_CREATE_WEBHOOK (required for live writes)
      - ZAPIER_BUFFER_READ_WEBHOOK (optional; accepts ?action=queue|draft|sent&channelId=...)
      - ZAPIER_WEBHOOK_SECRET (optional bearer/header secret)
    """

    name = "zapier_webhook"

    def __init__(
        self,
        create_webhook_url: str,
        read_webhook_url: str | None = None,
        webhook_secret: str | None = None,
        organization_id: str = BUFFER_ORG_ID,
        timeout: int = 30,
    ) -> None:
        self.create_webhook_url = create_webhook_url
        self.read_webhook_url = read_webhook_url
        self.webhook_secret = webhook_secret
        self.organization_id = organization_id
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.webhook_secret:
            headers["X-Webhook-Secret"] = self.webhook_secret
        return headers

    def list_posts(self, channel: str, status: str) -> list[BufferPost]:
        if not self.read_webhook_url:
            logger.info(
                "ZAPIER_BUFFER_READ_WEBHOOK not configured; returning empty %s list for %s.",
                status,
                channel,
            )
            return []
        channel_id = CHANNEL_IDS[channel]

        def _do() -> list[dict[str, Any]]:
            resp = requests.get(
                self.read_webhook_url,
                params={
                    "organizationId": self.organization_id,
                    "channelId": channel_id,
                    "status": status,
                },
                headers=self._headers(),
                timeout=self.timeout,
            )
            resp.raise_for_status()
            body = resp.json()
            if isinstance(body, list):
                return body
            return body.get("results") or body.get("items") or []

        raw_items = retry_twice(_do, label=f"buffer.zapier.list_{status}.{channel}")
        return [normalize_post(it, channel, status) for it in raw_items]

    def create_draft(
        self,
        *,
        channel: str,
        video_url: str,
        text: str,
        scheduled_at: str,
        method: str,
        local_video_path: Path | None = None,
    ) -> dict[str, Any]:
        payload = build_zapier_payload(
            channel=channel,
            video_url=video_url,
            text=text,
            scheduled_at=scheduled_at,
            method=method,
            organization_id=self.organization_id,
        )

        def _do() -> dict[str, Any]:
            resp = requests.post(
                self.create_webhook_url,
                json=payload,
                headers=self._headers(),
                timeout=self.timeout,
            )
            resp.raise_for_status()
            try:
                return resp.json()
            except ValueError:
                return {"status": "accepted", "raw": resp.text}

        return retry_twice(_do, label=f"buffer.zapier.create_{method}.{channel}")


class DryRunBufferBackend:
    """Offline / dry-run backend. Never writes to Buffer.

    Optionally reads a JSON snapshot (`BUFFER_SNAPSHOT_PATH`) with shape:
      {"instagram": {"queue": [...], "draft": [...], "sent": [...]}, "tiktok": {...}}
    """

    name = "dry_run"

    def __init__(self, snapshot_path: Path | None = None) -> None:
        self.snapshot: dict[str, Any] = {}
        if snapshot_path and snapshot_path.is_file():
            self.snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))

    def list_posts(self, channel: str, status: str) -> list[BufferPost]:
        items = ((self.snapshot.get(channel) or {}).get(status)) or []
        return [normalize_post(it, channel, status) for it in items]

    def create_draft(
        self,
        *,
        channel: str,
        video_url: str,
        text: str,
        scheduled_at: str,
        method: str,
        local_video_path: Path | None = None,
    ) -> dict[str, Any]:
        payload = build_zapier_payload(
            channel=channel,
            video_url=video_url,
            text=text,
            scheduled_at=scheduled_at,
            method=method,
        )
        return {"id": f"dryrun_{channel}_{scheduled_at}", "payload": payload}


class BufferClient:
    """High-level Buffer interface with cap enforcement, idempotent slot finding, and draft fallback."""

    def __init__(
        self,
        backend: BufferBackend,
        organization_id: str = BUFFER_ORG_ID,
        max_queue_per_channel: int = BUFFER_MAX_QUEUE_PER_CHANNEL,
    ) -> None:
        self.backend = backend
        self.organization_id = organization_id
        self.max_queue_per_channel = max_queue_per_channel

    @classmethod
    def from_env(cls, *, dry_run: bool = False) -> "BufferClient":
        if dry_run:
            snap_env = os.environ.get("BUFFER_SNAPSHOT_PATH")
            snap_path = Path(snap_env) if snap_env else None
            return cls(DryRunBufferBackend(snapshot_path=snap_path))

        forced = os.environ.get("BUFFER_BACKEND", "").strip().lower()
        api_key = os.environ.get("BUFFER_API_KEY", "").strip()
        zap_create = os.environ.get("ZAPIER_BUFFER_CREATE_WEBHOOK", "").strip()
        zap_read = os.environ.get("ZAPIER_BUFFER_READ_WEBHOOK", "").strip() or None
        zap_secret = os.environ.get("ZAPIER_WEBHOOK_SECRET", "").strip() or None

        if forced == "graphql" or (not forced and api_key):
            if not api_key:
                raise RuntimeError("BUFFER_BACKEND=graphql requires BUFFER_API_KEY.")
            return cls(GraphQLBufferBackend(api_key=api_key, organization_id=BUFFER_ORG_ID))

        if forced == "zapier_webhook" or (not forced and zap_create):
            if not zap_create:
                raise RuntimeError(
                    "BUFFER_BACKEND=zapier_webhook requires ZAPIER_BUFFER_CREATE_WEBHOOK."
                )
            return cls(
                ZapierWebhookBufferBackend(
                    create_webhook_url=zap_create,
                    read_webhook_url=zap_read,
                    webhook_secret=zap_secret,
                    organization_id=BUFFER_ORG_ID,
                )
            )

        raise RuntimeError(
            "No Buffer credentials configured. Set BUFFER_API_KEY (official GraphQL API) "
            "or ZAPIER_BUFFER_CREATE_WEBHOOK (Zapier webhook), or pass --dry-run."
        )

    def list_queue(self, channel: str) -> list[BufferPost]:
        return self.backend.list_posts(channel, "queue")

    def list_drafts(self, channel: str) -> list[BufferPost]:
        return self.backend.list_posts(channel, "draft")

    def list_sent(self, channel: str) -> list[BufferPost]:
        return self.backend.list_posts(channel, "sent")

    def read_channel_state(self) -> dict[str, dict[str, list[BufferPost]]]:
        """Read queue, drafts, and sent posts for both Instagram and TikTok."""
        state: dict[str, dict[str, list[BufferPost]]] = {}
        for ch in ("instagram", "tiktok"):
            state[ch] = {
                "queue": self.list_queue(ch),
                "draft": self.list_drafts(ch),
                "sent": self.list_sent(ch),
            }
        return state

    @staticmethod
    def _has_post_in_slot(
        posts: list[BufferPost],
        target_date: date,
        slot_hhmm: str,
        tolerance_minutes: int = 15,
    ) -> bool:
        target_iso = format_slot_iso(target_date, slot_hhmm)
        target_dt = datetime.fromisoformat(target_iso)
        for post in posts:
            if post.scheduled_at_sp is None:
                continue
            delta_sec = abs((post.scheduled_at_sp - target_dt).total_seconds())
            if delta_sec <= tolerance_minutes * 60:
                return True
        return False

    def find_empty_slots(
        self,
        *,
        target_date: date,
        slots: list[str],
        ig_existing: list[BufferPost],
        tt_existing: list[BufferPost],
        tiktok_slots: set[str] | None = None,
    ) -> list[SlotAssignment]:
        """Return only empty slots for target_date (idempotent check over queue + drafts).

        By default:
        - Instagram gets every slot in `slots` (e.g., 12:00 and 19:00, or all catch-up slots).
        - TikTok gets 19:00 (or the last slot if 19:00 is not present), matching
          'evening reel goes to Instagram and TikTok'.
        """
        if tiktok_slots is None:
            if "19:00" in slots:
                tiktok_slots = {"19:00"}
            else:
                tiktok_slots = {slots[-1]}

        assignments: list[SlotAssignment] = []
        for slot in slots:
            needed: list[str] = []
            if not self._has_post_in_slot(ig_existing, target_date, slot):
                needed.append("instagram")
            if slot in tiktok_slots and not self._has_post_in_slot(tt_existing, target_date, slot):
                needed.append("tiktok")
            if needed:
                assignments.append(
                    SlotAssignment(
                        slot=slot,
                        scheduled_at=format_slot_iso(target_date, slot),
                        channels=tuple(needed),
                    )
                )
        return assignments

    def check_cap(self, channel: str, current_queued_count: int, planned_new: int) -> None:
        """Enforce Buffer's 10-post free-plan queue cap per channel."""
        total = current_queued_count + planned_new
        if total > self.max_queue_per_channel:
            raise RuntimeError(
                f"Buffer cap exceeded for {channel}: {current_queued_count} already queued + "
                f"{planned_new} planned > max {self.max_queue_per_channel}."
            )

    def create_scheduled_draft(
        self,
        *,
        channel: str,
        slot: str,
        video_url: str,
        text: str,
        scheduled_at: str,
        dry_run: bool = False,
        local_video_path: Path | None = None,
    ) -> DraftReceipt:
        """Create a scheduled draft ('schedule_draft'), falling back to plain 'draft' on failure."""
        payload = build_zapier_payload(
            channel=channel,
            video_url=video_url,
            text=text,
            scheduled_at=scheduled_at,
            method="schedule_draft",
            organization_id=self.organization_id,
        )
        if dry_run or self.backend.name == "dry_run":
            return DraftReceipt(
                channel=channel,
                channel_id=CHANNEL_IDS[channel],
                slot=slot,
                scheduled_at=scheduled_at,
                method_used="dry_run",
                post_id=None,
                payload=payload,
            )

        try:
            resp = self.backend.create_draft(
                channel=channel,
                video_url=video_url,
                text=text,
                scheduled_at=scheduled_at,
                method="schedule_draft",
                local_video_path=local_video_path,
            )
            return DraftReceipt(
                channel=channel,
                channel_id=CHANNEL_IDS[channel],
                slot=slot,
                scheduled_at=scheduled_at,
                method_used="schedule_draft",
                post_id=str(resp.get("id") or resp.get("_id") or ""),
                payload=payload,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "schedule_draft failed for %s at %s (%s); falling back to plain draft.",
                channel,
                scheduled_at,
                exc,
            )
            fallback_payload = build_zapier_payload(
                channel=channel,
                video_url=video_url,
                text=text,
                scheduled_at=scheduled_at,
                method="draft",
                organization_id=self.organization_id,
            )
            resp = self.backend.create_draft(
                channel=channel,
                video_url=video_url,
                text=text,
                scheduled_at=scheduled_at,
                method="draft",
                local_video_path=local_video_path,
            )
            note = (
                f"Fallback to plain draft because schedule_draft failed ({exc}). "
                f"Intended time: {scheduled_at}"
            )
            logger.info("%s", note)
            return DraftReceipt(
                channel=channel,
                channel_id=CHANNEL_IDS[channel],
                slot=slot,
                scheduled_at=scheduled_at,
                method_used="draft",
                post_id=str(resp.get("id") or resp.get("_id") or ""),
                payload=fallback_payload,
                fallback_note=note,
            )
