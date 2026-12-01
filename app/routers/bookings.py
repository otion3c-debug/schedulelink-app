from datetime import datetime, timedelta, date
import logging
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, BackgroundTasks, Header, Request
from sqlalchemy.orm import Session
from sqlalchemy import and_
from ..database import get_db
from ..models import Booking, User, CalendarConnection, AvailabilityRule
from ..schemas.booking import BookingCreate, BookingOut, BookingUpdate, BookingCancel
from ..security import get_current_user
from ..config import settings
from ..services import google_calendar, microsoft_calendar, email_service, busy_times
import uuid
import json

router = APIRouter(prefix="/bookings", tags=["bookings"])


def _ensure_quota(user: User):
    today = date.today()
    if user.billing_cycle_start is None:
        user.billing_cycle_start = today
    # Reset monthly counter if cycle has rolled over
    if user.billing_cycle_start <= today - timedelta(days=30):
        user.bookings_used_this_month = 0
        user.billing_cycle_start = today
    if user.subscription_tier == "free" and user.bookings_used_this_month >= (user.booking_limit or 5):
        raise HTTPException(
            status_code=402,
            detail={
                "error": {
                    "code": "BOOKING_LIMIT_REACHED",
                    "message": f"You've reached your monthly booking limit ({user.booking_limit}/{user.booking_limit}). Upgrade to Pro for unlimited bookings.",
                    "details": {
                        "current_tier": user.subscription_tier,
                        "bookings_used": user.bookings_used_this_month,
                        "booking_limit": user.booking_limit,
                    },
                    "upgrade_url": "/dashboard/billing",
                }
            },
        )


def _check_db_conflict(db: Session, user_id, start: datetime, end: datetime, exclude_id=None) -> bool:
    q = db.query(Booking).filter(
        Booking.user_id == user_id,
        Booking.status == "confirmed",
        Booking.start_time < end,
        Booking.end_time > start,
    )
    if exclude_id:
        q = q.filter(Booking.id != exclude_id)
    return q.first() is not None


