#!/usr/bin/env python3
"""便捷入口：python3 app.py [--port 8765] 启动计量浏览窗。"""

from tapemeter.web import main

if __name__ == "__main__":
    raise SystemExit(main())
