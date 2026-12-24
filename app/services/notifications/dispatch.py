"""The notification dispatch pipeline.

One entry point: `notify(...)`. Callers name an event and some recipients. What
happens next — which channels, whether it sends now or joins a digest, whether
quiet hours defer it — is the recipient's preference and the tenant's policy,
never the caller's concern.

The pipeline, in order:

  1. Resolve each recipient's preference for this event key
  2. OFF drops it; DAILY_DIGEST appends to their digest; IMMEDIATE proceeds
  3. Render the template for the channel and locale
  4. Gate: WhatsApp consent and template approval, quiet hours, rate cap
  5. Create the Notification row, then dispatch
  6. Record the status transition

Three things this deliberately does *not* do:

- It does not make the person who acted wait for delivery. The in-app notice
  is written in their transaction; email, WhatsApp, push and chat are queued
  and sent in the background the moment that transaction commits. On live each
  email took 3 to 8 s, so publishing 58 payslips kept HR's screen waiting 3.5
  minutes and the browser reported a time-out for something that worked.
- It does not let one channel's failure affect another. Each channel is
  dispatched independently, and a WhatsApp outage leaves the email delivered.
- It does not fail the whole call because one recipient is misconfigured. A
  500-person announcement should not be lost because one of them has a
  malformed address.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.crypto import decrypt_secret
from app.core.deps import tenant_filter
from app.models.notifications import (
    CHAT_CHANNELS,
    Channel,
    ChatEvents,
    ChatRecipient,
    DigestMode,
    Notification,
    NotificationDigest,
    NotificationPolicy,
    NotificationPreference,
    NotificationStatus,
    NotificationTemplate,
    PushDevice,
    TenantChatApp,
    TenantSmtpSettings,
    TenantWhatsAppSettings,
    WhatsAppConsent,
    WhatsAppTemplate,
)
from app.models.user import User
from app.services.notifications import email_brand
from app.services.notifications.adapters import (
    ChannelAdapter,
    ConsoleEmailAdapter,
    ExpoPushAdapter,
    InAppAdapter,
    MessageAction,
    NullPushAdapter,
    OutboundMessage,
    PermanentFailure,
    SmtpEmailAdapter,
    TransientFailure,
    WhatsAppCloudAdapter,
    _under_test_suite,
)

__all__ = [
    "DEFAULT_PREFERENCES",
    "DEFAULT_TEMPLATES",
    "URGENT_EVENT_KEYS",
    "DispatchOutcome",
    "NotificationError",
    "deliver_soon",
    "email_adapter_for",
    "email_relay",
    "email_wording",
    "notify",
    "process_due_notifications",
    "register_event",
    "render",
    "send_digests",
    "whatsapp_adapter_for",
    "whatsapp_template_for",
]


logger = logging.getLogger("askmira.notifications")


class NotificationError(RuntimeError):
    """A caller-visible problem: no template, unknown event."""


# Events that bypass quiet hours and the rate cap. Deliberately short: the
# value of an urgent channel is that it is rare.
URGENT_EVENT_KEYS: frozenset[str] = frozenset(
    {
        "payroll.run.failed",
        "payroll.rule_set.expired",
        "security.break_glass_used",
        "security.suspicious_login",
        "attendance.device.silent",
        "system.announcement.critical",
        # Somebody is locked out and waiting on this email.
        "auth.password.reset",
        # A new login's sign-in details: they cannot get in without it.
        "auth.login.created",
    }
)

# Shipped defaults. Approvals reach people immediately because someone is
# blocked waiting; social traffic is digested because it is pleasant, not
# urgent, and an immediate shoutout notification is how a channel gets muted.
DEFAULT_PREFERENCES: dict[str, dict[Channel, DigestMode]] = {
    "leave.approval.requested": {
        Channel.EMAIL: DigestMode.IMMEDIATE,
        Channel.IN_APP: DigestMode.IMMEDIATE,
        Channel.PUSH: DigestMode.IMMEDIATE,
    },
    "leave.approval.decided": {
        Channel.EMAIL: DigestMode.IMMEDIATE,
        Channel.IN_APP: DigestMode.IMMEDIATE,
    },
    "attendance.regularisation.requested": {
        Channel.IN_APP: DigestMode.IMMEDIATE,
        Channel.EMAIL: DigestMode.IMMEDIATE,
    },
    "payroll.payslip.published": {
        Channel.EMAIL: DigestMode.IMMEDIATE,
        Channel.IN_APP: DigestMode.IMMEDIATE,
        Channel.WHATSAPP: DigestMode.IMMEDIATE,
    },
    "payroll.run.failed": {
        Channel.EMAIL: DigestMode.IMMEDIATE,
        Channel.IN_APP: DigestMode.IMMEDIATE,
    },
    "culture.shoutout.received": {
        Channel.IN_APP: DigestMode.IMMEDIATE,
        Channel.EMAIL: DigestMode.DAILY_DIGEST,
    },
    "culture.shoutout.posted": {
        Channel.IN_APP: DigestMode.DAILY_DIGEST,
        Channel.EMAIL: DigestMode.OFF,
    },
    "documents.letter.issued": {
        Channel.EMAIL: DigestMode.IMMEDIATE,
        Channel.IN_APP: DigestMode.IMMEDIATE,
    },
    "system.announcement": {
        Channel.EMAIL: DigestMode.IMMEDIATE,
        Channel.IN_APP: DigestMode.IMMEDIATE,
    },
}


# Built-in wording per event: `(subject, body)`, rendered with the payload.
# A tenant's own template (Settings → Notifications) wins; without one, these
# are used, so a new workspace notifies people from day one instead of
# silently dropping every event for want of a seeded template.
DEFAULT_TEMPLATES: dict[str, tuple[str, str]] = {
    "leave.approval.requested": (
        "Leave approval needed",
        "{employee_name} has requested {leave_type} from {start_date} to {end_date}.",
    ),
    "leave.approval.decided": (
        "Your leave request was {decision}",
        "Your {leave_type} request for {start_date} to {end_date} was {decision}.",
    ),
    "attendance.regularisation.requested": (
        "Attendance regularisation needed",
        "{employee_name} has raised a regularisation for {attendance_date}.",
    ),
    "payroll.payslip.published": (
        "Your payslip for {period} is ready",
        "Your payslip for {period} is available in AskMiraa.",
    ),
    "payroll.run.failed": (
        "Payroll run failed for {period}",
        "The payroll run for {period} could not complete: {reason}",
    ),
    "culture.shoutout.received": (
        "{from_name} gave you a shoutout",
        "{from_name} said: {message}",
    ),
    "documents.letter.issued": (
        "A document is ready for you",
        "Your {category} letter ({reference_number}) is available in AskMiraa.",
    ),
    "system.announcement": ("{title}", "{message}"),
}


def register_event(
    event_key: str,
    subject: str,
    body: str,
    *,
    preferences: dict[Channel, DigestMode] | None = None,
) -> None:
    """Declare an event's built-in wording, and optionally its default channels.

    Modules call this at import time for the events they raise, next to the
    code that raises them. Without a registered default an event reaches only
    tenants that wrote their own template.
    """
    DEFAULT_TEMPLATES[event_key] = (subject, body)
    if preferences is not None:
        DEFAULT_PREFERENCES[event_key] = dict(preferences)


@dataclass(slots=True)
class DispatchOutcome:
    """What happened, per recipient and channel.

    Returned rather than raised so a caller can surface partial failure without
    the whole notification call becoming an exception path.
    """

    queued: int = 0
    sent: int = 0
    digested: int = 0
    deferred: int = 0
    suppressed: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)


# ── Rendering ───────────────────────────────────────────────────────────────


def render(template_body: str, payload: dict[str, Any]) -> str:
    """Substitute `{placeholder}` tokens.

    Deliberately not a general template language. A notification body is a
    sentence with a few values in it; anything that needs logic belongs in the
    caller's payload, not in a template a non-engineer edits.

    An unknown placeholder is left as-is rather than raising: a notification
    that arrives slightly wrong beats one that never arrives because a payload
    key was renamed.
    """
    result = template_body
    for key, value in payload.items():
        result = result.replace("{" + str(key) + "}", str(value))
    return result


async def _template_for(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    event_key: str,
    channel: Channel,
    locale: str = "en-IN",
) -> NotificationTemplate | None:
    stmt = (
        select(NotificationTemplate)
        .where(
            tenant_filter(NotificationTemplate, tenant_id),
            NotificationTemplate.event_key == event_key,
            NotificationTemplate.channel == channel,
            NotificationTemplate.active.is_(True),
        )
        .order_by(NotificationTemplate.version.desc())
    )
    exact = await session.scalar(stmt.where(NotificationTemplate.locale == locale))
    found = exact or await session.scalar(stmt)
    if found is not None or channel is Channel.WHATSAPP:
        # WhatsApp needs a tenant template naming an approved Meta template, so
        # it never falls back to built-in wording.
        return found
    default = DEFAULT_TEMPLATES.get(event_key)
    if default is None:
        return None
    # Transient: rendered from, never added to the session.
    return NotificationTemplate(
        tenant_id=tenant_id,
        event_key=event_key,
        channel=channel,
        locale=locale,
        subject=default[0],
        body=default[1],
        version=0,
        active=True,
    )


async def email_wording(
    session: AsyncSession, tenant_id: uuid.UUID, event_key: str, locale: str = "en-IN"
) -> tuple[str, str] | None:
    """The subject and body a tenant sends by email for an event.

    Its own active template if it wrote one, else the built-in wording. For
    messages to people who are not users — candidates — which still deserve
    the tenant's own words.
    """
    template = await _template_for(session, tenant_id, event_key, Channel.EMAIL, locale)
    if template is None:
        return None
    return template.subject or "", template.body


# ── Policy gates ────────────────────────────────────────────────────────────


async def _policy(session: AsyncSession, tenant_id: uuid.UUID) -> NotificationPolicy:
    policy = await session.scalar(
        select(NotificationPolicy).where(tenant_filter(NotificationPolicy, tenant_id))
    )
    if policy is None:
        policy = NotificationPolicy(tenant_id=tenant_id)
        session.add(policy)
        await session.flush()
    return policy


def _in_quiet_hours(policy: NotificationPolicy, moment: datetime) -> bool:
    """Whether `moment` falls inside the tenant's quiet window.

    Handles a window that wraps midnight — 21:00 to 08:00 is the common case
    and a naive `start <= now <= end` gets it exactly backwards.
    """
    if not policy.quiet_hours_enabled:
        return False

    try:
        zone = ZoneInfo(policy.timezone)
    except ZoneInfoNotFoundError:
        zone = ZoneInfo("Asia/Kolkata")

    local = moment.astimezone(zone).time()
    start, end = policy.quiet_start, policy.quiet_end

    if start == end:
        return False
    if start < end:
        return start <= local < end
    # Wraps midnight.
    return local >= start or local < end


def _next_window_open(policy: NotificationPolicy, moment: datetime) -> datetime:
    """When the quiet window next ends."""
    try:
        zone = ZoneInfo(policy.timezone)
    except ZoneInfoNotFoundError:
        zone = ZoneInfo("Asia/Kolkata")

    local = moment.astimezone(zone)
    candidate = local.replace(
        hour=policy.quiet_end.hour, minute=policy.quiet_end.minute, second=0, microsecond=0
    )
    if candidate <= local:
        candidate += timedelta(days=1)
    return candidate.astimezone(UTC)


async def _over_rate_limit(
    session: AsyncSession,
    policy: NotificationPolicy,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    channel: Channel,
) -> bool:
    """Whether this user has already had their hourly allowance on this channel.

    A bulk operation touching five hundred people must not send any one of them
    two hundred messages.
    """
    since = datetime.now(UTC) - timedelta(hours=1)
    count = await session.scalar(
        select(func.count(Notification.id)).where(
            # Scoped explicitly. User ids are UUIDs so a collision is not
            # realistic, but the isolation rule holds without needing anyone to
            # reason that through — and it is the better index path.
            tenant_filter(Notification, tenant_id),
            Notification.recipient_user_id == user_id,
            Notification.channel == channel,
            Notification.created_at >= since,
            Notification.status.in_(
                [NotificationStatus.SENT, NotificationStatus.DELIVERED, NotificationStatus.QUEUED]
            ),
        )
    )
    return (count or 0) >= policy.rate_limit_per_hour


async def _whatsapp_gate(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    template: NotificationTemplate,
) -> tuple[WhatsAppConsent, WhatsAppTemplate]:
    """Consent and template approval, checked at enqueue.

    At enqueue rather than at send, deliberately. A failure at send is
    invisible until someone reads a log; a failure here is returned to the
    caller and surfaced. And sending without consent is the fastest way to get
    a business number blocked, so it must not be possible to queue one.

    Raises:
        NotificationError: naming which gate failed.
    """
    consent = await session.scalar(
        select(WhatsAppConsent).where(
            tenant_filter(WhatsAppConsent, tenant_id), WhatsAppConsent.user_id == user_id
        )
    )
    if consent is None or not consent.is_active:
        raise NotificationError(
            "This recipient has not opted in to WhatsApp. Sending without recorded "
            "consent is a policy violation and risks the business number being blocked."
        )

    if template.whatsapp_template_id is None:
        raise NotificationError(
            f"The WhatsApp notification template for '{template.event_key}' names no "
            "Meta template. A business-initiated message needs an approved one."
        )

    meta_template = await session.get(WhatsAppTemplate, template.whatsapp_template_id)
    if meta_template is None:
        raise NotificationError(
            f"The Meta template referenced by '{template.event_key}' no longer exists"
        )
    if not meta_template.is_sendable:
        raise NotificationError(
            f"The Meta template '{meta_template.meta_name}' is "
            f"{meta_template.status.value}, not approved. It cannot be sent."
            + (
                f" Reason: {meta_template.rejection_reason}"
                if meta_template.rejection_reason
                else ""
            )
        )

    return consent, meta_template


# ── Preferences ─────────────────────────────────────────────────────────────


async def _preferences_for(
    session: AsyncSession, tenant_id: uuid.UUID, user_id: uuid.UUID, event_key: str
) -> dict[Channel, DigestMode]:
    """This user's channels for this event, falling back to the shipped default."""
    rows = (
        await session.scalars(
            select(NotificationPreference).where(
                tenant_filter(NotificationPreference, tenant_id),
                NotificationPreference.user_id == user_id,
                NotificationPreference.event_key == event_key,
            )
        )
    ).all()

    if rows:
        return {row.channel: (row.digest_mode if row.enabled else DigestMode.OFF) for row in rows}

    return dict(DEFAULT_PREFERENCES.get(event_key, {Channel.IN_APP: DigestMode.IMMEDIATE}))


