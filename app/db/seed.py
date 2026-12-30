from __future__ import annotations

import asyncio
import hashlib
import secrets
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    Booking,
    BusinessHour,
    Plan,
    Resource,
    Service,
    Tenant,
    User,
)
from app.db.session import AsyncSessionLocal


def make_placeholder_password_hash() -> str:
    """Create a random unusable dev hash (real auth passwords are set in Phase 3)."""
    salt = secrets.token_bytes(16)
    secret = secrets.token_urlsafe(24).encode("utf-8")
    digest = hashlib.scrypt(secret, salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


PLANS_DATA: list[dict[str, Any]] = [
    {
        "slug": "starter",
        "name": "Starter",
        "max_resources": 1,
        "monthly_booking_limit": 100,
        "entitlements": {
            "tools": ["list_services", "check_availability", "create_booking"],
            "custom_intake": False,
            "custom_persona": False,
            "channels": ["web_chat"],
        },
    },
    {
        "slug": "pro",
        "name": "Pro",
        "max_resources": 10,
        "monthly_booking_limit": 1000,
        "entitlements": {
            "tools": [
                "list_services",
                "check_availability",
                "create_booking",
                "reschedule_booking",
                "cancel_booking",
            ],
            "custom_intake": True,
            "custom_persona": True,
            "channels": ["web_chat", "browser_voice"],
        },
    },
    {
        "slug": "enterprise",
        "name": "Enterprise",
        "max_resources": 999,
        "monthly_booking_limit": 100000,
        "entitlements": {
            "tools": [
                "list_services",
                "check_availability",
                "create_booking",
                "reschedule_booking",
                "cancel_booking",
                "webhook_dispatch",
            ],
            "custom_intake": True,
            "custom_persona": True,
            "channels": ["web_chat", "browser_voice", "phone"],
        },
    },
]


TENANTS_DATA: list[dict[str, Any]] = [
    {
        "slug": "brightsmile-dental",
        "name": "BrightSmile Dental Clinic",
        "industry": "dental",
        "timezone": "Asia/Manila",
        "plan_slug": "pro",
        "persona_prompt": (
            "You are the warm, reassuring receptionist for BrightSmile Dental Clinic. "
            "Always confirm the patient's full date, time, dentist, and HMO status before booking. "
            "Never provide medical diagnoses or treatment guarantees."
        ),
        "intake_fields": [
            {"key": "is_new_patient", "label": "New or returning patient?", "type": "boolean", "required": True},
            {"key": "hmo_provider", "label": "HMO provider (if any)", "type": "text", "required": False},
            {"key": "pain_or_symptoms", "label": "Any pain or symptoms?", "type": "text", "required": False},
        ],
        "users": [
            {"email": "owner@brightsmile.local", "role": "tenant_owner"},
            {"email": "desk@brightsmile.local", "role": "tenant_staff"},
        ],
        "resources": [
            {"name": "Dr. Cruz", "resource_type": "dentist"},
            {"name": "Dr. Reyes", "resource_type": "dentist"},
        ],
        "services": [
            {
                "name": "Oral Prophylaxis",
                "duration_minutes": 45,
                "price_cents": 150000,
                "description": "Routine dental cleaning and checkup.",
            },
            {
                "name": "Tooth Extraction",
                "duration_minutes": 60,
                "price_cents": 250000,
                "description": "Simple tooth extraction consultation and procedure.",
            },
            {
                "name": "Root Canal",
                "duration_minutes": 90,
                "price_cents": 600000,
                "description": "Endodontic root canal session.",
            },
        ],
        "hours": {"days": range(6), "open": time(9, 0), "close": time(17, 0)},
        "sample_booking": {
            "resource_name": "Dr. Cruz",
            "service_name": "Oral Prophylaxis",
            "local_hour": 10,
            "local_minute": 0,
            "customer_name": "Maria Santos",
            "customer_contact": "0917-000-0101",
            "custom_details": {
                "is_new_patient": True,
                "hmo_provider": "Maxicare",
                "pain_or_symptoms": "Routine cleaning",
            },
        },
    },
    {
        "slug": "rapid-wrench",
        "name": "RapidWrench Auto Care",
        "industry": "auto_repair",
        "timezone": "Asia/Manila",
        "plan_slug": "starter",
        "persona_prompt": (
            "You are the concise, helpful service desk assistant for RapidWrench Auto Care. "
            "Confirm the exact date, time, and service before finalizing a bay slot."
        ),
        "intake_fields": [],
        "users": [
            {"email": "owner@rapidwrench.local", "role": "tenant_owner"},
        ],
        "resources": [
            {"name": "Bay #1 (Quick Lube)", "resource_type": "bay"},
        ],
        "services": [
            {
                "name": "Oil Change",
                "duration_minutes": 30,
                "price_cents": 180000,
                "description": "Engine oil and filter replacement.",
            },
            {
                "name": "Brake Inspection",
                "duration_minutes": 60,
                "price_cents": 120000,
                "description": "Pad, rotor, and brake fluid check.",
            },
            {
                "name": "Full PMS",
                "duration_minutes": 120,
                "price_cents": 550000,
                "description": "Preventive maintenance service across key systems.",
            },
        ],
        "hours": {"days": range(6), "open": time(8, 0), "close": time(18, 0)},
        "sample_booking": {
            "resource_name": "Bay #1 (Quick Lube)",
            "service_name": "Brake Inspection",
            "local_hour": 14,
            "local_minute": 0,
            "customer_name": "Carlo Mendoza",
            "customer_contact": "0918-000-0202",
            "custom_details": {},
        },
    },
]


def next_business_day(tz: ZoneInfo) -> datetime:
    """Return tomorrow at midnight in the tenant timezone, skipping Sunday."""
    today = datetime.now(tz).date()
    candidate = today + timedelta(days=1)
    if candidate.weekday() == 6:  # Sunday
        candidate += timedelta(days=1)
    return datetime(candidate.year, candidate.month, candidate.day, tzinfo=tz)


async def upsert_plans(session: AsyncSession) -> dict[str, Plan]:
    plans_by_slug: dict[str, Plan] = {}
    for data in PLANS_DATA:
        result = await session.execute(select(Plan).where(Plan.slug == data["slug"]))
        plan = result.scalar_one_or_none()
        if plan is None:
            plan = Plan(**data)
            session.add(plan)
            await session.flush()
        plans_by_slug[plan.slug] = plan
    return plans_by_slug


async def seed_platform_admin(session: AsyncSession) -> None:
    email = "admin@tono.local"
    result = await session.execute(select(User).where(User.email == email))
    if result.scalar_one_or_none() is None:
        session.add(
            User(
                tenant_id=None,
                email=email,
                password_hash=make_placeholder_password_hash(),
                role="platform_admin",
                is_active=True,
            )
        )


async def seed_tenant(session: AsyncSession, data: dict[str, Any], plan: Plan) -> None:
    result = await session.execute(select(Tenant).where(Tenant.slug == data["slug"]))
    tenant = result.scalar_one_or_none()
    if tenant is None:
        tenant = Tenant(
            slug=data["slug"],
            name=data["name"],
            industry=data["industry"],
            timezone=data["timezone"],
            plan_id=plan.id,
            persona_prompt=data["persona_prompt"],
            intake_fields=data["intake_fields"],
            feature_overrides={},
            is_active=True,
        )
        session.add(tenant)
        await session.flush()

    for user_data in data["users"]:
        existing_user = await session.execute(select(User).where(User.email == user_data["email"]))
        if existing_user.scalar_one_or_none() is None:
            session.add(
                User(
                    tenant_id=tenant.id,
                    email=user_data["email"],
                    password_hash=make_placeholder_password_hash(),
                    role=user_data["role"],
                    is_active=True,
                )
            )

    resources_by_name: dict[str, Resource] = {}
    for res_data in data["resources"]:
        existing_res = await session.execute(
            select(Resource).where(
                Resource.tenant_id == tenant.id,
                Resource.name == res_data["name"],
            )
        )
        resource = existing_res.scalar_one_or_none()
        if resource is None:
            resource = Resource(tenant_id=tenant.id, **res_data)
            session.add(resource)
            await session.flush()
        resources_by_name[resource.name] = resource

    services_by_name: dict[str, Service] = {}
    for svc_data in data["services"]:
        existing_svc = await session.execute(
            select(Service).where(
                Service.tenant_id == tenant.id,
                Service.name == svc_data["name"],
            )
        )
        service = existing_svc.scalar_one_or_none()
        if service is None:
            service = Service(tenant_id=tenant.id, **svc_data)
            session.add(service)
            await session.flush()
        services_by_name[service.name] = service

    existing_hours = await session.execute(
        select(BusinessHour.id).where(BusinessHour.tenant_id == tenant.id).limit(1)
    )
    if existing_hours.scalar_one_or_none() is None:
        hours_cfg = data["hours"]
        for day in hours_cfg["days"]:
            session.add(
                BusinessHour(
                    tenant_id=tenant.id,
                    resource_id=None,
                    day_of_week=day,
                    open_time=hours_cfg["open"],
                    close_time=hours_cfg["close"],
                )
            )

    existing_booking = await session.execute(
        select(Booking.id).where(Booking.tenant_id == tenant.id).limit(1)
    )
    if existing_booking.scalar_one_or_none() is None:
        sample = data["sample_booking"]
        resource = resources_by_name[sample["resource_name"]]
        service = services_by_name[sample["service_name"]]
        tz = ZoneInfo(tenant.timezone)
        day_start = next_business_day(tz)
        start_local = day_start.replace(hour=sample["local_hour"], minute=sample["local_minute"])
        end_local = start_local + timedelta(minutes=service.duration_minutes)

        session.add(
            Booking(
                tenant_id=tenant.id,
                resource_id=resource.id,
                service_id=service.id,
                customer_name=sample["customer_name"],
                customer_contact=sample["customer_contact"],
                time_range=Range(
                    start_local.astimezone(UTC),
                    end_local.astimezone(UTC),
                    bounds="[)",
                ),
                status="confirmed",
                custom_details=sample["custom_details"],
            )
        )


async def seed_all() -> None:
    async with AsyncSessionLocal() as session, session.begin():
        plans_by_slug = await upsert_plans(session)
        await seed_platform_admin(session)
        for tenant_data in TENANTS_DATA:
            await seed_tenant(session, tenant_data, plans_by_slug[tenant_data["plan_slug"]])
    print("Seed complete: 3 plans, 1 platform admin, 2 demo businesses.")


if __name__ == "__main__":
    asyncio.run(seed_all())
