"""首次启动的初始化钩子接口。

演示（模拟）配置通过 ``bootstrap.hook`` 引用一个实现了 :class:`BootstrapHook` 的类，
由它在数据库里创建初始化账号。主代码只持有类路径字符串，不导入可替换实现模块；
真实配置不写这一项，因此不会有任何默认账号和默认密码。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from gelinspect.domain.enums import Role
from gelinspect.domain.permissions import PermissionGroup


@dataclass(frozen=True, slots=True)
class DemoAccount:
    """一个可快捷填入的初始化账号。

    Attributes:
        username: 登录名。
        password: 明文密码，仅用于演示配置，会显示在登录页的提示里。
        display_name: 显示名称。
        role: 角色。
    """

    username: str
    password: str
    display_name: str
    role: Role
    permission_groups: frozenset[PermissionGroup] = frozenset()


class AccountProvisioner(Protocol):
    """初始化钩子用来创建账号的接口，由组装根用数据库实现。"""

    def create_user(
        self,
        *,
        username: str,
        display_name: str,
        role: Role,
        password: str,
        must_change_password: bool = False,
        permission_groups: frozenset[PermissionGroup] = frozenset(),
    ) -> bool:
        """创建账号。

        Args:
            username: 登录名。
            display_name: 显示名称。
            role: 角色。
            permission_groups: 普通用户的授权组，默认无业务权限。
            password: 明文密码，由实现负责哈希。
            must_change_password: 首次登录是否必须改密。

        Returns:
            新建时为 True；同名账号已存在时不覆盖，返回 False。
        """
        ...

    def update_demo_password(self, *, username: str, password: str) -> bool:
        """同步受控演示账号的默认凭据。"""
        ...

    def mark_demo_password_managed(self, *, username: str) -> None:
        """标记新建演示账号使用当前默认凭据。"""
        ...


@runtime_checkable
class BootstrapHook(Protocol):
    """首次启动初始化钩子。"""

    def accounts(self) -> Sequence[DemoAccount]:
        """列出登录页可快捷填入的账号。

        Returns:
            可快捷填入的账号，创建与否不影响返回内容。
        """
        ...

    def initialize(self, provisioner: AccountProvisioner) -> None:
        """首次启动（用户表为空）时调用，创建账号。必须可重复调用。

        Args:
            provisioner: 账号创建接口。
        """
        ...