# ── Adapters ────────────────────────────────────────────────────────────────


# One instance per channel. Replaced wholesale in tests, which is why the
# registry is a plain dict rather than a container framework.
def _push_adapter() -> ChannelAdapter:
    from app.services.notifications.adapters import _under_test_suite

    # Under the test suite nothing leaves the machine; a test registers its own.
    return NullPushAdapter() if _under_test_suite() else ExpoPushAdapter()


_ADAPTERS: dict[Channel, ChannelAdapter] = {
    Channel.EMAIL: ConsoleEmailAdapter(),
    Channel.IN_APP: InAppAdapter(),
    Channel.PUSH: _push_adapter(),
}


def register_adapter(channel: Channel, adapter: ChannelAdapter) -> None:
    _ADAPTERS[channel] = adapter


def get_adapter(channel: Channel) -> ChannelAdapter | None:
    return _ADAPTERS.get(channel)


#: The email adapter shipped in the registry. While nothing has replaced it (a
#: test registers its own), each send looks for a real relay: the tenant's own,
#: then the platform's, and only then falls back to logging.
_DEFAULT_EMAIL_ADAPTER = _ADAPTERS[Channel.EMAIL]


async def email_relay(session: AsyncSession, tenant_id: uuid.UUID) -> str:
    """Which relay this tenant's email goes through.

    `registered` (an adapter put in the registry), `tenant_smtp`,
    `platform_smtp`, or `console` — logged on the server and sent to nobody.
    """
    if _ADAPTERS.get(Channel.EMAIL) is not _DEFAULT_EMAIL_ADAPTER:
        return "registered"
    _adapter, relay = await email_adapter_for(session, tenant_id)
    return relay


