"""打开一次智慧职教的浏览器登录，看能不能登上：python -m tools.oauth_probe"""
from mooc.oauth_login import oauth_login


if __name__ == "__main__":
    print("登录成功" if oauth_login() else "登录失败或超时")
