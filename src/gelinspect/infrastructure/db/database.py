"""数据库的创建、升级与会话管理。"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from alembic.util.exc import CommandError
from sqlalchemy import Engine, create_engine, event, inspect, text
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from gelinspect.infrastructure.db.media_paths import MediaPaths
from gelinspect.infrastructure.db.repositories._common import is_lock_error
from gelinspect.infrastructure.db.repositories.audit import ChainKeys, SqlAuditRepository
from gelinspect.infrastructure.db.repositories.consumables import SqlConsumableRepository
from gelinspect.infrastructure.db.repositories.experiments import SqlExperimentRepository
from gelinspect.infrastructure.db.repositories.files import SqlMediaRepository, SqlReportRepository
from gelinspect.infrastructure.db.repositories.reagent_checks import SqlReagentCheckRepository
from gelinspect.infrastructure.db.repositories.telemetry import SqlTelemetryRepository
from gelinspect.infrastructure.db.repositories.templates import SqlTemplateRepository
from gelinspect.infrastructure.db.repositories.users import SqlUserRepository
from gelinspect.interfaces.storage import DatabaseVersionError, StorageBusyError, StorageError

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
"""迁移脚本目录，用包内路径定位。打包时必须把整个目录作为数据文件带上。"""

BUSY_TIMEOUT_MS = 5000
"""写锁等待时间。"""


def _configure_connection(dbapi_connection: sqlite3.Connection, _record: Any) -> None:
    """为每个新连接启用 WAL 与外键。

    Args:
        dbapi_connection: 底层 sqlite3 连接。
        _record: 连接池记录，未使用。
    """
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    finally:
        cursor.close()


_log = logging.getLogger(__name__)


def _normalize_stored_paths(engine: Engine, data_dir: Path) -> None:
    """把历史记录里的绝对媒体路径改写为相对数据目录的路径（幂等）。

    旧版本把数据目录内的绝对路径直接写进库，软件或数据目录一搬家这些路径就失效。
    启动时统一归一化，之后 ``MediaPaths.load`` 只按本机数据目录拼接。

    Args:
        engine: 已迁移的数据库引擎。
        data_dir: 数据根目录。
    """
    paths = MediaPaths(data_dir)
    changed = 0
    with engine.begin() as connection:
        for file_id, experiment_id, value in connection.execute(
            text("SELECT file_id, experiment_id, path FROM media_files")
        ).all():
            stored = paths.to_relative(str(value), str(experiment_id))
            if stored != value:
                connection.execute(
                    text("UPDATE media_files SET path = :path WHERE file_id = :file_id"),
                    {"path": stored, "file_id": file_id},
                )
                changed += 1
        for experiment_id, tube_no, features in connection.execute(
            text("SELECT experiment_id, tube_no, features FROM tube_results")
        ).all():
            if not isinstance(features, str) or "images" not in features:
                continue
            try:
                parsed = json.loads(features)
            except json.JSONDecodeError:
                continue
            if not isinstance(parsed, dict):
                continue
            normalized = paths.normalize_features(parsed, str(experiment_id))
            serialized = json.dumps(normalized, ensure_ascii=False)
            if serialized != features:
                connection.execute(
                    text(
                        "UPDATE tube_results SET features = :features "
                        "WHERE experiment_id = :experiment_id AND tube_no = :tube_no"
                    ),
                    {
                        "features": serialized,
                        "experiment_id": experiment_id,
                        "tube_no": tube_no,
                    },
                )
                changed += 1
    if changed:
        _log.info("已把 %d 条记录的媒体路径改为相对数据目录", changed)


def _migrate(engine: Engine) -> None:
    """把数据库升级到最新版本。

    Args:
        engine: 数据库引擎。

    Raises:
        DatabaseVersionError: 数据库版本比当前程序更新，或迁移失败。
    """
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    try:
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
    except CommandError as error:
        raise DatabaseVersionError(f"数据库迁移失败，可能由更新版本的程序创建：{error}") from error


class SqlUnitOfWork:
    """绑定到同一会话的仓储集合，实现 ``interfaces.storage.UnitOfWork``。

    仓储通过会话提供者取会话，这里的提供者只交出同一个会话并 ``flush``，
    不提交，所以完整性错误仍在仓储方法内抛出并被转换，提交由 ``Database.unit_of_work`` 负责。
    """

    def __init__(
        self, session: Session, chain_keys: ChainKeys | None = None, data_dir: Path | None = None
    ) -> None:
        """绑定会话。

        Args:
            session: 已开始事务的会话。
            chain_keys: 审计链的可信分段和密钥。
            data_dir: 媒体相对路径的基准目录。
        """
        self._session = session
        self._open = True
        self._poisoned = False
        self._experiments = SqlExperimentRepository(self._bound, data_dir)
        self._audit = SqlAuditRepository(self._bound, chain_keys)
        self._media = SqlMediaRepository(self._bound, data_dir)
        self._telemetry = SqlTelemetryRepository(self._bound)
        self._templates = SqlTemplateRepository(self._bound)
        self._reagent_checks = SqlReagentCheckRepository(self._bound)
        self._consumables = SqlConsumableRepository(self._bound)
        self._reports = SqlReportRepository(self._bound)
        self._users = SqlUserRepository(self._bound)

    @property
    def session(self) -> Session:
        """当前工作单元的事务会话，用于内部原子迁移。"""
        return self._session

    @contextmanager
    def _bound(self) -> Iterator[Session]:
        """交出本事务的会话；异常穿过时记下，防止调用方吞掉后提交半截写入。

        Yields:
            本事务的会话。

        Raises:
            StorageError: 工作单元已结束。
        """
        if not self._open:
            raise StorageError("工作单元已结束，不能继续使用")
        try:
            yield self._session
            self._session.flush()
        except BaseException:
            self._poisoned = True
            raise

    @property
    def poisoned(self) -> bool:
        """是否有写入失败过。为真时事务不能提交。"""
        return self._poisoned

    def close(self) -> None:
        """结束工作单元，之后再用其中的仓储会报错。"""
        self._open = False

    @property
    def experiments(self) -> SqlExperimentRepository:
        """本事务的试验仓储。"""
        return self._experiments

    @property
    def audit(self) -> SqlAuditRepository:
        """本事务的审计仓储。"""
        return self._audit

    @property
    def media(self) -> SqlMediaRepository:
        """本事务的媒体文件记录仓储。"""
        return self._media

    @property
    def telemetry(self) -> SqlTelemetryRepository:
        """本事务的温度与设备日志仓储。"""
        return self._telemetry

    @property
    def templates(self) -> SqlTemplateRepository:
        """本事务的模板仓储。"""
        return self._templates

    @property
    def reagent_checks(self) -> SqlReagentCheckRepository:
        """本事务的试剂校验记录仓储。"""
        return self._reagent_checks

    @property
    def consumables(self) -> SqlConsumableRepository:
        """本事务的耗材库仓储。"""
        return self._consumables

    @property
    def reports(self) -> SqlReportRepository:
        """本事务的报告记录仓储。"""
        return self._reports

    @property
    def users(self) -> SqlUserRepository:
        """本事务的用户仓储。"""
        return self._users


class Database:
    """已打开的数据库，持有引擎并提供会话和各仓储。

    Attributes:
        engine: SQLAlchemy 引擎。
    """

    def __init__(self, engine: Engine, data_dir: Path | None = None) -> None:
        """包装一个已迁移的引擎。

        Args:
            engine: 已升级到最新版本的引擎。
            data_dir: 媒体相对路径的基准目录。
        """
        self.engine = engine
        self._data_dir = data_dir
        self._sessions = sessionmaker(engine, expire_on_commit=False)
        self._chain_keys: ChainKeys | None = None

    def use_chain_keys(self, keys: ChainKeys | None) -> None:
        """设置审计链的可信分段和密钥（来自受保护的密钥文件）。

        之后的写入用当前分段的密钥计算 HMAC，校验以这些分段为准。

        Args:
            keys: 分段和密钥；None 表示不用密钥（纯 SHA-256 链）。
        """
        self._chain_keys = keys

    @property
    def chain_keys(self) -> ChainKeys | None:
        """审计链的可信分段和密钥。"""
        return self._chain_keys

    @contextmanager
    def session(self) -> Iterator[Session]:
        """打开一个事务：正常退出提交，异常回滚。

        Yields:
            会话。
        """
        with self._sessions.begin() as session:
            yield session

    @contextmanager
    def unit_of_work(self) -> Iterator[SqlUnitOfWork]:
        """开启工作单元：多个仓储的写入在同一事务提交，异常时全部回滚。

        事务以 ``BEGIN IMMEDIATE`` 开始，进入时就持有写锁。这样事务内先读后写（例如审计链头）
        不会读到过期的快照，也不会在升级写锁时才失败。等待写锁最多 ``busy_timeout``。

        Yields:
            绑定到本事务的仓储集合。

        Raises:
            StorageBusyError: 等待写锁超时。事务还没有开始，调用方的代码块没有执行，可以重试。
            StorageError: 提交失败，或事务内有写入失败却被调用方吞掉。
        """
        uow: SqlUnitOfWork | None = None
        try:
            with self._sessions.begin() as session:
                try:
                    session.connection().exec_driver_sql("BEGIN IMMEDIATE")
                except OperationalError as error:
                    if is_lock_error(error):
                        raise StorageBusyError(f"等待写锁超时：{error}") from error
                    raise
                uow = SqlUnitOfWork(session, self._chain_keys, self._data_dir)
                yield uow
                if uow.poisoned:
                    raise StorageError("工作单元内有写入失败，事务已回滚")
        except (SQLAlchemyError, sqlite3.Error) as error:
            raise StorageError(f"工作单元提交失败：{error}") from error
        finally:
            if uow is not None:
                uow.close()

    def close(self) -> None:
        """关闭全部连接。"""
        self.engine.dispose()

    @property
    def users(self) -> SqlUserRepository:
        """用户仓储。"""
        return SqlUserRepository(self.session)

    @property
    def templates(self) -> SqlTemplateRepository:
        """模板仓储。"""
        return SqlTemplateRepository(self.session)

    @property
    def experiments(self) -> SqlExperimentRepository:
        """试验仓储。"""
        return SqlExperimentRepository(self.session, self._data_dir)

    @property
    def audit(self) -> SqlAuditRepository:
        """审计仓储。"""
        return SqlAuditRepository(self.session, self._chain_keys)

    @property
    def media(self) -> SqlMediaRepository:
        """媒体文件记录仓储。"""
        return SqlMediaRepository(self.session, self._data_dir)

    @property
    def reports(self) -> SqlReportRepository:
        """报告记录仓储。"""
        return SqlReportRepository(self.session)

    @property
    def telemetry(self) -> SqlTelemetryRepository:
        """温度与设备日志仓储。"""
        return SqlTelemetryRepository(self.session)

    @property
    def reagent_checks(self) -> SqlReagentCheckRepository:
        """试剂校验记录仓储。"""
        return SqlReagentCheckRepository(self.session)

    @property
    def consumables(self) -> SqlConsumableRepository:
        """耗材库仓储。"""
        return SqlConsumableRepository(self.session)


def open_database(path: str | Path, *, chain_keys: ChainKeys | None = None) -> Database:
    """创建或升级数据库并打开。

    父目录不存在时自动创建。连接启用 WAL 和外键。迁移脚本用包内路径定位，
    不依赖 ``alembic.ini`` 和当前工作目录。

    Args:
        path: SQLite 文件路径。
        chain_keys: 审计链的可信分段和密钥（来自受保护的密钥文件）；None 表示不用密钥。
            应用启动时由 ``activate_audit_hmac`` 设置，这里供校验工具和测试直接传入。

    Returns:
        已升级到最新版本的数据库。

    Raises:
        DatabaseVersionError: 数据库版本比当前程序更新，或迁移失败。
    """
    file = Path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{file}")
    event.listen(engine, "connect", _configure_connection)
    try:
        inspector = inspect(engine)
        if "users" in inspector.get_table_names() and not {
            "permission_groups",
            "auth_version",
        }.issubset({column["name"] for column in inspector.get_columns("users")}):
            raise DatabaseVersionError(
                "此开发数据库使用旧权限结构。本版本不迁移旧开发数据，请使用空数据目录重新初始化。"
            )
        _migrate(engine)
    except Exception:
        engine.dispose()
        raise
    database = Database(engine, file.resolve().parent)
    try:
        _normalize_stored_paths(engine, file.resolve().parent)
    except (SQLAlchemyError, sqlite3.Error, OSError):
        # 归一化失败不阻止启动：最坏情况下沿用旧的绝对路径行为。
        _log.exception("媒体路径归一化失败，本次启动跳过")
    database.use_chain_keys(chain_keys)
    return database