async def whatsapp_adapter_for(
    session: AsyncSession, tenant_id: uuid.UUID
) -> ChannelAdapter | None:
    """WhatsApp for this tenant: the platform's adapter, else the tenant's own account."""
    registered = _ADAPTERS.get(Channel.WHATSAPP)
    if registered is not None:
        return registered
    row = await session.scalar(
        select(TenantWhatsAppSettings).where(
            tenant_filter(TenantWhatsAppSettings, tenant_id),
            TenantWhatsAppSettings.enabled.is_(True),
        )
    )
    if row is None or not row.access_token_encrypted:
        return None
    token = decrypt_secret(row.access_token_encrypted, tenant_id)
    if not token or not row.phone_number_id:
        return None
    return WhatsAppCloudAdapter(row.phone_number_id, token)


async def chat_apps_on(session: AsyncSession, tenant_id: uuid.UUID) -> list[TenantChatApp]:
    """This workspace's Slack app and Teams bot that are switched on and have a secret."""
    rows = (
        await session.scalars(
            select(TenantChatApp).where(
                tenant_filter(TenantChatApp, tenant_id),
                TenantChatApp.enabled.is_(True),
                TenantChatApp.secret_encrypted.is_not(None),
            )
        )
    ).all()
    return list(rows)


def chat_adapter(row: TenantChatApp) -> ChannelAdapter:
    """The adapter for one connected chat app."""
    from app.services.notifications.chat import SlackAdapter, TeamsAdapter

    secret = decrypt_secret(row.secret_encrypted, row.tenant_id) if row.secret_encrypted else ""
    if row.provider is Channel.SLACK:
        return SlackAdapter(secret or "")
    return TeamsAdapter(row.app_id or "", secret or "", row.directory_tenant_id or "")


