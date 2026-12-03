#!/usr/bin/env python3
"""管理运维库里的 API Key（含试运行发 Key）。

API Key 存在运维库 `yingji_ops.api_keys`，只保存 secret 的 sha256；明文 secret
只在 `create` / `issue-trial` 时打印一次。角色：admin / user / readonly / service。

试运行发放用 `issue-trial`：一个命令按名单文件给每位试用者发一把
user Key，区县范围取自名单，并把 **名单信息写进 `api_keys.description`**，
所以"名单 ↔ Key 对应表"随时能从运维库重建（`roster` 子命令），不依赖当时打印的终端输出：

    description 形如：`试运行｜<岗位占位名>｜<tenant>｜<区县>｜<角色>｜2026-10-08`

Usage:
  .venv/bin/python scripts/manage_api_keys.py list [--tenant T]
  .venv/bin/python scripts/manage_api_keys.py create --tenant gaoyou --role user \
      --description "高邮租户" [--county 321084] [--expires-in-days 90]
  .venv/bin/python scripts/manage_api_keys.py issue-trial --roster deploy/trial-roster.yaml \
      [--expires-in-days 30] [--dry-run] [--out reports/trial/trial-keys-<日期>.md]
  .venv/bin/python scripts/manage_api_keys.py roster [--prefix 试运行]
  .venv/bin/python scripts/manage_api_keys.py revoke <key_id>
  .venv/bin/python scripts/manage_api_keys.py check
"""
from __future__ import annotations

# yingji-observe: bootstrap-begin
try:
    from ._observe_entry import install as _yingji_observe_install
except ImportError:
    from _observe_entry import install as _yingji_observe_install
_yingji_observe_install()
del _yingji_observe_install
# yingji-observe: bootstrap-end

import argparse
import os
import stat
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.auth import Role, get_key_manager  # noqa: E402
from app.ops_store import OpsStore, OpsStoreError  # noqa: E402

#: description 前缀：名单↔Key 对应关系靠它在运维库里可检索
ROSTER_PREFIX = "试运行"
DESCRIPTION_TEMPLATE = ROSTER_PREFIX + "｜{member}｜{tenant}｜{county}｜{role}｜{date}"


from app.observability.runtime import traced

def cmd_check(_: argparse.Namespace) -> int:
    health = OpsStore().health()
    print(f"ops database : {health.get('database')}  available={health.get('available')}  error={health.get('error')}")
    if not health.get("available"):
        print("运维库不可达：先跑 scripts/init_ops_db.py，并检查 .env 里的 OPS_MYSQL_*")
        return 1
    manager = get_key_manager()
    print(f"key store    : {type(manager.store).__name__}")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    keys = get_key_manager().list_keys(args.tenant)
    if not keys:
        print("没有 API Key")
        return 0
    print(f"{'key_id':26s} {'tenant':16s} {'role':9s} {'scope':18s} {'enabled':8s} description")
    for key in keys:
        scope = "不限" if not key["county_scope"] else "、".join(key["county_scope"])
        print(f"{key['key_id']:26s} {key['tenant_id']:16s} {key['role']:9s} {scope:18s} "
              f"{str(key['enabled']):8s} {key['description']}")
    return 0


def cmd_create(args: argparse.Namespace) -> int:
    try:
        role = Role(args.role)
    except ValueError:
        print(f"未知角色 {args.role!r}；可用：{[r.value for r in Role]}")
        return 2
    manager = get_key_manager()
    for _ in range(max(1, args.number)):
        key_id, secret = manager.generate_key(args.tenant, role, args.description,
                                              expires_in_days=args.expires_in_days,
                                              county_scope=args.county or None)
        print(f"key_id       : {key_id}")
        print(f"key_secret   : {secret}")
        print(f"Authorization: Bearer {key_id}:{secret}")
        print(f"tenant={args.tenant} role={role.value} scope={'不限' if not args.county else '、'.join(args.county)}")
        print("-" * 72)
    print("secret 只显示这一次，请立即交给调用方保存。")
    return 0


