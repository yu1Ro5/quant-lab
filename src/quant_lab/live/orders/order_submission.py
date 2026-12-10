"""Attempt one offline order submission for an already saved intent."""

import sqlite3
from collections.abc import Callable
from enum import StrEnum
from uuid import uuid4

from .emergency_stop import EmergencyStopActive
from .order_intent import (
    OrderIntent,
    OrderIntentKey,
    OrderIntentState,
    OrderIntentStore,
    SubmissionOutcome,
    SubmissionRequest,
)


class SubmissionSkipped(StrEnum):
    NOT_SAVED = "not_saved"
    NOT_ALLOWED = "not_allowed"
    ALREADY_STARTED = "already_started"
    STORAGE_ERROR = "storage_error"
    EMERGENCY_STOP = "emergency_stop"


def submit_order(
    store: OrderIntentStore,
    key: OrderIntentKey,
    can_submit: Callable[[OrderIntent], bool],
    send: Callable[[SubmissionRequest], SubmissionOutcome],
) -> SubmissionOutcome | SubmissionSkipped:
    """Send once through the injected offline sender after the start commits.

    The sender must make a single attempt and report acceptance, explicit
    rejection, or uncertainty. Transport errors and an uncommitted result
    are unknown. Unexpected exceptions propagate with the start still
    recorded for reconciliation. The request ID is for offline use only.
    """
    try:
        saved = store.get(key)
    except sqlite3.Error:
        return SubmissionSkipped.STORAGE_ERROR
    if saved is None:
        return SubmissionSkipped.NOT_SAVED
    if saved.state is OrderIntentState.SENDING:
        return SubmissionSkipped.ALREADY_STARTED
    if can_submit(saved) is not True:
        return SubmissionSkipped.NOT_ALLOWED

    request_id = f"mock-{uuid4().hex}"
    try:
        started = store.begin_submission(key, request_id=request_id)
    except EmergencyStopActive:
        return SubmissionSkipped.EMERGENCY_STOP
    except sqlite3.Error:
        return SubmissionSkipped.STORAGE_ERROR
    if started is None:
        return SubmissionSkipped.ALREADY_STARTED

    request = SubmissionRequest(started.key, started.candidate, request_id)
    # A stop may have committed after the start. Leave the committed start
    # unresolved if the final check denies sending.
    try:
        if store.emergency_stop_active():
            return SubmissionSkipped.EMERGENCY_STOP
    except sqlite3.Error:
        return SubmissionSkipped.STORAGE_ERROR
    try:
        outcome = send(request)
    except OSError:
        outcome = SubmissionOutcome.UNKNOWN
    if not isinstance(outcome, SubmissionOutcome):
        raise TypeError("sender must return a SubmissionOutcome")

    try:
        store.record_submission_outcome(request, outcome)
    except sqlite3.Error:
        return SubmissionOutcome.UNKNOWN
    return outcome
