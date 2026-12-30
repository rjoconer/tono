from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import Booking, BusinessHour, Resource, Service, Tenant


class SchedulingError(Exception):
    """Base error for scheduling operations."""


class NotFoundError(SchedulingError):
    """Raised when a tenant, resource, service, or booking cannot be found."""


class SlotUnavailableError(SchedulingError):
    """Raised when a requested time slot is outside hours, in the past, or already booked."""


class BookingQuotaExceededError(SchedulingError):
    """Raised when a tenant reaches its plan's monthly confirmed booking limit."""


@dataclass(frozen=True)
class AvailableSlot:
    resource_id: uuid.UUID
    resource_name: str
    start_local: datetime
    end_local: datetime


def _resolve_windows_for_resource(
    hours: list[BusinessHour],
    resource_id: uuid.UUID,
    target_date: date,
    tz: ZoneInfo,
) -> list[tuple[datetime, datetime]]:
    """Use resource-specific hours if present; otherwise fall back to tenant-wide hours."""
    specific = [h for h in hours if h.resource_id == resource_id]
    chosen = specific if specific else [h for h in hours if h.resource_id is None]

    windows = [
        (
            datetime.combine(target_date, h.open_time, tzinfo=tz),
            datetime.combine(target_date, h.close_time, tzinfo=tz),
        )
        for h in chosen
    ]
    return sorted(windows, key=lambda pair: pair[0])


def _localize(dt: datetime, tz: ZoneInfo) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