# --------------------------------------------------------------------- 试运行
def load_roster(path: Path) -> dict[str, Any]:
    """读名单文件（YAML，pyyaml 已是本项目依赖）。

    格式见 `deploy/trial-roster.example.yaml`；只校验必需字段，不猜默认值：
    `members[].name`（岗位/占位名，**不要写真人姓名**）、`tenant`、`role`、`counties`。
    """
    import yaml

    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    members = data.get("members") or []
    if not members:
        raise ValueError(f"{path} 里没有 members")
    problems = []
    for index, member in enumerate(members, 1):
        for field in ("name", "tenant"):
            if not str(member.get(field) or "").strip():
                problems.append(f"members[{index}] 缺 {field}")
        role = str(member.get("role") or "user")
        if role not in [r.value for r in Role]:
            problems.append(f"members[{index}] 角色 {role!r} 不在 {[r.value for r in Role]}")
        counties = member.get("counties") or member.get("county") or []
        if isinstance(counties, str):
            counties = [counties]
        member["counties"] = [str(c) for c in counties]
    if problems:
        raise ValueError("；".join(problems))
    return data


def _description(member: dict[str, Any], tenant: str, role: str, when: str) -> str:
    county = "、".join(member.get("counties") or []) or "不限"
    text = DESCRIPTION_TEMPLATE.format(member=member["name"], tenant=tenant, county=county,
                                       role=role, date=when)
    return text[:255]        # api_keys.description 是 VARCHAR(255)


def issue_trial(roster_path: Path, *, expires_in_days: int | None, dry_run: bool = False,
                out: Path | None = None) -> dict[str, Any]:
    """按名单发 Key。返回 {members: [...], keys: [...], markdown: str}。"""
    roster = load_roster(roster_path)
    members = list(roster["members"])
    expires = expires_in_days if expires_in_days is not None else roster.get("expires_in_days")
    when = time.strftime("%Y-%m-%d")
    manager = get_key_manager()
    rows: list[dict[str, Any]] = []
    for member in members:
        tenant = str(member["tenant"]).strip()
        role = str(member.get("role") or "user")
        counties = member.get("counties") or []
        description = _description(member, tenant, role, when)
        row = {"name": member["name"], "tenant": tenant, "role": role, "counties": counties,
               "note": str(member.get("note") or ""), "description": description,
               "expires_in_days": expires, "key_id": "(dry-run)", "secret": "(dry-run)"}
        if not dry_run:
            key_id, secret = manager.generate_key(tenant, Role(role), description,
                                                  expires_in_days=expires,
                                                  county_scope=counties or None)
            row.update({"key_id": key_id, "secret": secret})
        rows.append(row)
    return {"roster": str(roster_path), "trial": roster.get("trial") or "", "dry_run": dry_run,
            "issued_at": when, "expires_in_days": expires, "rows": rows,
            "markdown": render_roster_table(rows, dry_run=dry_run, trial=str(roster.get("trial") or ""))}


def render_roster_table(rows: list[dict[str, Any]], *, dry_run: bool, trial: str = "") -> str:
    """名单 ↔ Key 对应表（发给试用者前自己留档；含明文 secret，只在发放时生成一次）。"""
    lines = [f"# 试运行 Key 发放表{('｜' + trial) if trial else ''}", "",
             f"发放日期：{time.strftime('%Y-%m-%d %H:%M:%S')}"
             f"{'（dry-run，未真正建 Key）' if dry_run else ''}",
             "",
             "| # | 岗位/占位名 | 租户 | 角色 | 数据范围（区县） | key_id | secret（只显示这一次） | 备注 |",
             "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for index, row in enumerate(rows, 1):
        scope = "、".join(row["counties"]) or "不限"
        lines.append(f"| {index} | {row['name']} | {row['tenant']} | {row['role']} | {scope} | "
                     f"`{row['key_id']}` | `{row['secret']}` | {row['note']} |")
    lines += ["", "调用方式：`Authorization: Bearer <key_id>:<secret>`。",
              "",
              "名单与 Key 的对应关系同时写进了运维库 `api_keys.description`，"
              "可用 `.venv/bin/python scripts/manage_api_keys.py roster` 重建这张表"
              "（secret 无法重建，明文只在这里出现一次）。", ""]
    return "\n".join(lines)


def cmd_issue_trial(args: argparse.Namespace) -> int:
    roster = Path(args.roster)
    if not roster.is_file():
        print(f"名单文件不存在：{roster}（示例见 deploy/trial-roster.example.yaml）", file=sys.stderr)
        return 2
    try:
        result = issue_trial(roster, expires_in_days=args.expires_in_days, dry_run=args.dry_run)
    except (ValueError, OSError) as exc:
        print(f"名单读取失败：{exc}", file=sys.stderr)
        return 2
    print(result["markdown"])
    if args.out:
        target = Path(args.out)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(result["markdown"], encoding="utf-8")
        os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)     # 含明文 secret：只给属主读写
        print(f"发放表已写入 {target}（权限 600；转发给试用者后建议删除本地文件）")
    print(f"共 {len(result['rows'])} 人；过期天数：{result['expires_in_days'] or '不过期'}；"
          f"{'dry-run，没有真正建 Key' if result['dry_run'] else '已写入运维库 api_keys'}")
    if not result["dry_run"]:
        print("下一步：.venv/bin/python scripts/manage_api_keys.py roster  # 从运维库重建对应表")
    return 0


