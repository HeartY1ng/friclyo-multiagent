#!/bin/bash
# 从 Finder 双击也能定位仓库；只检查本机服务，不安装程序。
cd "$(dirname "$0")" || exit 2
if command -v python3 >/dev/null 2>&1; then
  python3 -I -B bin/aw local doctor
  result=$?
else
  echo 'Python 3.9+ required. https://www.python.org/downloads/macos/'
  result=2
fi
if [ -t 0 ]; then read -r -p "按回车关闭窗口… " answer; fi
exit "$result"