async def chat_adapter_for(
    session: AsyncSession, tenant_id: uuid.UUID, channel: Channel
) -> ChannelAdapter | None:
    """Slack or Teams for this tenant: a registered adapter (tests), else its own app."""
    registered = _ADAPTERS.get(channel)
    if registered is not None:
        return registered
    row = await session.scalar(
        select(TenantChatApp).where(
            tenant_filter(TenantChatApp, tenant_id),
            TenantChatApp.provider == channel,
            TenantChatApp.enabled.is_(True),
        )
    )
    if row is None or not row.secret_encrypted:
        return None
    return chat_adapter(row)


def _with_chat(
    preferences: dict[Channel, DigestMode],
    apps: list[TenantChatApp],
    *,
    approval: bool,
    urgent: bool,
) -> dict[Channel, DigestMode]:
    """The person's channels plus the workspace's chat apps, where this event goes there.

    A chat app carries approval requests (and urgent notices) always, and with
    "everything" whatever else reaches the person. A person who switched a chat
    app off for an event (a saved preference) keeps it off.
    """
    out = {c: m for c, m in preferences.items() if c not in CHAT_CHANNELS}
    reaches = any(mode is not DigestMode.OFF for mode in out.values())
    for app in apps:
        # The person's own "off" stands; their "on" only allows what the admin chose.
        if preferences.get(app.provider) is DigestMode.OFF:
            out[app.provider] = DigestMode.OFF
            continue
        if approval or urgent or (app.events is ChatEvents.ALL and reaches):
            out[app.provider] = DigestMode.IMMEDIATE
    return out


async def whatsapp_template_for(
    session: AsyncSession, tenant_id: uuid.UUID, event_key: str
) -> tuple[NotificationTemplate, WhatsAppTemplate] | None:
    """The tenant's WhatsApp wording for an event and its approved Meta template, if both."""
    template = await _template_for(session, tenant_id, event_key, Channel.WHATSAPP)
    if template is None or template.whatsapp_template_id is None:
        return None
    meta = await session.get(WhatsAppTemplate, template.whatsapp_template_id)
    if meta is None or not meta.is_sendable:
        return None
    return template, meta


async def email_adapter_for(
    session: AsyncSession, tenant_id: uuid.UUID
) -> tuple[ChannelAdapter, str]:
    """The adapter email for this tenant goes through, and which relay it is."""
    row = await session.scalar(
        select(TenantSmtpSettings).where(
            tenant_filter(TenantSmtpSettings, tenant_id),
            TenantSmtpSettings.enabled.is_(True),
        )
    )
    if row is not None:
        return (
            SmtpEmailAdapter(
                host=row.host,
                port=row.port,
                username=row.username,
                password=decrypt_secret(row.password_encrypted, tenant_id),
                use_starttls=row.use_starttls,
                use_ssl=row.use_ssl,
                from_address=row.from_address,
                from_name=row.from_name,
                timeout=settings.SMTP_TIMEOUT_SECONDS,
            ),
            "tenant_smtp",
        )
    if settings.SMTP_HOST and settings.SMTP_FROM:
        return (
            SmtpEmailAdapter(
                host=settings.SMTP_HOST,
                port=settings.SMTP_PORT,
                username=settings.SMTP_USERNAME,
                password=settings.SMTP_PASSWORD,
                use_starttls=settings.SMTP_USE_STARTTLS,
                use_ssl=settings.SMTP_USE_SSL,
                from_address=settings.SMTP_FROM,
                timeout=settings.SMTP_TIMEOUT_SECONDS,
            ),
            "platform_smtp",
        )
    return _DEFAULT_EMAIL_ADAPTER, "console"


# ── The entry point ─────────────────────────────────────────────────────────


