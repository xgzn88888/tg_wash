"""兼容旧启动命令；只导出本机概览，不加载任何控制器或账号。"""
from preview import app, main


if __name__ == "__main__":
    main()
