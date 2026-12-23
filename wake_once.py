# -*- coding: utf-8 -*-
"""单次唤醒 Render 免费实例，由任务计划定时调用，执行完立即退出。"""
import requests

if __name__ == '__main__':
    try:
        requests.get('https://gacharank.onrender.com/api/ping', timeout=(5, 75))
    except Exception:
        pass