async def notify(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    event_key: str,
    recipient_user_ids: list[uuid.UUID],
    payload: dict[str, Any] | None = None,
    locale: str = "en-IN",
    commit: bool = True,
    approval: Any = None,
    deliver: bool | None = None,
) -> DispatchOutcome:
    """Raise a notification event.

    The only function other modules call. They pass an event key and
    recipients; everything about delivery is resolved here.

    `approval` (an `email_actions.ApprovalRef`) marks a request waiting on the
    recipients: their email then carries Approve and Reject buttons.

    `deliver` is when the messages leave. Left out, nothing waits on a mail
    relay, WhatsApp or a phone: the in-app notice is written now and the rest
    is queued, then sent in the background as soon as the caller's transaction
    commits (and never, if it rolls back). `deliver=True` sends where it is
    raised, for a caller that must report what became of one message (a new
    login's welcome email). `deliver=False` always queues.
    """
    if deliver is None:
        deliver = _send_now_by_default()
    payload = dict(payload or {})
    if approval is not None:
        payload["_approval"] = approval.as_payload()
    outcome = DispatchOutcome()
    policy = await _policy(session, tenant_id)
    urgent = event_key in URGENT_EVENT_KEYS
    now = datetime.now(UTC)
    apps = await chat_apps_on(session, tenant_id)
    queued_any = False

    for user_id in recipient_user_ids:
        user = await session.get(User, user_id)
        if user is None or not user.is_active:
            outcome.suppressed += 1
            continue

        preferences = _with_chat(
            await _preferences_for(session, tenant_id, user_id, event_key),
            apps,
            approval="_approval" in payload,
            urgent=urgent,
        )

        for channel, mode in preferences.items():
            if mode is DigestMode.OFF:
                outcome.suppressed += 1
                continue

            # A chat message says what the in-app notice says.
            template = await _template_for(
                session,
                tenant_id,
                event_key,
                Channel.IN_APP if channel in CHAT_CHANNELS else channel,
                locale,
            )
            if template is None:
                outcome.suppressed += 1
                outcome.errors.append(
                    f"No {channel.value} template for '{event_key}'; nothing sent on that channel."
                )
                continue

            if mode is DigestMode.DAILY_DIGEST and not urgent and channel not in CHAT_CHANNELS:
                await _append_to_digest(
                    session, tenant_id, user, event_key, template, payload, policy
                )
                outcome.digested += 1
                continue

            # ── WhatsApp gates, before anything is queued ───────────────────
            meta_template: WhatsAppTemplate | None = None
            if channel is Channel.WHATSAPP:
                try:
                    _, meta_template = await _whatsapp_gate(session, tenant_id, user_id, template)
                except NotificationError as exc:
                    outcome.suppressed += 1
                    outcome.errors.append(str(exc))
                    continue

            notification = Notification(
                tenant_id=tenant_id,
                recipient_user_id=user_id,
                event_key=event_key,
                channel=channel,
                payload=payload,
                rendered_subject=render(template.subject or "", payload) or None,
                rendered_body=render(template.body, payload),
                is_urgent=urgent,
                status=NotificationStatus.QUEUED,
            )

            # ── Quiet hours and rate cap, which urgent bypasses ─────────────
            if not urgent:
                if _in_quiet_hours(policy, now):
                    notification.status = NotificationStatus.DEFERRED
                    notification.next_attempt_at = _next_window_open(policy, now)
                    session.add(notification)
                    outcome.deferred += 1
                    continue
                if await _over_rate_limit(session, policy, tenant_id, user_id, channel):
                    notification.status = NotificationStatus.DEFERRED
                    notification.next_attempt_at = now + timedelta(hours=1)
                    notification.failure_reason = (
                        "Held: this recipient has reached their hourly limit on this channel."
                    )
                    session.add(notification)
                    outcome.deferred += 1
                    continue

            session.add(notification)
            await session.flush()
            outcome.queued += 1
            if not deliver and channel not in LOCAL_CHANNELS:
                # Due now: sent in the background once this transaction
                # commits, or by the delivery job if that start is lost.
                notification.next_attempt_at = now
                queued_any = True
                continue

            # Each channel dispatches on its own. A failure here is recorded on
            # the row and does not touch the next channel or the next
            # recipient.
            delivered = await _dispatch_one(session, notification, user, policy, meta_template)
            if delivered:
                outcome.sent += 1
            else:
                outcome.failed += 1

    if queued_any:
        deliver_after_commit(session, tenant_id)
    if commit:
        await session.commit()
    return outcome


# ── Background delivery ─────────────────────────────────────────────────────

#: Channels whose "send" is a write to our own database: delivered inside the
#: transaction that raises them, so the bell updates with the action itself.
LOCAL_CHANNELS: frozenset[Channel] = frozenset({Channel.IN_APP})

#: How long a delivery pass holds the rows it took. Another pass (another
#: worker, the scheduler) skips them meanwhile; one that died mid-way leaves
#: them due again when this runs out.
CLAIM_LEASE = timedelta(minutes=10)

#: The most rows one pass takes; the pass after it takes the rest.
CLAIM_BATCH = 500

_AFTER_COMMIT_KEY = "askmira.notifications.deliver_after_commit"

#: One background delivery per tenant per process, and whether a commit
#: arrived while it ran (so it goes round once more instead of leaving it).
_DELIVERING: dict[uuid.UUID, asyncio.Task] = {}
_AGAIN: set[uuid.UUID] = set()


def _send_now_by_default() -> bool:
    """Whether a `notify` that does not say sends where it is raised.

    Never in the running app. Inside the test suite it does, so a test sees a
    message the moment it raises it; the background path has its own tests,
    which switch this off.
    """
    return _under_test_suite()


def _session_factory():
    """Sessions for background delivery. A function, so tests can hand in their own."""
    from app.db.session import get_session_factory

    return get_session_factory()


def deliver_after_commit(session: AsyncSession, tenant_id: uuid.UUID) -> None:
    """Start sending this tenant's queued messages once `session` commits.

    Tied to the commit, not called now: the rows are not visible to another
    session before it, and a transaction that rolls back must not have told
    anyone anything.
    """
    pending = session.sync_session.info.setdefault(_AFTER_COMMIT_KEY, set())
    pending.add(tenant_id)


@event.listens_for(Session, "after_commit")
def _start_delivery_after_commit(sync_session: Session) -> None:
    for tenant_id in sync_session.info.pop(_AFTER_COMMIT_KEY, None) or ():
        deliver_soon(tenant_id)


@event.listens_for(Session, "after_rollback")
def _forget_delivery_after_rollback(sync_session: Session) -> None:
    sync_session.info.pop(_AFTER_COMMIT_KEY, None)


