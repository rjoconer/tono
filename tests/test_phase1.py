from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.exc import DBAPIError

from app.db.models import Booking, Resource, Service, Tenant
from app.db.session import AsyncSessionLocal, engine, tenant_session
from app.services.scheduling import (
    SlotUnavailableError,
    cancel_booking,
    create_booking,
    get_available_slots,
)


def future_monday(tz_name: str = "Asia/Manila") -> date:
    """Pick a Monday at least 30 days ahead so tests never collide with seeded rows."""
    today = datetime.now(ZoneInfo(tz_name)).date()
    candidate = today + timedelta(days=30)
    days_until_monday = (0 - candidate.weekday()) % 7
    return candidate + timedelta(days=days_until_monday)


@pytest.fixture(autouse=True)
async def dispose_pool_after_test():
    """Keep asyncpg/psycopg pooled connections scoped cleanly to each test event loop."""
    yield
    await engine.dispose()


async def _load_demo_context() -> dict[str, object]:
    async with AsyncSessionLocal() as session:
        bright = (
            await session.execute(select(Tenant).where(Tenant.slug == "brightsmile-dental"))
        ).scalar_one()
        rapid = (
            await session.execute(select(Tenant).where(Tenant.slug == "rapid-wrench"))
        ).scalar_one()
        dr_cruz = (
            await session.execute(
                select(Resource).where(
                    Resource.tenant_id == bright.id, Resource.name == "Dr. Cruz"
                )
            )
        ).scalar_one()
        cleaning = (
            await session.execute(
                select(Service).where(
                    Service.tenant_id == bright.id, Service.name == "Oral Prophylaxis"
                )
            )
        ).scalar_one()
        root_canal = (
            await session.execute(
                select(Service).where(
                    Service.tenant_id == bright.id, Service.name == "Root Canal"
                )
            )
        ).scalar_one()
        return {
            "bright_id": bright.id,
            "rapid_id": rapid.id,
            "dr_cruz_id": dr_cruz.id,
            "cleaning_id": cleaning.id,
            "root_canal_id": root_canal.id,
        }


async def _cleanup_test_bookings(day: date, tz_name: str = "Asia/Manila") -> None:
    tz = ZoneInfo(tz_name)
    start_utc = datetime(day.year, day.month, day.day, tzinfo=tz).astimezone(UTC)
    end_utc = start_utc + timedelta(days=1)
    async with AsyncSessionLocal() as session, session.begin():
        await session.execute(
            delete(Booking).where(
                Booking.customer_contact.like("0999-%"),
                Booking.time_range.op("&&")(Range(start_utc, end_utc, bounds="[)")),
            )
        )


async def test_rls_blocks_cross_tenant_reads() -> None:
    ctx = await _load_demo_context()

    async with tenant_session(ctx["bright_id"]) as ts:
        bright_rows = list((await ts.execute(select(Booking.customer_name))).scalars().all())
    async with tenant_session(ctx["rapid_id"]) as ts:
        rapid_rows = list((await ts.execute(select(Booking.customer_name))).scalars().all())

    assert "Maria Santos" in bright_rows
    assert "Carlo Mendoza" not in bright_rows
    assert "Carlo Mendoza" in rapid_rows
    assert "Maria Santos" not in rapid_rows


async def test_rls_blocks_cross_tenant_insert() -> None:
    ctx = await _load_demo_context()

    with pytest.raises(DBAPIError) as exc_info:
        async with tenant_session(ctx["bright_id"]) as ts:
            ts.add(
                Resource(
                    tenant_id=ctx["rapid_id"],  # Mismatched tenant!
                    name="Unauthorized Bay",
                    resource_type="bay",
                )
            )
            await ts.flush()

    assert "row-level security" in str(exc_info.value).lower()