@router.get("")
def list_bookings(
    status: Optional[str] = Query(None),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    q = db.query(Booking).filter(Booking.user_id == current_user.id)
    if status:
        q = q.filter(Booking.status == status)
    if start_date:
        q = q.filter(Booking.start_time >= datetime.combine(start_date, datetime.min.time()))
    if end_date:
        q = q.filter(Booking.start_time <= datetime.combine(end_date, datetime.max.time()))
    total = q.count()
    rows = q.order_by(Booking.start_time.desc()).offset((page - 1) * limit).limit(limit).all()
    return {
        "bookings": [BookingOut.model_validate(b).model_dump(mode="json") for b in rows],
        "total": total,
        "page": page,
        "limit": limit,
    }


@router.post("")
async def create_booking(body: BookingCreate, bg_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.booking_slug == body.user_slug).first()
    if not user:
        raise HTTPException(404, "User not found")

    _ensure_quota(user)

    # Booking wall-clock time is ALWAYS the HOST's local time. The client posts a
    # naive host-local slot string copied from /public/availability; any offset is
    # stripped so a mislabelled payload cannot shift the appointment.
    start_naive = body.start_time.replace(tzinfo=None) if body.start_time.tzinfo else body.start_time
    end_naive = start_naive + timedelta(minutes=body.duration_minutes)

    # "Is this in the past?" must be judged in the HOST's timezone. start_naive is
    # host-local wall clock, so comparing it to utcnow() rejected every slot inside
    # the current UTC offset — the next four hours of the day for America/New_York.
    host_now = datetime.now(busy_times.host_zone(user.timezone)).replace(tzinfo=None)
    if start_naive < host_now - timedelta(minutes=5):
        raise HTTPException(400, "That time has already passed")

    if _check_db_conflict(db, user.id, start_naive, end_naive):
        raise HTTPException(409, "Time slot already booked")

    # Safety net. The availability page now subtracts the host's real calendar,
    # but a stale page — or any direct API caller — can still post a slot that
    # collides with an appointment already on it. Re-check against the live
    # calendar at commit time. external_busy_periods never raises, so a calendar
    # outage degrades to the DB-only check rather than blocking all bookings.
    if busy_times.overlaps(
        start_naive,
        end_naive,
        await busy_times.external_busy_periods(db, user, start_naive, end_naive),
    ):
        raise HTTPException(409, "That time is no longer available")

    booking = Booking(
        user_id=user.id,
        attendee_name=body.attendee_name,
        attendee_email=body.attendee_email,
        attendee_phone=body.attendee_phone,
        start_time=start_naive,
        end_time=end_naive,
        duration_minutes=body.duration_minutes,
        # Canonical: a booking has exactly ONE timezone — the host's. Never trust
        # the client's zone. A guest booking from another timezone used to stamp
        # the browser's zone onto a host-local wall time, which shifted the
        # appointment, the Google Calendar event and the confirmation email by
        # whatever the offset between the two zones happened to be.
        timezone=user.timezone,
        notes=body.notes,
        status="confirmed",
    )
    db.add(booking)
    db.flush()

    primary = db.query(CalendarConnection).filter(
        CalendarConnection.user_id == user.id,
        CalendarConnection.is_primary == True,
        CalendarConnection.is_active == True,
    ).first()

    calendar_event_created = False
    if primary and primary.provider == "google":
        try:
            event = await google_calendar.create_event(primary, booking, db)
            booking.calendar_event_id = event.get("id")
            booking.calendar_provider = "google"
            calendar_event_created = True
        except Exception as e:
            # Don't fail the booking if calendar push fails — log and continue.
            import logging; logging.getLogger(__name__).error(f"Calendar event create failed: {e}")
    elif primary and primary.provider == "microsoft":
        try:
            event = await microsoft_calendar.create_event(primary, booking, db)
            booking.calendar_event_id = event.get("id")
            booking.calendar_provider = "microsoft"
            calendar_event_created = True
        except Exception as e:
            import logging; logging.getLogger(__name__).error(f"Microsoft calendar event create failed: {e}")

    user.bookings_used_this_month = (user.bookings_used_this_month or 0) + 1
    db.commit()
    db.refresh(booking)

    bg_tasks.add_task(email_service.send_booking_confirmation,
        booking.attendee_email,
        booking.attendee_name,
        user.full_name or "your host",
        booking.start_time,
        booking.timezone,
        booking.duration_minutes,
        booking.notes,
        booking.id)
    bg_tasks.add_task(email_service.send_owner_notification,
        user.email,
        user.full_name or user.email,
        booking.attendee_name,
        booking.start_time,
        booking.timezone,
        booking.duration_minutes,
        booking.attendee_email,
        booking.attendee_phone,
        booking.notes)

    return {
        "id": str(booking.id),
        "booking_url": f"/booking/{booking.id}",
        "calendar_event_created": calendar_event_created,
        "confirmation_email_sent": True,
        "owner_notified": True,
    }


@router.get("/{booking_id}")
def get_booking(
    booking_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    b = db.query(Booking).filter(
        Booking.id == uuid.UUID(booking_id),
        Booking.user_id == current_user.id,
    ).first()
    if not b:
        raise HTTPException(404, "Booking not found")
    return BookingOut.model_validate(b).model_dump(mode="json")


@router.patch("/{booking_id}")
async def update_booking(
    booking_id: str,
    body: BookingUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    b = db.query(Booking).filter(
        Booking.id == uuid.UUID(booking_id),
        Booking.user_id == current_user.id,
    ).first()
    if not b:
        raise HTTPException(404, "Booking not found")
    if body.start_time:
        new_start = body.start_time.replace(tzinfo=None) if body.start_time.tzinfo else body.start_time
        new_end = new_start + timedelta(minutes=b.duration_minutes)
        if _check_db_conflict(db, current_user.id, new_start, new_end, exclude_id=b.id):
            raise HTTPException(409, "Time slot already booked")
        b.start_time = new_start
        b.end_time = new_end
    if body.notes is not None:
        b.notes = body.notes
    db.commit()
    db.refresh(b)
    return BookingOut.model_validate(b).model_dump(mode="json")


@router.delete("/{booking_id}")
async def cancel_booking(
    booking_id: str,
    body: BookingCancel = BookingCancel(),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    b = db.query(Booking).filter(
        Booking.id == uuid.UUID(booking_id),
        Booking.user_id == current_user.id,
    ).first()
    if not b:
        raise HTTPException(404, "Booking not found")
    b.status = "cancelled"
    b.cancelled_at = datetime.utcnow()
    b.cancellation_reason = body.cancellation_reason

    if b.calendar_event_id and b.calendar_provider in ("google", "microsoft"):
        primary = db.query(CalendarConnection).filter(
            CalendarConnection.user_id == current_user.id,
            CalendarConnection.is_primary == True,
        ).first()
        if primary:
            try:
                if b.calendar_provider == "google":
                    await google_calendar.delete_event(primary, b.calendar_event_id, db)
                elif b.calendar_provider == "microsoft":
                    await microsoft_calendar.delete_event(primary, b.calendar_event_id, db)
            except Exception:
                pass
    db.commit()
    return {"success": True}


@router.post("/{booking_id}/meeting-link")
async def attach_meeting_link(
    booking_id: str,
    request: Request,
    x_otionmeet_secret: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    """Attach an OtionMeet join link to a confirmed booking (server-to-server).

    Called by OtionMeet's backend (`POST /api/schedule`) after it creates the
    room, so the attendee's calendar invite carries the working join link.
    Mirrors the Vapi webhook auth: a shared secret header, not a user JWT.

    Body: {"meeting_link": "https://meet.otion.solutions/rooms/<room>"}
    Updates the booking row AND PATCHes the Google/Microsoft event (with
    sendUpdates=all, so the attendee receives the updated invite re-notice).
    """
    expected = settings.OTIONMEET_WEBHOOK_SECRET
    if not expected or x_otionmeet_secret != expected:
        raise HTTPException(401, "Invalid or missing OtionMeet secret")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON body")
    meeting_link = (body or {}).get("meeting_link")
    if not isinstance(meeting_link, str) or not meeting_link.strip():
        raise HTTPException(400, "Missing meeting_link")
    meeting_link = meeting_link.strip()
    if not meeting_link.startswith(("https://", "http://")):
        raise HTTPException(400, "meeting_link must be an absolute URL")

    try:
        b = db.query(Booking).filter(Booking.id == uuid.UUID(booking_id)).first()
    except ValueError:
        raise HTTPException(404, "Booking not found")
    if not b:
        raise HTTPException(404, "Booking not found")
    if b.status != "confirmed":
        raise HTTPException(409, "Booking is not confirmed")

    b.meeting_link = meeting_link

    event_updated = False
    owner = db.query(User).filter(User.id == b.user_id).first()
    if owner:
        primary = db.query(CalendarConnection).filter(
            CalendarConnection.user_id == owner.id,
            CalendarConnection.is_primary == True,
            CalendarConnection.is_active == True,
        ).first()
        if primary and b.calendar_event_id:
            # The join link rides in the event description/body. Google is the
            # production path (eric's profile); Microsoft is best-effort and its
            # update_event reads booking.notes, so fold the link into notes there.
            # Guard on the SPECIFIC link (replace a prior link if changed) —
            # matching only the word "OtionMeet" left a stale old link in the
            # event when a new room was attached (booking row vs event drifted).
            try:
                if b.calendar_provider == "google":
                    description = b.notes or ""
                    import re as _re
                    cleaned = _re.sub(r"\n?\n?Join via OtionMeet: \S+", "", description)
                    join_note = f"{cleaned.rstrip()}\n\nJoin via OtionMeet: {meeting_link}"
                    await google_calendar.update_event(
                        primary, b.calendar_event_id, {"description": join_note}, db
                    )
                    event_updated = True
                elif b.calendar_provider == "microsoft":
                    old_notes = b.notes or ""
                    if "OtionMeet" not in old_notes:
                        b.notes = f"{old_notes}\n\nJoin via OtionMeet: {meeting_link}"
                    await microsoft_calendar.update_event(primary, b.calendar_event_id, b, db)
                    event_updated = True
            except Exception as e:
                import logging
                logging.getLogger(__name__).error(f"Meeting-link calendar update failed: {e}")

    db.commit()
    db.refresh(b)
    return {
        "success": True,
        "booking_id": str(b.id),
        "meeting_link": b.meeting_link,
        "calendar_event_updated": event_updated,
    }


@router.post("/{booking_id}/create-otionmeet-link")
async def create_otionmeet_link(
    booking_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Dashboard action: create an OtionMeet meeting for this confirmed booking.

    Owner-authenticated (dashboard JWT). Calls OtionMeet's /api/schedule with
    the shared-secret header (NOT the host key — it never lives in a frontend),
    which creates the room and attaches the link to this booking's calendar
    event in one round trip. Returns the link to display + copy.
    """
    try:
        b = db.query(Booking).filter(
            Booking.id == uuid.UUID(booking_id),
            Booking.user_id == current_user.id,
        ).first()
    except ValueError:
        raise HTTPException(404, "Booking not found")
    if not b:
        raise HTTPException(404, "Booking not found")
    if b.status != "confirmed":
        raise HTTPException(409, "Booking is not confirmed")
    if b.meeting_link:
        # Already created — return the existing link rather than minting a new room.
        return {"success": True, "meeting_link": b.meeting_link, "reused": True}

    secret = settings.OTIONMEET_WEBHOOK_SECRET
    om_url = settings.OTIONMEET_SCHEDULE_URL
    if not secret or not om_url:
        raise HTTPException(500, "OtionMeet integration not configured")
    if not current_user.full_name:
        raise HTTPException(500, "Missing owner name")

    import httpx
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                om_url,
                headers={
                    "Content-Type": "application/json",
                    "X-OtionMeet-Secret": secret,
                },
                json={
                    "title": f"Booking with {b.attendee_name}",
                    "bookingId": str(b.id),
                },
            )
            if resp.status_code != 200:
                raise HTTPException(502, f"OtionMeet schedule failed ({resp.status_code})")
            data = resp.json()
    except HTTPException:
        raise
    except Exception as e:
        logging.getLogger(__name__).error(f"OtionMeet create failed: {e}")
        raise HTTPException(502, "Could not reach OtionMeet")

    db.refresh(b)
    link = b.meeting_link or data.get("joinLink")
    if link and not link.startswith("http"):
        link = f"{settings.OTIONMEET_PUBLIC_URL.rstrip('/')}{link}"
    return {
        "success": True,
        "meeting_link": link,
        "room_name": data.get("roomName"),
        "booking_attached": data.get("bookingAttached", False),
        "reused": False,
    }