def deliver_soon(tenant_id: uuid.UUID) -> None:
    """Send a tenant's due messages in the background of this process.

    Without a running event loop (a one-off script) it does nothing: the
    scheduler's `notifications.process_due` job sends them within a minute.
    """
    if _send_now_by_default():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    running = _DELIVERING.get(tenant_id)
    if running is not None and not running.done() and running.get_loop() is loop:
        _AGAIN.add(tenant_id)
        return
    task = loop.create_task(_deliver_in_background(tenant_id), name=f"notify-{tenant_id}")
    _DELIVERING[tenant_id] = task
    task.add_done_callback(lambda done, key=tenant_id: _forget_task(key, done))


def _forget_task(tenant_id: uuid.UUID, task: asyncio.Task) -> None:
    if _DELIVERING.get(tenant_id) is task:
        del _DELIVERING[tenant_id]


async def _deliver_in_background(tenant_id: uuid.UUID) -> None:
    while True:
        _AGAIN.discard(tenant_id)
        try:
            async with _session_factory()() as session:
                await process_due_notifications(session, tenant_id)
        except Exception:
            # The rows stay due; the scheduler's job picks them up.
            logger.exception("Background delivery for tenant %s stopped", tenant_id)
            return
        if tenant_id not in _AGAIN:
            return


async def wait_for_background_delivery() -> None:
    """Until every background delivery this process started has finished. For tests."""
    loop = asyncio.get_running_loop()
    while True:
        running = [t for t in _DELIVERING.values() if t.get_loop() is loop and not t.done()]
        if not running:
            return
        await asyncio.gather(*running, return_exceptions=True)


async def _dispatch_one(
    session: AsyncSession,
    notification: Notification,
    user: User,
    policy: NotificationPolicy,
    meta_template: WhatsAppTemplate | None = None,
) -> bool:
    """Send one notification. Returns whether it went.

    Never raises. A failing channel must not stop the others, so every failure
    lands on the row instead of propagating.
    """
    adapter = get_adapter(notification.channel)
    if notification.channel is Channel.WHATSAPP and adapter is None:
        try:
            adapter = await whatsapp_adapter_for(session, notification.tenant_id)
        except Exception as exc:
            notification.status = NotificationStatus.FAILED
            notification.failure_reason = (
                f"This workspace's WhatsApp account could not be used: {exc}"
            )
            return False
    if notification.channel in CHAT_CHANNELS and adapter is None:
        try:
            adapter = await chat_adapter_for(session, notification.tenant_id, notification.channel)
        except Exception as exc:
            notification.status = NotificationStatus.FAILED
            notification.failure_reason = f"This workspace's chat app could not be used: {exc}"
            return False
    if notification.channel is Channel.EMAIL and adapter is _DEFAULT_EMAIL_ADAPTER:
        try:
            adapter, _relay = await email_adapter_for(session, notification.tenant_id)
        except Exception as exc:
            notification.status = NotificationStatus.FAILED
            notification.failure_reason = f"The configured mail relay could not be used: {exc}"
            return False
    if adapter is None:
        notification.status = NotificationStatus.FAILED
        notification.failure_reason = f"No adapter is configured for {notification.channel.value}."
        return False

    phone = None
    if notification.channel is Channel.WHATSAPP:
        consent = await session.scalar(
            select(WhatsAppConsent).where(
                tenant_filter(WhatsAppConsent, notification.tenant_id),
                WhatsAppConsent.user_id == user.id,
            )
        )
        phone = consent.phone_e164 if consent else None
    device: PushDevice | None = None
    if notification.channel is Channel.PUSH:
        device = await session.scalar(
            select(PushDevice)
            .where(
                tenant_filter(PushDevice, notification.tenant_id),
                PushDevice.user_id == user.id,
                PushDevice.revoked_at.is_(None),
            )
            .order_by(PushDevice.last_registered_at.desc())
            .limit(1)
        )

    email_fields: dict[str, Any] = {"body": notification.rendered_body}
    if notification.channel is Channel.EMAIL:
        # The wording goes out inside the workspace's branded email. A brand
        # that cannot be built (storage down for the logo) still sends.
        try:
            # Local: approvals imports half the services, which import this module.
            from app.services.approvals import email_actions

            buttons = await email_actions.buttons_for(
                session, user, (notification.payload or {}).get("_approval")
            )
            if not buttons:
                from app.services.documents import letter_link

                # A letter to read and sign: its own no-sign-in link.
                buttons = letter_link.buttons_for(user, notification.payload)
            email_fields = email_brand.as_message_fields(
                await email_brand.compose(
                    session,
                    notification.tenant_id,
                    subject=notification.rendered_subject or notification.event_key,
                    body=notification.rendered_body,
                    actions=buttons,
                )
            )
        except Exception:
            logger.warning(
                "Branded email could not be built for %s; sending plain text",
                notification.id,
                exc_info=True,
            )
            email_fields = {"body": notification.rendered_body}

    chat_fields: dict[str, Any] = {}
    kept: ChatRecipient | None = None
    if notification.channel in CHAT_CHANNELS:
        chat_fields, kept = await _chat_fields(session, notification, user)

    cc_addresses: tuple[str, ...] = ()
    if notification.channel is Channel.EMAIL:
        raw_cc = (notification.payload or {}).get("_cc")
        if isinstance(raw_cc, list):
            mine = (user.email or "").strip().lower()
            cc_addresses = tuple(
                addr
                for item in raw_cc
                if (addr := str(item).strip().lower()) and addr != mine
            )

    message = OutboundMessage(
        recipient_name=user.full_name,
        recipient_email=user.email,
        recipient_phone=phone or user.phone,
        subject=notification.rendered_subject,
        event_key=notification.event_key,
        cc=cc_addresses,
        **email_fields,
        whatsapp_template_name=meta_template.meta_name if meta_template else None,
        whatsapp_language=meta_template.locale if meta_template else None,
        whatsapp_parameters=[
            str(notification.payload.get(name, ""))
            for name in (meta_template.parameter_names if meta_template else [])
        ],
        push_token=device.push_token_encrypted if device else None,
        **chat_fields,
    )

    notification.attempt_count += 1

    try:
        result = await adapter.send(message)
    except PermanentFailure as exc:
        # No retry: the address is wrong, or they unsubscribed. Retrying an
        # unsubscribe is worse than not sending.
        if device is not None and "DeviceNotRegistered" in str(exc):
            device.revoked_at = datetime.now(UTC)
        notification.status = NotificationStatus.FAILED
        notification.failure_reason = f"Permanent: {exc}"
        notification.next_attempt_at = None
        return False
    except TransientFailure as exc:
        if notification.attempt_count >= policy.max_attempts:
            notification.status = NotificationStatus.DEAD_LETTER
            notification.failure_reason = (
                f"Gave up after {notification.attempt_count} attempts: {exc}"
            )
            notification.next_attempt_at = None
        else:
            notification.status = NotificationStatus.QUEUED
            notification.failure_reason = f"Transient: {exc}"
            notification.next_attempt_at = datetime.now(UTC) + _backoff(notification.attempt_count)
        return False
    except Exception as exc:
        notification.status = NotificationStatus.FAILED
        notification.failure_reason = f"Adapter error: {exc}"
        return False

    if notification.channel in CHAT_CHANNELS and result.recipient_address:
        _keep_address(session, notification, user, kept, result.recipient_address)
    notification.status = (
        NotificationStatus.DELIVERED if result.delivered else NotificationStatus.SENT
    )
    notification.provider_message_id = result.provider_message_id
    notification.sent_at = datetime.now(UTC)
    if result.delivered:
        notification.delivered_at = notification.sent_at
    notification.failure_reason = None
    notification.next_attempt_at = None
    return True


