"""
API route aggregation.

Collects all FastAPI routers into a single list for mounting.
"""

from __future__ import annotations

from fastapi import APIRouter

from mail_verdict.api.access_keys import me_router as access_keys_me_router
from mail_verdict.api.access_keys import router as access_keys_router
from mail_verdict.api.account_order import router as account_order_router
from mail_verdict.api.accounts import router as accounts_router
from mail_verdict.api.admin import router as admin_router
from mail_verdict.api.ai_providers import admin_router as ai_providers_admin_router
from mail_verdict.api.ai_providers import router as ai_providers_router
from mail_verdict.api.alerts import router as alerts_router
from mail_verdict.api.assistant import admin_router as assistant_admin_router
from mail_verdict.api.assistant import key_router as assistant_key_router
from mail_verdict.api.assistant import router as assistant_router
from mail_verdict.api.assistant_secrets import router as assistant_secrets_router
from mail_verdict.api.auth_config import router as auth_config_router
from mail_verdict.api.calendar_events import router as calendar_events_router
from mail_verdict.api.calendars import addressbooks_router
from mail_verdict.api.calendars import links_router as calendar_links_router
from mail_verdict.api.calendars import router as calendars_router
from mail_verdict.api.contacts import router as contacts_router
from mail_verdict.api.dav_accounts import router as dav_accounts_router
from mail_verdict.api.embeddings import router as embeddings_router
from mail_verdict.api.folder_management import folder_prefs_router
from mail_verdict.api.folder_management import router as folder_management_router
from mail_verdict.api.identities import router as identities_router
from mail_verdict.api.image_exceptions import router as image_exceptions_router
from mail_verdict.api.invitations import router as invitations_router
from mail_verdict.api.mails import account_router as mails_account_router
from mail_verdict.api.mails import router as mails_router
from mail_verdict.api.me import router as me_router
from mail_verdict.api.notifications import all_accounts_router as all_notifications_router
from mail_verdict.api.notifications import router as notifications_router
from mail_verdict.api.orders import router as orders_router
from mail_verdict.api.outbox import router as outbox_router
from mail_verdict.api.pipeline import admin_router as pipeline_admin_router
from mail_verdict.api.pipeline import router as pipeline_router
from mail_verdict.api.queues import router as queues_router
from mail_verdict.api.runs import router as runs_router
from mail_verdict.api.search import router as search_router
from mail_verdict.api.secrets import router as secrets_router
from mail_verdict.api.settings_api import router as settings_router
from mail_verdict.api.sign_ins import admin_router as sign_ins_admin_router
from mail_verdict.api.sign_ins import me_router as sign_ins_me_router
from mail_verdict.api.stats import router as stats_router
from mail_verdict.api.unified import account_router as unified_account_router
from mail_verdict.api.unified import unified_router
from mail_verdict.api.unlock import admin_router as unlock_admin_router
from mail_verdict.api.unlock import public_router as unlock_public_router
from mail_verdict.api.unlock import router as unlock_router
from mail_verdict.api.verdicts import router as verdicts_router
from mail_verdict.api.webhooks import router as webhooks_router

# Aggregate all API routers
all_routers: list[APIRouter] = [
    auth_config_router,
    me_router,
    sign_ins_me_router,
    unlock_public_router,
    unlock_router,
    unlock_admin_router,
    access_keys_me_router,
    admin_router,
    access_keys_router,
    sign_ins_admin_router,
    mails_router,
    mails_account_router,
    notifications_router,
    all_notifications_router,
    outbox_router,
    search_router,
    accounts_router,
    account_order_router,
    identities_router,
    image_exceptions_router,
    folder_management_router,
    folder_prefs_router,
    unified_account_router,
    unified_router,
    settings_router,
    secrets_router,
    webhooks_router,
    verdicts_router,
    stats_router,
    queues_router,
    embeddings_router,
    runs_router,
    pipeline_router,
    pipeline_admin_router,
    dav_accounts_router,
    calendars_router,
    calendar_links_router,
    addressbooks_router,
    contacts_router,
    calendar_events_router,
    invitations_router,
    alerts_router,
    orders_router,
    assistant_router,
    assistant_secrets_router,
    assistant_admin_router,
    assistant_key_router,
    ai_providers_router,
    ai_providers_admin_router,
]