async def get_available_slots(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    service_id: uuid.UUID,
    target_date: date,
    resource_id: uuid.UUID | None = None,
    step_minutes: int = 30,
    include_past: bool = False,
) -> list[AvailableSlot]:
    """Return all open local start/end slots for a service on a given date."""
    if step_minutes <= 0:
        raise ValueError("step_minutes must be positive")

    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == tenant_id))
    ).scalar_one_or_none()
    if tenant is None:
        raise NotFoundError("Tenant not found.")
    tz = ZoneInfo(tenant.timezone)

    service = (
        await session.execute(
            select(Service).where(
                Service.id == service_id,
                Service.tenant_id == tenant_id,
                Service.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()
    if service is None:
        raise NotFoundError("Active service not found.")

    res_query = select(Resource).where(
        Resource.tenant_id == tenant_id,
        Resource.is_active.is_(True),
    )
    if resource_id is not None:
        res_query = res_query.where(Resource.id == resource_id)
    resources = list((await session.execute(res_query.order_by(Resource.name))).scalars().all())
    if not resources:
        return []

    resource_ids = [r.id for r in resources]
    hours = list(
        (
            await session.execute(
                select(BusinessHour).where(
                    BusinessHour.tenant_id == tenant_id,
                    BusinessHour.day_of_week == target_date.weekday(),
                    or_(
                        BusinessHour.resource_id.is_(None),
                        BusinessHour.resource_id.in_(resource_ids),
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    if not hours:
        return []

    day_start_local = datetime(target_date.year, target_date.month, target_date.day, tzinfo=tz)
    day_end_local = day_start_local + timedelta(days=1)
    day_range_utc = Range(
        day_start_local.astimezone(UTC),
        day_end_local.astimezone(UTC),
        bounds="[)",
    )

    confirmed = list(
        (
            await session.execute(
                select(Booking).where(
                    Booking.tenant_id == tenant_id,
                    Booking.resource_id.in_(resource_ids),
                    Booking.status == "confirmed",
                    Booking.time_range.op("&&")(day_range_utc),
                )
            )
        )
        .scalars()
        .all()
    )

    booked_by_resource: dict[uuid.UUID, list[tuple[datetime, datetime]]] = {
        rid: [] for rid in resource_ids
    }
    for booking in confirmed:
        booked_by_resource[booking.resource_id].append(
            (
                booking.time_range.lower.astimezone(UTC),
                booking.time_range.upper.astimezone(UTC),
            )
        )

    duration = timedelta(minutes=service.duration_minutes)
    step = timedelta(minutes=step_minutes)
    now_utc = datetime.now(UTC)
    slots: list[AvailableSlot] = []

    for res in resources:
        windows = _resolve_windows_for_resource(hours, res.id, target_date, tz)
        existing = booked_by_resource[res.id]

        for window_start, window_end in windows:
            cursor = window_start
            while cursor + duration <= window_end:
                slot_end = cursor + duration
                start_utc = cursor.astimezone(UTC)
                end_utc = slot_end.astimezone(UTC)

                if include_past or start_utc >= now_utc:
                    overlaps = any(
                        start_utc < b_end and b_start < end_utc for b_start, b_end in existing
                    )
                    if not overlaps:
                        slots.append(
                            AvailableSlot(
                                resource_id=res.id,
                                resource_name=res.name,
                                start_local=cursor,
                                end_local=slot_end,
                            )
                        )
                cursor += step

    return slots


async def create_booking(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    resource_id: uuid.UUID,
    service_id: uuid.UUID,
    start_local: datetime,
    customer_name: str,
    customer_contact: str,
    custom_details: dict[str, Any] | None = None,
) -> Booking:
    """Validate hours and monthly quota, then insert a booking protected by excl_bookings_no_overlap."""
    tenant = (
        await session.execute(
            select(Tenant).options(selectinload(Tenant.plan)).where(Tenant.id == tenant_id)
        )
    ).scalar_one_or_none()
    if tenant is None:
        raise NotFoundError("Tenant not found.")
    tz = ZoneInfo(tenant.timezone)

    resource = (
        await session.execute(
            select(Resource).where(
                Resource.id == resource_id,
                Resource.tenant_id == tenant_id,
                Resource.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()
    if resource is None:
        raise NotFoundError("Active resource not found.")

    service = (
        await session.execute(
            select(Service).where(
                Service.id == service_id,
                Service.tenant_id == tenant_id,
                Service.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()
    if service is None:
        raise NotFoundError("Active service not found.")

    start_dt = _localize(start_local, tz)
    end_dt = start_dt + timedelta(minutes=service.duration_minutes)

    hours = list(
        (
            await session.execute(
                select(BusinessHour).where(
                    BusinessHour.tenant_id == tenant_id,
                    BusinessHour.day_of_week == start_dt.weekday(),
                    or_(
                        BusinessHour.resource_id.is_(None),
                        BusinessHour.resource_id == resource_id,
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    windows = _resolve_windows_for_resource(hours, resource_id, start_dt.date(), tz)
    fits_in_hours = any(w_start <= start_dt and end_dt <= w_end for w_start, w_end in windows)
    if not fits_in_hours:
        raise SlotUnavailableError("Requested time falls outside business hours.")

    # Enforce monthly confirmed booking quota from the tenant's plan
    month_start_local = datetime(start_dt.year, start_dt.month, 1, tzinfo=tz)
    if start_dt.month == 12:
        next_month_local = datetime(start_dt.year + 1, 1, 1, tzinfo=tz)
    else:
        next_month_local = datetime(start_dt.year, start_dt.month + 1, 1, tzinfo=tz)

    confirmed_count = (
        await session.execute(
            select(func.count(Booking.id)).where(
                Booking.tenant_id == tenant_id,
                Booking.status == "confirmed",
                func.lower(Booking.time_range) >= month_start_local.astimezone(UTC),
                func.lower(Booking.time_range) < next_month_local.astimezone(UTC),
            )
        )
    ).scalar_one()
    if confirmed_count >= tenant.plan.monthly_booking_limit:
        raise BookingQuotaExceededError("Monthly confirmed booking quota reached for this plan.")

    booking = Booking(
        tenant_id=tenant_id,
        resource_id=resource_id,
        service_id=service_id,
        customer_name=customer_name.strip(),
        customer_contact=customer_contact.strip(),
        time_range=Range(
            start_dt.astimezone(UTC),
            end_dt.astimezone(UTC),
            bounds="[)",
        ),
        status="confirmed",
        custom_details=custom_details or {},
    )

    try:
        # Savepoint keeps the outer transaction healthy if the GiST constraint fires
        async with session.begin_nested():
            session.add(booking)
            await session.flush()
    except IntegrityError as exc:
        sqlstate = getattr(exc.orig, "sqlstate", None)
        if sqlstate == "23P01" or "excl_bookings_no_overlap" in str(exc):
            raise SlotUnavailableError(
                "That time slot was just booked. Please pick another time."
            ) from exc
        raise

    return booking


async def cancel_booking(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    booking_id: uuid.UUID,
    customer_contact: str,
) -> Booking:
    """Verify customer contact and cancel a confirmed booking, freeing the slot."""
    booking = (
        await session.execute(
            select(Booking).where(
                Booking.id == booking_id,
                Booking.tenant_id == tenant_id,
            )
        )
    ).scalar_one_or_none()
    if booking is None:
        raise NotFoundError("Booking not found.")
    if booking.customer_contact.strip().lower() != customer_contact.strip().lower():
        raise NotFoundError("Booking not found for that contact.")

    booking.status = "cancelled"
    await session.flush()
    return booking
