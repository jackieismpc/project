"""用户仓储。"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from gelinspect.domain.entities import User
from gelinspect.domain.enums import PermissionGroup, Role
from gelinspect.infrastructure.db.models import UserRow
from gelinspect.infrastructure.db.repositories._common import (
    SessionProvider,
    translate_lock_errors,
)
from gelinspect.interfaces.storage import (
    DuplicateError,
    NotFoundError,
    StateConflictError,
    UserCredentials,
    UserRepository,
)


def _to_user(row: UserRow) -> User:
    """ORM 行转领域用户，不带密码哈希。"""
    return User(
        user_id=row.user_id,
        username=row.username,
        display_name=row.display_name,
        role=Role(row.role),
        active=row.active,
        auth_version=row.auth_version,
        permission_groups=frozenset(PermissionGroup(g) for g in row.permission_groups),
        signature_path=row.signature_path,
        signature_sha256=row.signature_sha256,
        signature_updated_at=row.signature_updated_at,
    )


class SqlUserRepository(UserRepository):
    """基于 SQLAlchemy 的用户仓储。"""

    def __init__(self, sessions: SessionProvider) -> None:
        """记录会话提供者。

        Args:
            sessions: 返回事务会话上下文的可调用对象。
        """
        self._sessions = sessions

    def add(self, user: User, *, password_hash: str, must_change_password: bool) -> None:
        """新增用户。

        Args:
            user: 用户。
            password_hash: argon2 密码哈希。
            must_change_password: 首次登录是否必须改密。

        Raises:
            DuplicateError: 用户标识或登录名已存在。
            StorageBusyError: 等写锁超时，什么都没有写入。
        """
        now = datetime.now(UTC)
        try:
            with translate_lock_errors(), self._sessions() as session:
                session.add(
                    UserRow(
                        user_id=user.user_id,
                        username=user.username,
                        display_name=user.display_name,
                        role=user.role.value,
                        active=user.active,
                        auth_version=user.auth_version,
                        permission_groups=sorted(g.value for g in user.permission_groups),
                        password_hash=password_hash,
                        must_change_password=must_change_password,
                        created_at=now,
                        password_changed_at=now,
                    )
                )
        except IntegrityError as error:
            raise DuplicateError(f"用户已存在：{user.username}") from error

    def delete(self, user_id: str) -> None:
        """删除账号，历史记录保留其快照。"""
        with translate_lock_errors(), self._sessions() as session:
            row = session.get(UserRow, user_id)
            if row is None:
                raise NotFoundError(f"用户不存在：{user_id}")
            session.delete(row)

    def get(self, user_id: str) -> User | None:
        """按标识查询用户。

        Args:
            user_id: 用户标识。

        Returns:
            用户，不存在时为 None。
        """
        with self._sessions() as session:
            row = session.get(UserRow, user_id)
            return None if row is None else _to_user(row)

    def get_by_username(self, username: str) -> User | None:
        """按登录名查询用户。

        Args:
            username: 登录名。

        Returns:
            用户，不存在时为 None。
        """
        credentials = self.get_credentials(username)
        return None if credentials is None else credentials.user

    def get_credentials(self, username: str) -> UserCredentials | None:
        """按登录名查询登录校验信息。

        Args:
            username: 登录名。

        Returns:
            用户及密码哈希，不存在时为 None。
        """
        with self._sessions() as session:
            row = session.execute(
                select(UserRow).where(UserRow.username == username)
            ).scalar_one_or_none()
            if row is None:
                return None
            return UserCredentials(
                user=_to_user(row),
                password_hash=row.password_hash,
                must_change_password=row.must_change_password,
                password_changed_at=row.password_changed_at or row.created_at,
            )

    def list_all(self) -> list[User]:
        """列出全部用户，按登录名排序。

        Returns:
            用户列表。
        """
        with self._sessions() as session:
            rows = session.execute(select(UserRow).order_by(UserRow.username)).scalars()
            return [_to_user(row) for row in rows]

    def list_all_credentials(self) -> list[UserCredentials]:
        """一次查询返回全部用户及其登录校验信息，按登录名排序。"""
        with self._sessions() as session:
            rows = session.execute(select(UserRow).order_by(UserRow.username)).scalars()
            return [
                UserCredentials(
                    user=_to_user(row),
                    password_hash=row.password_hash,
                    must_change_password=row.must_change_password,
                    password_changed_at=row.password_changed_at or row.created_at,
                )
                for row in rows
            ]

    def update(self, user: User) -> None:
        """更新显示名称、角色和启用状态。

        Args:
            user: 用户，按 ``user_id`` 定位。

        Raises:
            NotFoundError: 用户不存在。
        """
        with translate_lock_errors(), self._sessions() as session:
            row = session.get(UserRow, user.user_id)
            if row is None:
                raise NotFoundError(f"用户不存在：{user.user_id}")
            row.display_name = user.display_name
            row.role = user.role.value
            row.active = user.active
            row.permission_groups = sorted(g.value for g in user.permission_groups)

    def set_password_hash(
        self,
        user_id: str,
        password_hash: str,
        *,
        must_change_password: bool,
        expected_version: int | None = None,
        changed_at: datetime | None = None,
    ) -> None:
        """更新密码哈希和改密标记。

        Args:
            user_id: 用户标识。
            password_hash: 新的 argon2 哈希。
            must_change_password: 下次登录是否必须改密。
            expected_version: 可选的凭据版本，阻止并发重置被旧密码覆盖。
            changed_at: 可选改密时间（UTC），省略时取当前时间。

        Raises:
            NotFoundError: 用户不存在。
            StorageBusyError: 等写锁超时，什么都没有写入。
        """
        with translate_lock_errors(), self._sessions() as session:
            statement = update(UserRow).where(UserRow.user_id == user_id)
            if expected_version is not None:
                statement = statement.where(UserRow.auth_version == expected_version)
            result = session.execute(
                statement.values(
                    password_hash=password_hash,
                    auth_version=UserRow.auth_version + 1,
                    must_change_password=must_change_password,
                    password_changed_at=changed_at or datetime.now(UTC),
                ).returning(UserRow.user_id)
            )
            if result.scalar_one_or_none() is None:
                if session.get(UserRow, user_id) is None:
                    raise NotFoundError(f"用户不存在：{user_id}")
                raise StateConflictError("凭据已被其他操作修改，请重新登录")

    def update_signature(
        self,
        user_id: str,
        *,
        path: str | None,
        sha256: str | None,
        updated_at: datetime | None,
    ) -> None:
        """更新用户的电子签名图片路径与哈希。"""
        with translate_lock_errors(), self._sessions() as session:
            row = session.get(UserRow, user_id)
            if row is None:
                raise NotFoundError(f"用户不存在：{user_id}")
            row.signature_path = path
            row.signature_sha256 = sha256
            row.signature_updated_at = updated_at
