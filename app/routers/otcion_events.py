from datetime import datetime
import logging
from typing import Optional
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..models import CalendarConnection, User
from ..services import google_calendar, microsoft_calendar

router = APIRouter(prefix="/otcion", tags=["otcion"])
# NOTE: prefix is intentionally the OtionMeet side's base; OtionMeet calls
# POST /otcion/calendar-events with the shared X-OtionMeet-Secret header.

logger = logging.getLogger(__name__)


@router.post("/calendar-events")
async def create_otcionmeet_calendar_event(
    request: Request,
    x_otionmeet_secret: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    """Server-to-server: put an OtionMeet account-scheduled meeting on the
    owner's primary Google calendar.

    Auth mirrors the Vapi webhook / booking meeting-link pattern: the shared
    secret header, not a user JWT. OtionMeet's /api/schedule calls this after
    creating a room, so the meeting shows on Eric's calendar with a join link.

    Body: {"title", "start" (RFC3339), "duration_minutes", "meeting_link"}
    Returns 200 {success, calendar_event_id, html_link} or 400/401/404.
    """
    expected = settings.OTIONMEET_WEBHOOK_SECRET
    if not expected or x_otionmeet_secret != expected:
        raise HTTPException(401, "Invalid or missing OtionMeet secret")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON body")
    title = (body or {}).get("title")
    meeting_link = (body or {}).get("meeting_link")
    if not isinstance(title, str) or not title.strip():
        raise HTTPException(400, "Missing title")
    if not isinstance(meeting_link, str) or not meeting_link.strip().startswith(("https://", "http://")):
        raise HTTPException(400, "Missing or invalid meeting_link")

    raw_start = (body or {}).get("start")
    try:
        start = datetime.fromisoformat(raw_start.replace("Z", "+00:00")) if isinstance(raw_start, str) else None
    except (ValueError, AttributeError):
        start = None
    if start is None:
        raise HTTPException(400, "Missing or invalid start")

    duration = (body or {}).get("duration_minutes", 30)
    try:
        duration = int(duration)
    except (TypeError, ValueError):
        raise HTTPException(400, "duration_minutes must be an integer")
    if duration <= 0 or duration > 480:
        raise HTTPException(400, "duration_minutes out of range")

    # The owner's primary calendar is the target (eric@otion.solutions, Google).
    # Resolve via the account that holds the calendar connection — the Otion
    # profile is the one ScheduleLink synchronizes with.
    owner = db.query(User).filter(User.booking_slug == settings.VAPI_BOOKING_SLUG).first()
    if not owner:
        raise HTTPException(404, "Owner not found")
    primary = db.query(CalendarConnection).filter(
        CalendarConnection.user_id == owner.id,
        CalendarConnection.is_primary == True,
        CalendarConnection.is_active == True,
    ).first()
    if not primary:
        raise HTTPException(404, "No active calendar connection")

    tz = owner.timezone or "America/New_York"
    # start may carry an offset (RFC3339) or be naive; store host-local like
    # bookings. Convert an offset-aware start into host-local naive.
    if start.tzinfo is not None:
        from zoneinfo import ZoneInfo
        try:
            start = start.astimezone(ZoneInfo(tz)).replace(tzinfo=None)
        except Exception:
            start = start.replace(tzinfo=None)
    else:
        # Naive input is already host-local wall-clock; keep as-is.
        pass
    from datetime import timedelta
    end = (start + timedelta(minutes=duration))

    description = f"Join via OtionMeet: {meeting_link.strip()}"
    try:
        if primary.provider == "google":
            event = await google_calendar.create_standalone_event(
                primary, title=title.strip(), start=start, end=end,
                timezone=tz, description=description, db=db,
            )
        elif primary.provider == "microsoft":
            event = await microsoft_calendar.create_event(
                primary, _standalone_booking_like(title, meeting_link, start, end, tz), db=db
            )
        else:
            raise HTTPException(400, "Unsupported calendar provider")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"OtionMeet calendar event create failed: {e}")
        raise HTTPException(502, "Could not create calendar event")

    return {
        "success": True,
        "calendar_event_id": event.get("id") or event.get("iCalUId"),
        "html_link": event.get("htmlLink") or event.get("webLink"),
    }


def _standalone_booking_like(title: str, link: str, start: datetime, end: datetime, tz: str):
    """Microsoft's create_event expects a booking-shaped object; adapt the
    standalone fields onto a thin stand-in so the MS path stays alive."""
    class _B:
        attendee_name = title
        notes = f"Join via OtionMeet: {link}"
        start_time = start
        end_time = end
        timezone = tz
    return _B()