"""按平台选择桌面程序。后台任务和恢复进程无需加载图形界面。"""
import sys


def main():
    args = sys.argv[1:]
    if args == ["--version"]:
        from app_version import VERSION
        print(VERSION)
        return
    if sys.platform == "win32":
        from windows_app import main as run_windows
        return run_windows()
    if sys.platform != "darwin" and not sys.platform.startswith("linux"):
        raise SystemExit("仅支持 Windows、macOS 和 Linux。")
    # 安装包在没有系统 CA 文件路径时仍须校验 HTTPS 证书。
    if getattr(sys, "frozen", False):
        import os
        import ssl
        if not ssl.get_default_verify_paths().cafile and "SSL_CERT_FILE" not in os.environ:
            import certifi
            os.environ["SSL_CERT_FILE"] = certifi.where()
    if len(args) == 3 and args[0] == "--proxy-watch":
        from unix_proxy import watchdog_main
        return watchdog_main(int(args[1]), int(args[2]))
    if args == ["--headless"]:
        from desktop_core import run_headless
        return run_headless()
    from qt_app import main as run_desktop
    return run_desktop(args)


if __name__ == "__main__":
    sys.exit(main())
