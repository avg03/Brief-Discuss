"""Operator-only account maintenance. Read credentials from the process environment."""

import argparse
import os
import sys
from uuid import UUID

from argon2.exceptions import HashingError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from briefready.auth import PASSWORDS, demo_enabled, matches_password, normalize_username, valid_username
from briefready.db import make_engine, session_scope
from briefready.models import ProjectRecord, UserRecord

ROLES = ("admin", "judge")


class AccountMaintenanceError(ValueError):
    pass


def _account_username(role: str) -> str:
    key = f"BRIEFREADY_{role.upper()}_USERNAME"
    username = normalize_username(os.getenv(key, ""))
    if not valid_username(username):
        raise AccountMaintenanceError(f"{key} must be a username of up to 64 ASCII letters, digits, dots, underscores, or hyphens.")
    return username


def _password_from_env(key: str) -> str:
    password = os.getenv(key, "")
    if not 12 <= len(password) <= 1024 or not password.strip():
        raise AccountMaintenanceError(f"Set {key} to a password of 12–1024 characters.")
    return password


def _user_by_name(session: Session, username: str, *, lock: bool = False) -> UserRecord | None:
    query = select(UserRecord).where(UserRecord.username == username)
    return session.scalar(query.with_for_update() if lock else query)


def seed_accounts(session: Session, *, if_configured: bool = False) -> int:
    configured = [(role, _account_username(role), _password_from_env(f"BRIEFREADY_{role.upper()}_PASSWORD"))
                  for role in ROLES if not if_configured or
                  any(os.getenv(f"BRIEFREADY_{role.upper()}_{key}") for key in ("USERNAME", "PASSWORD"))]
    if demo_enabled():
        demo_password = _password_from_env("BRIEFREADY_DEMO_PASSWORD")
        if any(password == demo_password for _, _, password in configured):
            raise AccountMaintenanceError("Use a dedicated password for the public demo account.")
        configured.append(("demo", _account_username("demo"), demo_password))
    if len({username for _, username, _ in configured}) != len(configured):
        raise AccountMaintenanceError("Admin, judge, and demo usernames must be different.")
    count = 0
    for role, username, password in configured:
        existing = _user_by_name(session, username)
        if existing is None:
            password_hash = PASSWORDS.hash(password)
            try:
                with session.begin_nested():
                    session.add(UserRecord(username=username, password_hash=password_hash, role=role, is_active=True))
                    session.flush()
                count += 1
            except IntegrityError:
                existing = _user_by_name(session, username)
                if existing is None:
                    raise
        if existing is not None and existing.role != role:
            raise AccountMaintenanceError("An existing username is configured for a different role.")
    return count


def reset_password(session: Session, role: str) -> None:
    username = _account_username(role)
    password = _password_from_env("BRIEFREADY_RESET_PASSWORD")
    user = _user_by_name(session, username, lock=True)
    if user is None or user.role != role:
        raise AccountMaintenanceError("The selected account does not exist for this role.")
    other_role = UserRecord.role != "demo" if role == "demo" else UserRecord.role == "demo"
    if any(matches_password(password, value) for value in session.scalars(select(UserRecord.password_hash).where(other_role))):
        raise AccountMaintenanceError("The public demo password must be different from private account passwords.")
    user.password_hash = PASSWORDS.hash(password)


def assign_legacy(session: Session, project_id: UUID) -> None:
    admin = _user_by_name(session, _account_username("admin"))
    if admin is None or admin.role != "admin" or not admin.is_active:
        raise AccountMaintenanceError("Seed an active admin account before assigning a legacy project.")
    project = session.get(ProjectRecord, project_id, with_for_update=True)
    if project is None:
        raise AccountMaintenanceError("The legacy project was not found.")
    if project.owner_account_id == admin.id:
        return
    if project.owner_account_id is not None:
        raise AccountMaintenanceError("The project is already assigned to a different account.")
    project.owner_account_id = admin.id


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    seed = commands.add_parser("seed")
    seed.add_argument("--if-configured", action="store_true")
    reset = commands.add_parser("reset-password")
    reset.add_argument("--role", choices=(*ROLES, "demo"), required=True)
    assign = commands.add_parser("assign-legacy")
    assign.add_argument("project_id", type=UUID)
    args = parser.parse_args()
    try:
        db = make_engine()
        try:
            with session_scope(db) as session:
                if args.command == "seed":
                    message = f"Accounts created: {seed_accounts(session, if_configured=args.if_configured)}"
                elif args.command == "reset-password":
                    reset_password(session, args.role)
                    message = "Password reset. Previous access tokens are invalid."
                else:
                    assign_legacy(session, args.project_id)
                    message = "Legacy project assigned to the admin account."
        finally:
            db.dispose()
    except AccountMaintenanceError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (SQLAlchemyError, HashingError, RuntimeError, ValueError):
        print("Account maintenance failed. Check the process environment and database migration.", file=sys.stderr)
        return 1
    print(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
