"""登录、锁定、改密、会话与服务层权限校验。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from gelinspect.bootstrap import Argon2Hasher, DatabaseFirstAdminSeeder, initialize_accounts
from gelinspect.domain.entities import Experiment, User
from gelinspect.domain.enums import AuditAction, Role
from gelinspect.domain.permissions import Permission
from gelinspect.infrastructure.db import Database, open_database
from gelinspect.infrastructure.db.passwords import hash_password
from gelinspect.interfaces.storage import AuditQuery, PageRequest
from gelinspect.services.auth import (
    AccountDisabledError,
    AccountLockedError,
    AccountPermanentlyLockedError,
    AuthService,
    InvalidCredentialsError,
    LoginPolicy,
    PasswordPolicyError,
    PermissionDeniedError,
    SetupNotAllowedError,
    SigningLockedError,
)
from gelinspect.services.queries import QueryService
from simulation.demo_accounts import DEMO_ACCOUNTS, DemoAccounts

PASSWORDS = {a.username: a.password for a in DEMO_ACCOUNTS}
T0 = datetime(2026, 11, 5, 8, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def database(tmp_path: Path) -> Database:
    db = open_database(tmp_path / "auth.db")
    initialize_accounts(db, DemoAccounts())
    return db


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def auth(database: Database, clock: Clock) -> AuthService:
    return AuthService(
        database,
        Argon2Hasher(),
        policy=LoginPolicy(max_attempts=3, lockout_s=60.0),
        clock=clock,
        seeder=DatabaseFirstAdminSeeder(database),
    )


def audit_of(database: Database, action: AuditAction, actor: str | None = None) -> list[str]:
    page = database.audit.query(AuditQuery(action=action, actor=actor), PageRequest(limit=200))
    return [r.event.detail for r in sorted(page.items, key=lambda r: r.seq)]


def test_login_success_writes_audit(auth: AuthService, database: Database) -> None:
    session = auth.login("experimenter", "Gel@1234")
    assert session.user.role is Role.USER
    assert not session.must_change_password
    assert audit_of(database, AuditAction.LOGIN, "experimenter") == ["登录成功"]


def test_existing_database_updates_demo_password_once_and_preserves_records(
    database: Database,
) -> None:
    from gelinspect.domain.enums import ExperimentType
    from gelinspect.domain.state_machine import ExperimentState
    from gelinspect.infrastructure.db.passwords import verify_password

    # 代表导入过历史记录的数据库，保留一条记录跨启动初始化。
    database.experiments.save(
        Experiment(
            experiment_id="HISTORY-1",
            experiment_type=ExperimentType.GENERAL,
            template_id="template",
            instrument_no="instrument",
            operator="admin",
            created_at=T0,
            assignments=(),
            state=ExperimentState.DRAFT,
        )
    )
    credentials = database.users.get_credentials("admin")
    assert credentials is not None
    database.users.set_password_hash(
        credentials.user.user_id, hash_password("Old@1234"), must_change_password=True
    )
    # 模拟旧版数据库：当前程序尚未记录该演示账号的密码升级。
    from sqlalchemy import text

    with database.unit_of_work() as uow:
        uow.session.execute(
            text(
                "CREATE TABLE IF NOT EXISTS app_migrations "
                "(migration_id TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
        )
        uow.session.execute(
            text("DELETE FROM app_migrations WHERE migration_id = :id"),
            {"id": "demo-password-gel-1234-v1:admin"},
        )

    initialize_accounts(database, DemoAccounts())
    updated = database.users.get_credentials("admin")
    assert updated is not None
    assert verify_password(updated.password_hash, "Gel@1234")
    assert updated.must_change_password is False
    stored = database.experiments.get("HISTORY-1")
    assert stored is not None
    assert stored.experiment_id == "HISTORY-1"

    database.users.set_password_hash(
        updated.user.user_id, hash_password("Custom@1234"), must_change_password=False
    )
    initialize_accounts(database, DemoAccounts())
    final = database.users.get_credentials("admin")
    assert final is not None and verify_password(final.password_hash, "Custom@1234")


def test_wrong_password_is_rejected_and_audited(auth: AuthService, database: Database) -> None:
    with pytest.raises(InvalidCredentialsError) as info:
        auth.login("admin", "wrong")
    assert info.value.remaining_attempts == 2
    details = audit_of(database, AuditAction.LOGIN_FAILED, "admin")
    assert len(details) == 1 and "密码错误" in details[0]


def test_unknown_user_is_audited_and_indistinguishable(
    auth: AuthService, database: Database
) -> None:
    with pytest.raises(InvalidCredentialsError):
        auth.login("nobody", "whatever1")
    assert audit_of(database, AuditAction.LOGIN_FAILED, "nobody")


def test_lockout_after_max_failures_and_release_after_timeout(
    auth: AuthService, database: Database, clock: Clock
) -> None:
    for _ in range(2):
        with pytest.raises(InvalidCredentialsError):
            auth.login("analyst", "bad")
    with pytest.raises(AccountLockedError) as info:
        auth.login("analyst", "bad")
    assert info.value.retry_after_s == pytest.approx(60.0)
    # 锁定期间连正确的密码也被拒绝
    with pytest.raises(AccountLockedError):
        auth.login("analyst", "Gel@1234")
    assert any("锁定" in d for d in audit_of(database, AuditAction.LOGIN_FAILED, "analyst"))
    clock.advance(61)
    assert auth.login("analyst", "Gel@1234").user.username == "analyst"


def test_success_resets_the_failure_counter(auth: AuthService) -> None:
    for _ in range(2):
        with pytest.raises(InvalidCredentialsError):
            auth.login("admin", "bad")
    auth.login("admin", "Gel@1234")
    with pytest.raises(InvalidCredentialsError) as info:
        auth.login("admin", "bad")
    assert info.value.remaining_attempts == 2


def test_disabled_account_cannot_log_in(auth: AuthService, database: Database) -> None:
    user = database.users.get_by_username("analyst")
    assert user is not None
    database.users.update(
        User(user.user_id, user.username, user.display_name, user.role, active=False)
    )
    with pytest.raises(AccountDisabledError):
        auth.login("analyst", "Gel@1234")


def test_logout_audits_once_and_invalidates_the_session(
    auth: AuthService, database: Database
) -> None:
    session = auth.login("admin", "Gel@1234")
    auth.logout(session)
    auth.logout(session)
    assert audit_of(database, AuditAction.LOGOUT, "admin") == ["退出登录"]
    with pytest.raises(PermissionDeniedError):
        auth.authorize(session, Permission.TEMPLATE_VIEW)


def test_authorize_checks_role_and_audits_denial(auth: AuthService, database: Database) -> None:
    session = auth.login("experimenter", "Gel@1234")
    assert auth.authorize(session, Permission.EXPERIMENT_RUN).username == "experimenter"
    with pytest.raises(PermissionDeniedError):
        auth.authorize(session, Permission.USER_MANAGE)
    assert audit_of(database, AuditAction.PERMISSION_DENIED, "experimenter") == [
        "拒绝 user_manage：角色无此权限"
    ]


def test_authorize_rejects_missing_session(auth: AuthService) -> None:
    with pytest.raises(PermissionDeniedError):
        auth.authorize(None, Permission.TEMPLATE_VIEW)


def test_role_change_takes_effect_immediately(auth: AuthService, database: Database) -> None:
    session = auth.login("analyst", "Gel@1234")
    auth.authorize(session, Permission.RESULT_REVIEW)
    user = database.users.get_by_username("analyst")
    assert user is not None
    database.users.update(User(user.user_id, user.username, user.display_name, Role.USER))
    with pytest.raises(PermissionDeniedError):
        auth.authorize(session, Permission.RESULT_REVIEW)


def test_disabling_the_account_ends_access_mid_session(
    auth: AuthService, database: Database
) -> None:
    session = auth.login("admin", "Gel@1234")
    user = database.users.get_by_username("admin")
    assert user is not None
    database.users.update(
        User(user.user_id, user.username, user.display_name, user.role, active=False)
    )
    with pytest.raises(PermissionDeniedError):
        auth.authorize(session, Permission.TEMPLATE_VIEW)


def test_lock_blocks_every_operation_until_unlocked(auth: AuthService, database: Database) -> None:
    session = auth.login("admin", "Gel@1234")
    auth.lock(session)
    assert session.locked and session.permissions() == frozenset()
    with pytest.raises(PermissionDeniedError):
        auth.authorize(session, Permission.TEMPLATE_VIEW)
    with pytest.raises(InvalidCredentialsError):
        auth.unlock(session, "bad")
    assert session.locked
    auth.unlock(session, "Gel@1234")
    assert not session.locked
    auth.authorize(session, Permission.TEMPLATE_VIEW)
    assert audit_of(database, AuditAction.SCREEN_LOCKED, "admin")
    assert audit_of(database, AuditAction.SCREEN_UNLOCKED, "admin")


def test_unlock_failures_count_towards_lockout(auth: AuthService) -> None:
    session = auth.login("admin", "Gel@1234")
    auth.lock(session)
    for _ in range(2):
        with pytest.raises(InvalidCredentialsError):
            auth.unlock(session, "bad")
    with pytest.raises(AccountLockedError):
        auth.unlock(session, "bad")


def test_change_password_flow(auth: AuthService, database: Database) -> None:
    session = auth.login("admin", "Gel@1234")
    with pytest.raises(InvalidCredentialsError):
        auth.change_password(session, "wrong", "NewPassw0rd!")
    with pytest.raises(PasswordPolicyError):
        auth.change_password(session, "Gel@1234", "short")
    auth.change_password(session, "Gel@1234", "Gel@1234")
    auth.change_password(session, "Gel@1234", "NewPassw0rd!")
    assert audit_of(database, AuditAction.PASSWORD_CHANGED, "admin")
    with pytest.raises(InvalidCredentialsError):
        auth.login("admin", "Gel@1234")
    assert auth.login("admin", "NewPassw0rd!")


def test_must_change_password_blocks_everything_else(auth: AuthService, database: Database) -> None:
    database.users.add(
        User("u9", "fresh", "新人", Role.ADMIN),
        password_hash=hash_password("Initial-pass1"),
        must_change_password=True,
    )
    session = auth.login("fresh", "Initial-pass1")
    assert session.must_change_password
    with pytest.raises(PermissionDeniedError):
        auth.authorize(session, Permission.TEMPLATE_VIEW)
    auth.change_password(session, "Initial-pass1", "Better-pass2")
    assert not session.must_change_password
    auth.authorize(session, Permission.TEMPLATE_VIEW)


def test_first_admin_requires_empty_system(tmp_path: Path, clock: Clock) -> None:
    db = open_database(tmp_path / "empty.db")
    service = AuthService(db, Argon2Hasher(), clock=clock, seeder=DatabaseFirstAdminSeeder(db))
    assert service.needs_first_admin()
    with pytest.raises(PasswordPolicyError):
        service.create_first_admin(username="root", display_name="", password="short")
    with pytest.raises(PasswordPolicyError):
        service.create_first_admin(username="has space", display_name="", password="long-enough1")
    service.create_first_admin(username="root", display_name="", password="long-enough1")
    assert not service.needs_first_admin()
    # 密码是管理员自己设的，直接生效、首次登录不强制改密；系统里没有任何默认账号
    assert [u.username for u in db.users.list_all()] == ["root"]
    session = service.login("root", "long-enough1")
    assert not session.must_change_password and session.role is Role.ADMIN
    service.authorize(session, Permission.USER_MANAGE)
    with pytest.raises(SetupNotAllowedError):
        service.create_first_admin(username="again", display_name="", password="long-enough1")
    db.close()


def test_first_admin_not_available_without_a_seeder(tmp_path: Path) -> None:
    db = open_database(tmp_path / "noseed.db")
    service = AuthService(db, Argon2Hasher())
    with pytest.raises(SetupNotAllowedError):
        service.create_first_admin(username="root", display_name="", password="long-enough1")
    db.close()


@pytest.mark.parametrize(
    ("call", "role", "allowed"),
    [
        (lambda q, s: q.recent_experiments(s), "analyst", True),
        (lambda q, s: q.faulted_experiments(s), "experimenter", True),
        (lambda q, s: q.recent_audit(s), "admin", True),
        (lambda q, s: q.recent_audit(s), "analyst", True),
        (lambda q, s: q.recent_audit(s), "experimenter", False),
    ],
)
def test_query_service_rechecks_permissions(
    auth: AuthService,
    database: Database,
    call: Callable[[QueryService, object], object],
    role: str,
    allowed: bool,
) -> None:
    session = auth.login(role, PASSWORDS[role])
    queries = QueryService(auth, database)
    if allowed:
        call(queries, session)
    else:
        with pytest.raises(PermissionDeniedError):
            call(queries, session)


def test_query_service_rejects_a_forged_session(auth: AuthService, database: Database) -> None:
    """UI 被绕过：没有登录就直接调用服务也被拒绝。"""
    from gelinspect.services.auth import Session

    forged = Session(
        user=User("x", "forged", "伪造", Role.ADMIN),
        must_change_password=False,
        started_at=T0,
        session_id="not-registered",
    )
    queries = QueryService(auth, database)
    with pytest.raises(PermissionDeniedError):
        queries.recent_audit(forged)
    with pytest.raises(PermissionDeniedError):
        queries.recent_experiments(None)


# ---------------------------------------------------------------------------
# 等写锁超时：抛 AuthStorageBusyError（不是原始的 SQLAlchemy 异常），不崩溃

import sqlite3  # noqa: E402
from collections.abc import Iterator  # noqa: E402
from contextlib import contextmanager  # noqa: E402

from gelinspect.services.auth import AuthErrorCode, AuthStorageBusyError  # noqa: E402


@pytest.fixture
def busy_auth(
    tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[AuthService, Database, Path]]:
    monkeypatch.setattr("gelinspect.infrastructure.db.database.BUSY_TIMEOUT_MS", 20)
    path = tmp_path / "busy.db"
    db = open_database(path)
    initialize_accounts(db, DemoAccounts())
    service = AuthService(db, Argon2Hasher(), clock=clock, seeder=DatabaseFirstAdminSeeder(db))
    yield service, db, path
    db.close()


@contextmanager
def writer_holding_the_lock(path: Path) -> Iterator[None]:
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        yield
    finally:
        holder.execute("ROLLBACK")
        holder.close()


def test_login_while_the_database_is_busy_raises_a_clear_error(
    busy_auth: tuple[AuthService, Database, Path],
) -> None:
    service, db, path = busy_auth
    with writer_holding_the_lock(path):
        with pytest.raises(AuthStorageBusyError) as caught:
            service.login("admin", PASSWORDS["admin"])
        assert caught.value.code is AuthErrorCode.STORAGE_BUSY
        assert not isinstance(caught.value, sqlite3.Error)
    # 没有留痕的登录不成功，也没有留下半个会话；锁释放后可以正常登录
    assert audit_of(db, AuditAction.LOGIN, "admin") == []
    session = service.login("admin", PASSWORDS["admin"])
    assert audit_of(db, AuditAction.LOGIN, "admin") == ["登录成功"]
    service.authorize(session, Permission.USER_MANAGE)


def test_wrong_password_while_busy_is_still_reported_as_wrong(
    busy_auth: tuple[AuthService, Database, Path],
) -> None:
    service, _db, path = busy_auth
    with writer_holding_the_lock(path), pytest.raises(InvalidCredentialsError):
        service.login("admin", "wrong-password")


def test_protective_actions_still_work_while_busy(
    busy_auth: tuple[AuthService, Database, Path],
) -> None:
    """拒绝、锁屏、退出是保护动作：数据库忙时照样生效，只是审计缺失只记日志。"""
    service, _db, path = busy_auth
    session = service.login("analyst", PASSWORDS["analyst"])
    with writer_holding_the_lock(path):
        with pytest.raises(PermissionDeniedError) as denied:
            service.authorize(session, Permission.USER_MANAGE)
        assert denied.value.code is AuthErrorCode.DENIED
        service.lock(session)
        assert session.locked
        with pytest.raises(PermissionDeniedError):
            service.authorize(session, Permission.EXPERIMENT_VIEW)
    service.unlock(session, PASSWORDS["analyst"])
    with writer_holding_the_lock(path):
        service.logout(session)  # 不抛异常
    with pytest.raises(PermissionDeniedError):
        service.authorize(session, Permission.EXPERIMENT_VIEW)


def test_unlock_while_busy_keeps_the_screen_locked(
    busy_auth: tuple[AuthService, Database, Path],
) -> None:
    service, db, path = busy_auth
    session = service.login("analyst", PASSWORDS["analyst"])
    service.lock(session)
    with writer_holding_the_lock(path):
        with pytest.raises(AuthStorageBusyError):
            service.unlock(session, PASSWORDS["analyst"])
        assert session.locked
    service.unlock(session, PASSWORDS["analyst"])
    assert not session.locked
    assert audit_of(db, AuditAction.SCREEN_UNLOCKED, "analyst") == ["解锁屏幕"]


def test_change_password_while_busy_changes_nothing(
    busy_auth: tuple[AuthService, Database, Path],
) -> None:
    service, _db, path = busy_auth
    session = service.login("analyst", PASSWORDS["analyst"])
    with writer_holding_the_lock(path), pytest.raises(AuthStorageBusyError):
        service.change_password(session, PASSWORDS["analyst"], "Brand-new-pass1")
    service.login("analyst", PASSWORDS["analyst"])  # 旧密码仍然有效
    with pytest.raises(InvalidCredentialsError):
        service.login("analyst", "Brand-new-pass1")


def test_first_admin_while_busy_raises_a_clear_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("gelinspect.infrastructure.db.database.BUSY_TIMEOUT_MS", 20)
    path = tmp_path / "empty.db"
    db = open_database(path)
    service = AuthService(db, Argon2Hasher(), seeder=DatabaseFirstAdminSeeder(db))
    with writer_holding_the_lock(path), pytest.raises(AuthStorageBusyError):
        service.create_first_admin(username="root", display_name="", password="long-enough1")
    assert service.needs_first_admin()
    service.create_first_admin(username="root", display_name="", password="long-enough1")
    assert not service.needs_first_admin()
    db.close()


@pytest.mark.parametrize(
    "weak_password",
    [
        "12345678",
        "abcdefgh",
        "!@#$%^&*",
        "abcd efgh",
    ],
)
def test_password_complexity_rejects_single_class_passwords(
    auth: AuthService, weak_password: str
) -> None:
    session = auth.login("admin", "Gel@1234")
    with pytest.raises(PasswordPolicyError) as info:
        auth.change_password(session, "Gel@1234", weak_password)
    assert info.value.code is AuthErrorCode.PASSWORD_TOO_WEAK


@pytest.mark.parametrize(
    "valid_password",
    [
        "abcd1234",  # 字母 + 数字
        "abcd!@#$",  # 字母 + 符号
        "1234!@#$",  # 数字 + 符号
        "Abcd1234!",  # 三者均有
    ],
)
def test_password_complexity_accepts_any_two_of_three_classes(
    auth: AuthService, valid_password: str
) -> None:
    session = auth.login("admin", "Gel@1234")
    auth.change_password(session, "Gel@1234", valid_password)
    assert auth.login("admin", valid_password)


def test_legacy_weak_password_account_can_still_login(
    auth: AuthService, database: Database
) -> None:
    database.users.add(
        User("legacy1", "legacy", "历史用户", Role.USER),
        password_hash=hash_password("12345678"),
        must_change_password=False,
    )
    session = auth.login("legacy", "12345678")
    assert session.user.username == "legacy"


def test_dynamic_security_policy_max_attempts_and_password_expiry(
    database: Database,
) -> None:
    from sqlalchemy import update

    from gelinspect.infrastructure.db.models import UserRow

    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    service = AuthService(database, Argon2Hasher(), clock=lambda: now)

    # 动态调低最大错误尝试次数为 2
    service.update_policy(max_attempts=2, password_expiry_days=30)
    with pytest.raises(InvalidCredentialsError) as first:
        service.login("experimenter", "wrong-1")
    assert first.value.remaining_attempts == 1
    with pytest.raises(AccountLockedError):
        service.login("experimenter", "wrong-2")

    # 将 admin 的密码修改时间设为 31 天前，登录应强制要求改密
    expired_at = now - timedelta(days=31)
    with database.session() as db_session:
        db_session.execute(
            update(UserRow)
            .where(UserRow.username == "admin")
            .values(password_changed_at=expired_at)
        )
    expired_session = service.login("admin", "Gel@1234")
    assert expired_session.must_change_password
    # 改密后再次登录不再要求改密
    service.change_password(expired_session, "Gel@1234", "NewPass@2026")
    fresh_session = service.login("admin", "NewPass@2026")
    assert not fresh_session.must_change_password


def test_transparent_rehash_preserves_password_changed_at_and_auth_version(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import update

    from gelinspect.infrastructure.db.models import UserRow

    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    original_changed_at = now - timedelta(days=20)
    with database.session() as db_session:
        db_session.execute(
            update(UserRow)
            .where(UserRow.username == "analyst")
            .values(password_changed_at=original_changed_at)
        )
    before = database.users.get_credentials("analyst")
    assert before is not None
    hasher = Argon2Hasher()
    called = False

    def needs_rehash_once(_encoded: str) -> bool:
        nonlocal called
        if not called:
            called = True
            return True
        return False

    monkeypatch.setattr(hasher, "needs_rehash", needs_rehash_once)
    service = AuthService(database, hasher, clock=lambda: now)
    session = service.login("analyst", "Gel@1234")
    after = database.users.get_credentials("analyst")
    assert called and after is not None
    assert after.password_hash != before.password_hash
    assert after.password_changed_at == original_changed_at
    assert after.user.auth_version == before.user.auth_version
    assert session.user.auth_version == before.user.auth_version


def test_confirm_password_refreshes_session_user(database: Database) -> None:
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    service = AuthService(database, Argon2Hasher(), clock=lambda: now)
    session = service.login("analyst", "Gel@1234")
    updated = User(
        session.user.user_id,
        session.user.username,
        "新显示名",
        session.user.role,
        active=session.user.active,
        auth_version=session.user.auth_version,
        permission_groups=session.user.permission_groups,
    )
    database.users.update(updated)
    verified = service.confirm_password(session, "Gel@1234", purpose="签署")
    assert verified.display_name == "新显示名"
    assert session.user.display_name == "新显示名"


def test_lockout_persists_across_restart_and_escalates_to_permanent(database: Database) -> None:
    from gelinspect.services.auth import AccountPermanentlyLockedError
    from gelinspect.services.user_service import UserService

    now = [datetime(2026, 12, 18, 10, 0, tzinfo=UTC)]
    policy = LoginPolicy(max_attempts=2, lockout_s=300.0, max_lockouts=2)

    def make_auth() -> AuthService:
        return AuthService(database, Argon2Hasher(), policy=policy, clock=lambda: now[0])

    auth1 = make_auth()
    with pytest.raises(InvalidCredentialsError):
        auth1.login("analyst", "Wrong@1")
    with pytest.raises(AccountLockedError) as exc1:
        auth1.login("analyst", "Wrong@2")
    assert 299.0 <= exc1.value.retry_after_s <= 300.0

    # Simulate app restart after 60s: still locked even with correct password.
    now[0] += timedelta(seconds=60)
    auth2 = make_auth()
    with pytest.raises(AccountLockedError) as exc2:
        auth2.login("analyst", "Gel@1234")
    assert 239.0 <= exc2.value.retry_after_s <= 240.0

    # Advance past first temporary lockout, fail twice more -> permanent lockout.
    now[0] += timedelta(seconds=241)
    with pytest.raises(InvalidCredentialsError):
        auth2.login("analyst", "Wrong@3")
    with pytest.raises(AccountPermanentlyLockedError):
        auth2.login("analyst", "Wrong@4")

    # Even after restarting and waiting a full day, still permanently locked.
    now[0] += timedelta(days=1)
    auth3 = make_auth()
    with pytest.raises(AccountPermanentlyLockedError):
        auth3.login("analyst", "Gel@1234")

    # Admin unlocks the user -> login works again and counters are reset.
    admin_session = auth3.login("admin", "Gel@1234")
    analyst = database.users.get_by_username("analyst")
    assert analyst is not None
    users = UserService(auth3, database, clock=lambda: now[0])
    users.unlock_user(admin_session, analyst.user_id)
    assert auth3.login("analyst", "Gel@1234")
    creds = database.users.get_credentials("analyst")
    assert creds is not None
    assert creds.failed_login_attempts == 0
    assert creds.lockout_count == 0
    assert creds.locked_until is None
    assert creds.permanently_locked is False


def test_successful_login_resets_lockout_count(database: Database) -> None:
    now = [datetime(2026, 12, 18, 12, 0, tzinfo=UTC)]
    policy = LoginPolicy(max_attempts=2, lockout_s=60.0, max_lockouts=2)
    service = AuthService(database, Argon2Hasher(), policy=policy, clock=lambda: now[0])

    with pytest.raises(InvalidCredentialsError):
        service.login("analyst", "Wrong@1")
    with pytest.raises(AccountLockedError):
        service.login("analyst", "Wrong@2")

    now[0] += timedelta(seconds=61)
    assert service.login("analyst", "Gel@1234")
    creds = database.users.get_credentials("analyst")
    assert creds is not None and creds.lockout_count == 0 and creds.failed_login_attempts == 0


def test_signing_lockout_is_isolated_from_login_and_persists_across_restart(
    database: Database,
) -> None:
    from gelinspect.services.user_service import UserService
    from gelinspect.ui.labels import describe_auth_error

    now = [datetime(2026, 12, 18, 12, 0, tzinfo=UTC)]
    policy = LoginPolicy(max_attempts=2, lockout_s=300.0, max_lockouts=2)

    def make_auth() -> AuthService:
        return AuthService(database, Argon2Hasher(), policy=policy, clock=lambda: now[0])

    auth1 = make_auth()
    session = auth1.login("analyst", "Gel@1234")

    with pytest.raises(InvalidCredentialsError) as first_err:
        auth1.confirm_password(session, "Wrong@1", purpose="签署")
    assert first_err.value.remaining_attempts == 1

    with pytest.raises(SigningLockedError) as lock_err:
        auth1.confirm_password(session, "Wrong@2", purpose="签署")
    assert 299.0 <= lock_err.value.retry_after_s <= 300.0
    assert "5 分钟" in describe_auth_error(lock_err.value)

    # Session remains valid, and login failure counters were NOT touched.
    creds = database.users.get_credentials("analyst")
    assert creds is not None
    assert creds.failed_login_attempts == 0
    assert creds.lockout_count == 0
    assert creds.locked_until is None
    assert creds.permanently_locked is False
    assert creds.sign_failed_attempts == 0
    assert creds.sign_locked_until is not None

    # Normal login, lock/unlock, and a fresh AuthService instance (simulated restart) still allow
    # login while signing stays locked even with the correct password.
    now[0] += timedelta(seconds=60)
    auth2 = make_auth()
    fresh_session = auth2.login("analyst", "Gel@1234")
    with pytest.raises(SigningLockedError) as persisted_err:
        auth2.confirm_password(fresh_session, "Gel@1234", purpose="签署")
    assert 239.0 <= persisted_err.value.retry_after_s <= 240.0

    # Even repeating signing lockouts does not trigger permanent login lockout.
    now[0] += timedelta(seconds=241)
    with pytest.raises(InvalidCredentialsError):
        auth2.confirm_password(fresh_session, "Wrong@3", purpose="签署")
    with pytest.raises(SigningLockedError):
        auth2.confirm_password(fresh_session, "Wrong@4", purpose="签署")
    assert auth2.login("analyst", "Gel@1234")

    # Admin unlock_user clears active signing lockout as well.
    admin_session = auth2.login("admin", "Gel@1234")
    analyst = database.users.get_by_username("analyst")
    assert analyst is not None
    UserService(auth2, database, clock=lambda: now[0]).unlock_user(admin_session, analyst.user_id)
    verified = auth2.confirm_password(fresh_session, "Gel@1234", purpose="签署")
    assert verified.username == "analyst"
    cleared = database.users.get_credentials("analyst")
    assert cleared is not None
    assert cleared.sign_failed_attempts == 0
    assert cleared.sign_locked_until is None


def test_signing_lockout_expires_naturally_and_resets_counter_on_success(
    database: Database,
) -> None:
    now = [datetime(2026, 12, 18, 13, 0, tzinfo=UTC)]
    policy = LoginPolicy(max_attempts=2, lockout_s=60.0)
    service = AuthService(database, Argon2Hasher(), policy=policy, clock=lambda: now[0])
    session = service.login("analyst", "Gel@1234")

    with pytest.raises(InvalidCredentialsError):
        service.confirm_password(session, "Wrong@1", purpose="签署")
    with pytest.raises(SigningLockedError):
        service.confirm_password(session, "Wrong@2", purpose="签署")

    now[0] += timedelta(seconds=61)
    assert service.confirm_password(session, "Gel@1234", purpose="签署").username == "analyst"
    creds = database.users.get_credentials("analyst")
    assert creds is not None
    assert creds.sign_failed_attempts == 0
    assert creds.sign_locked_until is None


def test_confirm_password_transparent_rehash_preserves_password_changed_at_and_auth_version(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import update

    from gelinspect.infrastructure.db.models import UserRow

    now = datetime(2026, 12, 18, 14, 0, tzinfo=UTC)
    original_changed_at = now - timedelta(days=20)
    with database.session() as db_session:
        db_session.execute(
            update(UserRow)
            .where(UserRow.username == "analyst")
            .values(password_changed_at=original_changed_at)
        )
    hasher = Argon2Hasher()
    service = AuthService(database, hasher, clock=lambda: now)
    session = service.login("analyst", "Gel@1234")
    before = database.users.get_credentials("analyst")
    assert before is not None

    called = False

    def needs_rehash_once(_encoded: str) -> bool:
        nonlocal called
        if not called:
            called = True
            return True
        return False

    monkeypatch.setattr(hasher, "needs_rehash", needs_rehash_once)
    verified = service.confirm_password(session, "Gel@1234", purpose="签署")
    after = database.users.get_credentials("analyst")
    assert called and after is not None
    assert after.password_hash != before.password_hash
    assert after.password_changed_at == original_changed_at
    assert after.user.auth_version == before.user.auth_version
    assert verified.auth_version == before.user.auth_version


def test_login_and_signing_lockouts_are_isolated_per_user(database: Database) -> None:
    """单个用户的登录锁定（临时/永久）和签署锁定互不影响其他用户。"""
    now = [datetime(2026, 12, 19, 10, 0, tzinfo=UTC)]
    policy = LoginPolicy(max_attempts=2, lockout_s=120.0, max_lockouts=2)
    service = AuthService(database, Argon2Hasher(), policy=policy, clock=lambda: now[0])

    # 1. analyst 触发临时登录锁定后，admin 仍可正常登录
    with pytest.raises(InvalidCredentialsError):
        service.login("analyst", "Wrong@1")
    with pytest.raises(AccountLockedError):
        service.login("analyst", "Wrong@2")
    admin_session = service.login("admin", "Gel@1234")
    assert admin_session.user.username == "admin"

    # 2. analyst 触发永久登录锁定后，admin 仍可正常登录
    now[0] += timedelta(seconds=121)
    with pytest.raises(InvalidCredentialsError):
        service.login("analyst", "Wrong@3")
    with pytest.raises(AccountPermanentlyLockedError):
        service.login("analyst", "Wrong@4")
    assert service.login("admin", "Gel@1234").user.username == "admin"

    # 3. 解除 analyst 锁定后测试签署锁定隔离：analyst 签署锁定不影响 admin 签署确认
    from gelinspect.services.user_service import UserService

    analyst = database.users.get_by_username("analyst")
    assert analyst is not None
    UserService(service, database, clock=lambda: now[0]).unlock_user(admin_session, analyst.user_id)
    analyst_session = service.login("analyst", "Gel@1234")
    with pytest.raises(InvalidCredentialsError):
        service.confirm_password(analyst_session, "Wrong@1", purpose="签署")
    with pytest.raises(SigningLockedError):
        service.confirm_password(analyst_session, "Wrong@2", purpose="签署")

    # admin 的签署确认完全不受 analyst 签署锁定影响
    verified_admin = service.confirm_password(admin_session, "Gel@1234", purpose="签署")
    assert verified_admin.username == "admin"
    admin_creds = database.users.get_credentials("admin")
    assert admin_creds is not None
    assert admin_creds.sign_failed_attempts == 0
    assert admin_creds.sign_locked_until is None