def cmd_roster(args: argparse.Namespace) -> int:
    """从运维库重建名单↔Key 对应表（名单留存在 api_keys.description）。"""
    keys = get_key_manager().list_keys(None)
    prefix = args.prefix
    selected = [k for k in keys if str(k.get("description") or "").startswith(prefix)]
    if not selected:
        print(f"运维库里没有 description 以 {prefix!r} 开头的 Key")
        return 0
    print(f"{'key_id':26s} {'tenant':16s} {'role':9s} {'scope':22s} {'enabled':8s} 名单信息（description）")
    for key in selected:
        scope = "不限" if not key["county_scope"] else "、".join(key["county_scope"])
        print(f"{key['key_id']:26s} {key['tenant_id']:16s} {key['role']:9s} {scope:22s} "
              f"{str(key['enabled']):8s} {key['description']}")
    print(f"\n共 {len(selected)} 把（前缀 {prefix!r}）；secret 不在库里，无法重建，"
          "丢了就用 issue-trial 重发一把新的。")
    return 0


def cmd_revoke(args: argparse.Namespace) -> int:
    ok = get_key_manager().revoke(args.key_id)
    print(f"revoke {args.key_id}: {'ok（立即生效）' if ok else 'not found'}")
    return 0 if ok else 1


def cmd_delete(args: argparse.Namespace) -> int:
    ok = get_key_manager().delete_key(args.key_id)
    print(f"delete {args.key_id}: {'ok' if ok else 'not found'}")
    return 0 if ok else 1


@traced('scripts.manage_api_keys.main', '管理调用密钥入口')
def main() -> int:
    parser = argparse.ArgumentParser(description="API Key 管理（运维库 yingji_ops）")
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", help="检查运维库与 Key 存储是否可用")
    check.set_defaults(func=cmd_check)

    listing = sub.add_parser("list", help="列出 API Key（不含 secret）")
    listing.add_argument("--tenant")
    listing.set_defaults(func=cmd_list)

    create = sub.add_parser("create", help="新建 API Key")
    create.add_argument("--tenant", required=True)
    create.add_argument("--role", default="user", choices=[r.value for r in Role])
    create.add_argument("--description", default="")
    create.add_argument("--county", action="append", default=[],
                        help="数据范围：行政区划编码或中文名，可重复")
    create.add_argument("--expires-in-days", type=int, default=None)
    create.add_argument("--number", type=int, default=1, help="批量创建个数（用于轮换）")
    create.set_defaults(func=cmd_create)

    issue = sub.add_parser("issue-trial", help="按名单文件批量发试运行 Key，并打印名单↔Key 对应表")
    issue.add_argument("--roster", default="deploy/trial-roster.yaml",
                       help="名单文件（默认 deploy/trial-roster.yaml；示例 deploy/trial-roster.example.yaml）")
    issue.add_argument("--expires-in-days", type=int, default=None,
                       help="有效期天数；不给时用名单文件里的 expires_in_days")
    issue.add_argument("--dry-run", action="store_true", help="只打印对应表，不建 Key")
    issue.add_argument("--out", default="", help="把对应表写到这个文件（权限 600；含明文 secret）")
    issue.set_defaults(func=cmd_issue_trial)

    roster = sub.add_parser("roster", help="从运维库重建名单↔Key 对应表（按 description 前缀找）")
    roster.add_argument("--prefix", default=ROSTER_PREFIX, help=f"description 前缀（默认 {ROSTER_PREFIX}）")
    roster.set_defaults(func=cmd_roster)

    revoke = sub.add_parser("revoke", help="撤销 API Key")
    revoke.add_argument("key_id")
    revoke.set_defaults(func=cmd_revoke)

    delete = sub.add_parser("delete", help="彻底删除 API Key（清理轮换/测试记录）")
    delete.add_argument("key_id")
    delete.set_defaults(func=cmd_delete)

    args = parser.parse_args()
    try:
        return args.func(args)
    except OpsStoreError:
        print("运维库不可用，Key 操作失败；请在恢复后重试。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
