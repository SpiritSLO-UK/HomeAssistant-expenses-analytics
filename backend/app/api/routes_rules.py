"""Rules API routes (spec §24.7)."""

from __future__ import annotations

import re
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.models import Account, Rule
from app.schemas.rules import RuleCreate, RuleOut, RuleTestRequest, RuleUpdate
from app.services import auth_service, balance_service, rule_service

router = APIRouter(prefix="/rules", tags=["rules"])

_NOT_FOUND = "Rule not found"


def _validate(condition_type: str | None, action_type: str | None) -> None:
    if condition_type is not None and condition_type not in rule_service.CONDITION_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported condition_type. Allowed: {sorted(rule_service.CONDITION_TYPES)}",
        )
    if action_type is not None and action_type not in rule_service.ACTION_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported action_type. Allowed: {sorted(rule_service.ACTION_TYPES)}",
        )


def _validate_transfer_target(request: Request, db: Session, action_type: str | None, value: str | None) -> None:
    """A ``mark_transfer`` rule's optional account (#571) must be one the caller
    can see that tracks a balance, as for a transfer target set by hand."""
    if action_type != "mark_transfer" or not value:
        return
    scope = auth_service.visible_account_scope(request, db)
    # A plain id as merge and delete compare it (no "03", no non-ASCII digits).
    account = db.get(Account, int(value)) if re.fullmatch(r"[1-9][0-9]*", value) else None
    if (
        account is None
        or (scope is not None and account.id not in scope)
        or account.account_type not in balance_service.BALANCE_TYPES
    ):
        raise HTTPException(
            status_code=400,
            detail="A transfer rule can only go into a current account, debit card, cash, savings or other account",
        )


@router.get("", response_model=list[RuleOut])
def list_rules(db: Annotated[Session, Depends(get_db)]) -> list[Rule]:
    return rule_service.list_rules(db)


@router.post("", response_model=RuleOut, status_code=201, responses={400: {"description": "Bad request"}})
def create_rule(payload: RuleCreate, request: Request, db: Annotated[Session, Depends(get_db)]) -> Rule:
    _validate(payload.condition_type, payload.action_type)
    _validate_transfer_target(request, db, payload.action_type, payload.action_value)
    return rule_service.create_rule(db, payload.model_dump(exclude_unset=True))


@router.post("/test", responses={400: {"description": "Bad request"}})
def test_rule(payload: RuleTestRequest, db: Annotated[Session, Depends(get_db)]) -> dict:
    _validate(payload.condition_type, None)
    return rule_service.test_rule(db, payload.condition_type, payload.condition_value)


@router.get("/{rule_id}", response_model=RuleOut, responses={404: {"description": "Not found"}})
def get_rule(rule_id: int, db: Annotated[Session, Depends(get_db)]) -> Rule:
    rule = rule_service.get_rule(db, rule_id)
    if rule is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    return rule


@router.patch(
    "/{rule_id}",
    response_model=RuleOut,
    responses={400: {"description": "Bad request"}, 404: {"description": "Not found"}},
)
def update_rule(
    rule_id: int, payload: RuleUpdate, request: Request, db: Annotated[Session, Depends(get_db)]
) -> Rule:
    _validate(payload.condition_type, payload.action_type)
    data = payload.model_dump(exclude_unset=True)
    existing = rule_service.get_rule(db, rule_id)
    if existing is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    # Only a change to the action is checked, so toggling or reordering a rule
    # never fails on a target chosen by someone else or changed since.
    if "action_type" in data or "action_value" in data:
        _validate_transfer_target(
            request, db, data.get("action_type", existing.action_type), data.get("action_value", existing.action_value)
        )
    rule = rule_service.update_rule(db, rule_id, data)
    if rule is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    return rule


@router.delete("/{rule_id}", status_code=204, responses={404: {"description": "Not found"}})
def delete_rule(rule_id: int, db: Annotated[Session, Depends(get_db)]) -> None:
    if not rule_service.delete_rule(db, rule_id):
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