async def _chat_fields(
    session: AsyncSession, notification: Notification, user: User
) -> tuple[dict[str, Any], ChatRecipient | None]:
    """A chat message's buttons, and where the person was found last time."""
    actions: tuple[MessageAction, ...] = ()
    try:
        from app.services.approvals import email_actions

        buttons = await email_actions.buttons_for(
            session, user, (notification.payload or {}).get("_approval")
        )
        actions = tuple(
            MessageAction(
                label=b.label,
                url=b.url,
                style={"Approve": "primary", "Reject": "danger"}.get(b.label, "default"),
            )
            for b in buttons
        )
    except Exception:
        logger.warning("Approval buttons could not be built for %s", notification.id, exc_info=True)
    base = email_brand.portal_url()
    if base:
        actions = (*actions, MessageAction(label="Open AskMiraa", url=base.rstrip("/")))
    kept = await session.scalar(
        select(ChatRecipient).where(
            tenant_filter(ChatRecipient, notification.tenant_id),
            ChatRecipient.provider == notification.channel,
            ChatRecipient.user_id == user.id,
        )
    )
    email = (user.email or "").lower()
    address = kept.address if kept is not None and kept.email == email else None
    return {"actions": actions, "chat_address": address}, kept


def _keep_address(
    session: AsyncSession,
    notification: Notification,
    user: User,
    kept: ChatRecipient | None,
    address: str,
) -> None:
    email = (user.email or "").lower()
    if kept is None:
        session.add(
            ChatRecipient(
                tenant_id=notification.tenant_id,
                provider=notification.channel,
                user_id=user.id,
                email=email,
                address=address[:512],
            )
        )
    else:
        kept.email = email
        kept.address = address[:512]


def _backoff(attempt: int) -> timedelta:
    """Exponential backoff, capped.

    1, 2, 4, 8, 16 minutes. Capped so a long outage does not push the next
    attempt days out, by which point the notification is not worth sending.
    """
    return timedelta(minutes=min(2 ** (attempt - 1), 60))


# ── Digests ─────────────────────────────────────────────────────────────────


async def _append_to_digest(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    user: User,
    event_key: str,
    template: NotificationTemplate,
    payload: dict[str, Any],
    policy: NotificationPolicy,
) -> None:
    """Add an item to the user's pending digest, creating it if needed."""
    scheduled = _next_digest_time(policy)

    digest = await session.scalar(
        select(NotificationDigest).where(
            tenant_filter(NotificationDigest, tenant_id),
            NotificationDigest.recipient_user_id == user.id,
            NotificationDigest.status == NotificationStatus.QUEUED,
        )
    )
    if digest is None:
        digest = NotificationDigest(
            tenant_id=tenant_id,
            recipient_user_id=user.id,
            scheduled_for=scheduled,
            items=[],
        )
        session.add(digest)
        await session.flush()

    digest.items = [
        *digest.items,
        {
            "event_key": event_key,
            "subject": render(template.subject or "", payload),
            "body": render(template.body, payload),
            "at": datetime.now(UTC).isoformat(),
        },
    ]


def _next_digest_time(policy: NotificationPolicy) -> datetime:
    """The next digest slot, in the tenant's timezone.

    Sent at the end of quiet hours: it lands as someone starts their day
    rather than in the middle of the night.
    """
    try:
        zone = ZoneInfo(policy.timezone)
    except ZoneInfoNotFoundError:
        zone = ZoneInfo("Asia/Kolkata")

    local = datetime.now(UTC).astimezone(zone)
    slot = local.replace(
        hour=policy.quiet_end.hour, minute=policy.quiet_end.minute, second=0, microsecond=0
    )
    if slot <= local:
        slot += timedelta(days=1)
    return slot.astimezone(UTC)


