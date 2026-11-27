"""Serialize per-job contact writes and enforce the requested exact target."""
from __future__ import annotations

import threading
import time
from functools import wraps

from django.db import transaction
from django.db import OperationalError, connections

from .models import JobContact, SearchJob
from .normalization import normalize_phone

_locks_guard = threading.Lock()
_job_locks: dict[int, threading.RLock] = {}


def job_lock(job_id: int) -> threading.RLock:
    with _locks_guard:
        return _job_locks.setdefault(int(job_id), threading.RLock())


def serialized_job_write(func):
    @wraps(func)
    def wrapped(job, *args, **kwargs):
        with job_lock(job.pk):
            for attempt in range(5):
                try:
                    return func(job, *args, **kwargs)
                except OperationalError as exc:
                    connection = connections["default"]
                    is_sqlite_lock = connection.vendor == "sqlite" and any(
                        marker in str(exc).lower() for marker in ("locked", "busy")
                    )
                    if not is_sqlite_lock or attempt == 4:
                        raise
                    connection.close()
                    time.sleep(0.05 * (attempt + 1))
    return wrapped


def persist_job_contact(job, number, *, source_name, defaults=None):
    """Return (contact, created); refuse new rows after the per-job target."""
    canonical = normalize_phone(number)
    if len(canonical) != 11 or not canonical.startswith("09"):
        return None, False
    defaults = dict(defaults or {})
    defaults["source_name"] = source_name
    with job_lock(job.pk):
        for attempt in range(5):
            try:
                with transaction.atomic():
                    current = SearchJob.objects.select_for_update().get(pk=job.pk)
                    existing = JobContact.objects.filter(
                        search_job=current, normalized_number=canonical
                    ).first()
                    if existing:
                        contact, _created = JobContact.objects.get_or_create(
                            search_job=current, normalized_number=canonical, defaults=defaults
                        )
                        return contact, False
                    if JobContact.objects.filter(search_job=current).count() >= current.requested_phone_count:
                        return None, False
                    return JobContact.objects.get_or_create(
                        search_job=current, normalized_number=canonical, defaults=defaults
                    )
            except OperationalError as exc:
                connection = connections["default"]
                is_sqlite_lock = connection.vendor == "sqlite" and any(
                    marker in str(exc).lower() for marker in ("locked", "busy")
                )
                if not is_sqlite_lock or attempt == 4:
                    raise
                connection.close()
                time.sleep(0.05 * (attempt + 1))
