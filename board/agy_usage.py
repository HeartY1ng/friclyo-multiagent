"""只在额度查询期间担任进程组长，让看板在清理后代之前始终持有有效组号。"""
import os
import signal
import subprocess
import sys


def main(path):
    # agy 的标准输出直接接看板的有界读取器；错误流另留给组长传一个结果字节。
    try:
        code = subprocess.call([path, "usage"], stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        code = 1
    try:
        os.write(2, b"0" if code == 0 else b"1")
        os.close(1)
        # 组长留在组内，直到看板收尾；若看板意外消失，控制管道也会关闭。
        os.read(0, 1)
    finally:
        # 此处仍是本组组长，因此组号一定属于本次查询。
        os.killpg(os.getpgrp(), signal.SIGKILL)


if __name__ == "__main__":
    main(sys.argv[1])