async def send_digests(session: AsyncSession, tenant_id: uuid.UUID) -> int:
    """Send every digest whose time has come. Returns how many went.

    An empty digest sends nothing — a daily email saying "nothing happened"
    trains people to ignore the channel.
    """
    due = (
        await session.scalars(
            select(NotificationDigest).where(
                tenant_filter(NotificationDigest, tenant_id),
                NotificationDigest.status == NotificationStatus.QUEUED,
                NotificationDigest.scheduled_for <= datetime.now(UTC),
            )
        )
    ).all()

    policy = await _policy(session, tenant_id)
    sent = 0

    for digest in due:
        if not digest.items:
            digest.status = NotificationStatus.SENT
            digest.sent_at = datetime.now(UTC)
            continue

        user = await session.get(User, digest.recipient_user_id)
        if user is None or not user.is_active:
            digest.status = NotificationStatus.FAILED
            continue

        # "- " lines: the branded email lays them out as a list.
        lines = "\n".join(f"- {item['subject'] or item['body']}" for item in digest.items)
        notification = Notification(
            tenant_id=tenant_id,
            recipient_user_id=user.id,
            event_key="system.digest.daily",
            channel=Channel.EMAIL,
            payload={"count": len(digest.items)},
            rendered_subject=f"Your AskMiraa digest — {len(digest.items)} update(s)",
            rendered_body=f"Here is what happened:\n\n{lines}",
            status=NotificationStatus.QUEUED,
        )
        session.add(notification)
        await session.flush()

        if await _dispatch_one(session, notification, user, policy):
            sent += 1

        digest.status = NotificationStatus.SENT
        digest.sent_at = datetime.now(UTC)

    await session.commit()
    return sent


# ── Retry / deferral worker ─────────────────────────────────────────────────


async def process_due_notifications(session: AsyncSession, tenant_id: uuid.UUID) -> int:
    """Send whatever is due: queued messages, retries and deferred ones.

    Run in the background after a commit that queued messages, and by the
    scheduler every minute. Does nothing when nothing is due.

    Two passes can run at once (two workers, or a background pass and the
    scheduler), so the rows are claimed first: locked with SKIP LOCKED, given
    a lease, committed. Each message is then committed as it goes, so a pass
    cut off by a restart re-sends at most the one in flight.
    """
    now = datetime.now(UTC)
    policy = await _policy(session, tenant_id)

    due = (
        await session.scalars(
            select(Notification)
            .where(
                tenant_filter(Notification, tenant_id),
                Notification.status.in_([NotificationStatus.QUEUED, NotificationStatus.DEFERRED]),
                Notification.next_attempt_at.isnot(None),
                Notification.next_attempt_at <= now,
            )
            .order_by(Notification.next_attempt_at, Notification.created_at)
            .limit(CLAIM_BATCH)
            .with_for_update(skip_locked=True)
        )
    ).all()
    if not due:
        await session.commit()
        return 0
    for notification in due:
        notification.next_attempt_at = now + CLAIM_LEASE
    await session.commit()

    processed = 0
    for notification in due:
        user = await session.get(User, notification.recipient_user_id)
        if user is None:
            notification.status = NotificationStatus.FAILED
            notification.failure_reason = "The recipient no longer exists"
            notification.next_attempt_at = None
            await session.commit()
            continue

        meta_template = None
        if notification.channel is Channel.WHATSAPP:
            template = await _template_for(
                session, tenant_id, notification.event_key, Channel.WHATSAPP
            )
            if template and template.whatsapp_template_id:
                meta_template = await session.get(WhatsAppTemplate, template.whatsapp_template_id)

        if await _dispatch_one(session, notification, user, policy, meta_template):
            processed += 1
        if notification.status not in (NotificationStatus.QUEUED, NotificationStatus.DEFERRED):
            # Settled (sent, failed, dead-lettered): nothing left to attempt.
            notification.next_attempt_at = None
        await session.commit()

    if len(due) == CLAIM_BATCH:
        deliver_soon(tenant_id)
    return processed


async def seed_default_templates(
    session: AsyncSession, tenant_id: uuid.UUID
) -> list[NotificationTemplate]:
    """Copy the built-in templates into the tenant, so HR can edit its own copy.

    Not required for delivery: `notify` falls back to `DEFAULT_TEMPLATES` for
    any event the tenant has no template for.
    """
    created: list[NotificationTemplate] = []
    for event_key, (subject, body) in DEFAULT_TEMPLATES.items():
        for channel in (Channel.EMAIL, Channel.IN_APP):
            existing = await session.scalar(
                select(NotificationTemplate).where(
                    tenant_filter(NotificationTemplate, tenant_id),
                    NotificationTemplate.event_key == event_key,
                    NotificationTemplate.channel == channel,
                )
            )
            if existing is not None:
                continue
            template = NotificationTemplate(
                tenant_id=tenant_id,
                event_key=event_key,
                channel=channel,
                subject=subject,
                body=body,
            )
            session.add(template)
            created.append(template)

    await session.commit()
    return created


async def own_whatsapp_number(session: AsyncSession, user: User) -> str | None:
    """The person's own mobile in E.164 (+919845011008), from their login or employee record."""
    from app.models.employee import Employee  # local: employee imports notifications indirectly

    raw = user.phone
    if not raw and user.employee_id is not None:
        employee = await session.get(Employee, user.employee_id)
        if employee is not None and employee.tenant_id == user.tenant_id:
            raw = getattr(employee, "phone", None)
    digits = "".join(ch for ch in (raw or "") if ch.isdigit())
    if len(digits) == 10:
        digits = "91" + digits
    return f"+{digits}" if 8 <= len(digits) <= 15 else None
