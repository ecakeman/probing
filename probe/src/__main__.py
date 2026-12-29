"""Local Probe preflight and foreground service entry point."""

import argparse
import json
import sys

from capabilities import VERSION, capabilities
from config import Rejected, load_policy, validate
from diagnose import diagnose


class Parser(argparse.ArgumentParser):
    def __init__(self, **kwargs):
        super().__init__(allow_abbrev=False, **kwargs)

    def error(self, message):
        # argparse's default error includes untrusted arguments and paths.
        raise Rejected("arguments", "usage", "参数有误，请查看 --help")


def arguments():
    parser = Parser(prog="probing", description="Probe 本机预检与定时观测")
    parser.add_argument("--version", action="version", version=VERSION)
    commands = parser.add_subparsers(required=True, dest="command")
    for name, help_text in (("capabilities", "列出内置校验能力与预算范围"),
                            ("validate", "按独立策略校验配置"),
                            ("diagnose", "检查本机运行环境并列出依赖状态"),
                            ("run", "激活获准的配置并在前台持续观测")):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--json", action="store_true", help="输出 JSON")
        if name in ("validate", "run"):
            command.add_argument("config", metavar="CONFIG", help="候选配置 JSON 文件")
        if name == "run":
            command.add_argument("--local", required=True, action="append", metavar="LOCAL",
                                 help="管理员提供的本机目标与数据库绑定")
            command.add_argument("--init-db", action="store_true", help="首次运行时建立缺少的表")
        if name != "capabilities":
            command.add_argument("--policy", required=name in ("validate", "run"), action="append",
                                 metavar="POLICY", help="管理员提供的独立授权策略 JSON 文件")
    args = parser.parse_args()
    if getattr(args, "policy", None) and len(args.policy) != 1:
        parser.error("duplicate policy")
    if args.command == "run" and len(args.local) != 1:
        parser.error("duplicate local bindings")
    return args


def run(args):
    if args.command == "capabilities":
        return capabilities()
    policy = load_policy(args.policy[0]) if args.policy else None
    if args.command == "validate":
        return validate(args.config, policy)
    return diagnose(policy.configured if policy else ())


def display(report):
    print(f"Probe {report['version']} · 格式版本 {report['schema_version']} · 本次仅离线预检")
    print("可校验：" + ", ".join(report["validation_providers"]))
    print("可采样：" + ", ".join(report["sampling_providers"]) + "（仅 run 命令执行）")
    if "runtime" in report:
        runtime = report["runtime"]
        print(f"本机：{runtime['os']} {runtime['arch']} · Python {runtime['python']} · {report['status']}")
        for name, state in report["checks"].items():
            print(f"{name}: " + ("未配置" if state == "not_configured" else "已声明，未检查"))
    elif "targets" in report:
        print(f"配置版本 {report['revision']} 校验通过，未激活")
        for item in report["targets"]:
            budget = item["budget"]
            print(f"{item['service_id']}/{item['target_id']} ({item['provider']})："
                  f"间隔 {budget['interval_ms']} ms，超时 {budget['timeout_ms']} ms，"
                  f"证据上限 {budget['evidence_bytes']} 字节")
    else:
        for name, value in report["limits"].items():
            print(f"{name}: {value}")


def main():
    args = None
    try:
        args = arguments()
        if args.command == "run":
            from runtime import serve
            return serve(args)
        report = run(args)
    except Rejected as error:
        # Parsing may fail before there is a namespace. A positional filename
        # after the option terminator cannot request a different output mode.
        options = sys.argv[1:]
        if "--" in options:
            options = options[:options.index("--")]
        as_json = args.json if args is not None else "--json" in options
        if as_json:
            print(json.dumps({"status": "rejected", "code": error.code, "field": error.field,
                              "message": str(error)}, ensure_ascii=False))
        else:
            print(f"{error.field}: {error} ({error.code})", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        display(report)
    return 1 if report.get("status") == "unsupported_runtime" else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