async def test_closing_time_overflow_blocked() -> None:
    ctx = await _load_demo_context()
    test_day = future_monday()
    tz = ZoneInfo("Asia/Manila")

    async with tenant_session(ctx["bright_id"]) as ts:
        slots = await get_available_slots(
            ts,
            tenant_id=ctx["bright_id"],
            service_id=ctx["root_canal_id"],  # 90 minutes; clinic closes at 17:00
            target_date=test_day,
            resource_id=ctx["dr_cruz_id"],
        )

    assert len(slots) > 0
    latest_start = max(s.start_local for s in slots)
    assert (latest_start.hour, latest_start.minute) == (15, 30)

    overflow_start = datetime(test_day.year, test_day.month, test_day.day, 16, 0, tzinfo=tz)
    with pytest.raises(SlotUnavailableError):
        async with tenant_session(ctx["bright_id"]) as ts:
            await create_booking(
                ts,
                tenant_id=ctx["bright_id"],
                resource_id=ctx["dr_cruz_id"],
                service_id=ctx["root_canal_id"],
                start_local=overflow_start,
                customer_name="Late Caller",
                customer_contact="0999-000-0001",
            )


async def test_concurrent_double_booking_race_prevented() -> None:
    ctx = await _load_demo_context()
    test_day = future_monday()
    tz = ZoneInfo("Asia/Manila")
    target_start = datetime(test_day.year, test_day.month, test_day.day, 10, 0, tzinfo=tz)

    async def attempt(caller_name: str):
        async with tenant_session(ctx["bright_id"]) as ts:
            return await create_booking(
                ts,
                tenant_id=ctx["bright_id"],
                resource_id=ctx["dr_cruz_id"],
                service_id=ctx["cleaning_id"],
                start_local=target_start,
                customer_name=caller_name,
                customer_contact="0999-000-0002",
            )

    try:
        results = await asyncio.gather(
            attempt("Caller One"),
            attempt("Caller Two"),
            return_exceptions=True,
        )
        successes = [r for r in results if isinstance(r, Booking)]
        conflicts = [r for r in results if isinstance(r, SlotUnavailableError)]
        assert len(successes) == 1, f"Expected 1 success, got: {results}"
        assert len(conflicts) == 1, f"Expected 1 conflict, got: {results}"
    finally:
        await _cleanup_test_bookings(test_day)


async def test_cancelled_booking_frees_slot() -> None:
    ctx = await _load_demo_context()
    test_day = future_monday()
    tz = ZoneInfo("Asia/Manila")
    target_start = datetime(test_day.year, test_day.month, test_day.day, 11, 0, tzinfo=tz)

    try:
        async with tenant_session(ctx["bright_id"]) as ts:
            first = await create_booking(
                ts,
                tenant_id=ctx["bright_id"],
                resource_id=ctx["dr_cruz_id"],
                service_id=ctx["cleaning_id"],
                start_local=target_start,
                customer_name="First Patient",
                customer_contact="0999-000-0003",
            )
            first_id = first.id

        async with tenant_session(ctx["bright_id"]) as ts:
            slots_while_booked = await get_available_slots(
                ts,
                tenant_id=ctx["bright_id"],
                service_id=ctx["cleaning_id"],
                target_date=test_day,
                resource_id=ctx["dr_cruz_id"],
            )
        assert all(s.start_local != target_start for s in slots_while_booked)

        async with tenant_session(ctx["bright_id"]) as ts:
            cancelled = await cancel_booking(
                ts,
                tenant_id=ctx["bright_id"],
                booking_id=first_id,
                customer_contact="0999-000-0003",
            )
            assert cancelled.status == "cancelled"

        async with tenant_session(ctx["bright_id"]) as ts:
            rebooked = await create_booking(
                ts,
                tenant_id=ctx["bright_id"],
                resource_id=ctx["dr_cruz_id"],
                service_id=ctx["cleaning_id"],
                start_local=target_start,
                customer_name="Second Patient",
                customer_contact="0999-000-0004",
            )
            assert rebooked.status == "confirmed"
    finally:
        await _cleanup_test_bookings(test_day)
