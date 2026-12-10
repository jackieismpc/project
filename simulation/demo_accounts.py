"""演示账号：启动时补齐缺失账号，并将受控演示账号的密码同步到当前版本。"""

from __future__ import annotations

from collections.abc import Sequence

from gelinspect.domain.enums import Role
from gelinspect.domain.permissions import PermissionGroup as G
from gelinspect.interfaces.bootstrap import AccountProvisioner, DemoAccount

DEMO_PASSWORD = "Gel@1234"
"""三个演示账号共用的密码。"""

DEMO_ACCOUNTS: tuple[DemoAccount, ...] = (
    DemoAccount("admin", DEMO_PASSWORD, "Alex Chen", Role.ADMIN),
    DemoAccount("experimenter", DEMO_PASSWORD, "Jordan Li", Role.USER, frozenset({G.EXPERIMENT})),
    DemoAccount(
        "analyst",
        DEMO_PASSWORD,
        "Sam Wu",
        Role.USER,
        frozenset({G.VIEW, G.EXPERIMENT, G.OUTPUT, G.AUDIT}),
    ),
)
"""三个角色各一个演示账号（显示在登录页快捷填入列表中）。"""

DEFAULT_DEVELOPER_ACCOUNT = DemoAccount("developer", DEMO_PASSWORD, "开发人员", Role.DEVELOPER)
"""默认开发账号，随新数据目录初始化，但不显示在登录页快捷填入列表中。"""


class DemoAccounts:
    """``BootstrapHook`` 的演示实现。"""

    def accounts(self) -> Sequence[DemoAccount]:
        """列出演示账号。

        Returns:
            三个演示账号。
        """
        return DEMO_ACCOUNTS

    def initialize(self, provisioner: AccountProvisioner) -> None:
        """补齐演示账号，并同步受控演示账号的默认密码。

        Args:
            provisioner: 账号创建接口。
        """
        for account in (*DEMO_ACCOUNTS, DEFAULT_DEVELOPER_ACCOUNT):
            created = provisioner.create_user(
                username=account.username,
                display_name=account.display_name,
                role=account.role,
                permission_groups=account.permission_groups,
                password=account.password,
                must_change_password=False,
            )
            if created and account in DEMO_ACCOUNTS:
                provisioner.mark_demo_password_managed(username=account.username)
            elif account in DEMO_ACCOUNTS:
                provisioner.update_demo_password(
                    username=account.username,
                    password=account.password,
                )
