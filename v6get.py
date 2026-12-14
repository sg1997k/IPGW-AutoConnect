"""从源码或脚本调用仅 IPv6 下载器。"""
import argparse
from pathlib import Path
import sys

from ipv6_download import DownloadError, download, probe, suggested_name


def main(argv=None):
    parser = argparse.ArgumentParser(description="通过公网 IPv6 直连 HTTPS 文件，失败时不回退 IPv4。")
    parser.add_argument("url", help="HTTPS 文件直链")
    parser.add_argument("-o", "--output", type=Path, help="保存路径，默认取链接中的文件名")
    parser.add_argument("--probe", action="store_true", help="只检测实际下载线路")
    parser.add_argument("--sha256", default="", help="预期的完整文件 SHA-256")
    args = parser.parse_args(argv)

    def report(event):
        amount = f"{event.done / 1048576:.1f} MiB"
        if event.route.total:
            amount += f"   {event.done / event.route.total:.1%}"
        print(f"\r{event.route.peer}   {amount}   {event.speed / 1048576:.1f} MiB/s", end="", flush=True)

    try:
        if args.probe:
            route = probe(args.url)
            total = f"{route.total} B" if route.total is not None else "大小未知"
            print(f"{route.host}   {route.peer}   {total}   {route.hops} 次跳转")
        else:
            path = args.output or Path(suggested_name(args.url))
            result = download(args.url, path, expected_sha256=args.sha256, progress=report)
            print(f"\r{result.route.peer}   {result.size} B   {path}\nSHA-256  {result.sha256}")
    except DownloadError as error:
        print(f"\n{error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n下载已停止", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
