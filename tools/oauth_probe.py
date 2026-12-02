"""打开一次智慧职教的浏览器登录，看能不能登上：python -m tools.oauth_probe"""
from mooc.oauth_login import oauth_login
from terminal.ui import run_console_tool


if __name__ == "__main__":
    run_console_tool(lambda: bool(oauth_login()), "测试浏览器登录")
