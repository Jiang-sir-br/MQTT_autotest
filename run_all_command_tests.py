"""一键跑所有「指令下发测试」（独立可运行）。

依次执行 4 个独立脚本，汇总 PASS / FAIL / SKIP，并保存一份总报告：
    test_reboot.py        重启设备
    test_factory_reset.py 恢复出厂
    test_sim_switch.py    设备切卡
    test_sleep_time.py    休眠时间

每个子脚本通过子进程独立运行（保证互不影响、各自重连），共享你传入的
--device / --env / --yes / --dry-run 等参数。

用法：
    python run_all_command_tests.py --device danuo_030e_001 --env test --yes
    python run_all_command_tests.py --env test --yes          # 用 devices.yaml 第一个启用设备
    python run_all_command_tests.py --dry-run                 # 全部只生成 payload
    python run_all_command_tests.py --device <双卡id> --env test --yes --sim-id 2
    # 跳过某些项：--skip reboot,factory_reset
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PY = str(ROOT / ".venv" / "Scripts" / "python.exe")
if not Path(PY).exists():
    PY = sys.executable

# UTF-8 输出，避免汇总里的 ✅/❌ 在 Windows gbk 控制台崩溃
try:
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)  # type: ignore[attr-defined]
    sys.stderr.reconfigure(encoding="utf-8", line_buffering=True)  # type: ignore[attr-defined]
except Exception:  # noqa: BLE001
    pass

# (脚本, 该脚本专属参数)；休眠时间的值由 --sleep-value 统一注入，不在此硬编码
TESTS = [
    ("test_reboot.py", ["--reboot-budget", "240"]),
    ("test_factory_reset.py", []),
    ("test_sim_switch.py", []),
    ("test_sleep_time.py", []),
]

# 退出码含义：0=PASS 1=FAIL 2=SKIP(如单卡不支持切卡) 3=高危未确认
CODE_LABEL = {0: "PASS", 1: "FAIL", 2: "SKIP", 3: "BLOCKED(高危未确认)"}


def main() -> int:
    p = argparse.ArgumentParser(description="一键跑所有指令下发测试")
    p.add_argument("--device", default=None)
    p.add_argument("--sn", default=None)
    p.add_argument("--group", default=None)
    p.add_argument("--env", default=None)
    p.add_argument("--yes", action="store_true", help="确认执行高危指令（reboot/reset）")
    p.add_argument("--dry-run", action="store_true", help="全部只生成 payload")
    p.add_argument("--report-timeout", type=float, default=None)
    p.add_argument("--ack-timeout", type=float, default=None)
    p.add_argument("--skip", default="", help="跳过的脚本名（逗号分隔），如 reboot,factory_reset")
    p.add_argument("--sleep-value", type=int, default=30, help="休眠时间测试用的值")
    p.add_argument("--sim-id", default=None, help="切卡测试目标卡 1/2")
    args = p.parse_args()

    # 共享参数透传给每个子脚本
    shared = []
    if args.device:
        shared += ["--device", args.device]
    if args.sn:
        shared += ["--sn", args.sn]
    if args.group:
        shared += ["--group", args.group]
    if args.env:
        shared += ["--env", args.env]
    if args.yes:
        shared += ["--yes"]
    if args.dry_run:
        shared += ["--dry-run"]
    if args.report_timeout is not None:
        shared += ["--report-timeout", str(args.report_timeout)]
    if args.ack_timeout is not None:
        shared += ["--ack-timeout", str(args.ack_timeout)]
    if args.sim_id:
        shared += ["--sim-id", args.sim_id]

    skip = {s.strip() for s in (args.skip or "").split(",") if s.strip()}

    print(f"\n{'='*72}\n  一键指令下发测试  {datetime.now():%Y-%m-%d %H:%M:%S}\n{'='*72}")
    print(f"  Python : {PY}")
    print(f"  目标   : --device {args.device or '(devices.yaml 第一个启用设备)'}"
          f"  --env {args.env or '(默认)'}")
    print(f"  高危   : {'已确认 --yes' if args.yes else '未确认（reboot/reset 会被拦截）'}")
    if skip:
        print(f"  跳过   : {', '.join(skip)}")

    results = []
    combined: list = [f"一键指令下发测试 {datetime.now():%Y-%m-%d %H:%M:%S}",
                      f"device={args.device} env={args.env} yes={args.yes} dry_run={args.dry_run}", ""]

    for script, extra in TESTS:
        if script in skip:
            print(f"\n----- 跳过 {script} -----")
            results.append((script, 2, "(用户指定跳过)"))
            combined.append(f"[SKIP] {script}")
            continue
        argv = [PY, str(ROOT / script)] + shared + extra
        # 休眠时间用 --sleep-value 注入值（不写死，避免与 shared 冲突）
        if script == "test_sleep_time.py":
            argv += ["--value", str(args.sleep_value)]
        print(f"\n{'='*72}\n  运行 {script}\n{'='*72}")
        proc = subprocess.run(argv, cwd=str(ROOT),
                              stdout=sys.stdout, stderr=sys.stderr, text=True)
        code = proc.returncode
        label = CODE_LABEL.get(code, f"CODE{code}")
        results.append((script, code, label))
        combined.append(f"[{label}] {script} (exit={code})")

    # 汇总
    print(f"\n\n{'='*72}\n  汇总结果\n{'='*72}")
    all_ok = True
    for script, code, label in results:
        mark = "✅" if code == 0 else ("⏭" if code == 2 else "❌")
        print(f"  {mark} {label:<22} {script}")
        if code not in (0, 2):
            all_ok = False
    n_pass = sum(1 for _, c, _ in results if c == 0)
    n_fail = sum(1 for _, c, _ in results if c not in (0, 2))
    n_skip = sum(1 for _, c, _ in results if c == 2)
    print(f"\n  PASS={n_pass}  FAIL={n_fail}  SKIP={n_skip}")

    combined.append("")
    combined.append(f"PASS={n_pass} FAIL={n_fail} SKIP={n_skip}")
    out = ROOT / "reports" / f"cmdtest_ALL_{datetime.now():%Y%m%d_%H%M%S}.txt"
    out.write_text("\n".join(combined), encoding="utf-8")
    print(f"  总报告：{out}")

    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
