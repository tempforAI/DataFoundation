"""给浏览器的主程序链接(12 §2.1 `Me.zens.web_url`;14 §3.2 `DF_ZENS_WEB_URL`)。

主程序地址只在对接层读取(架构守卫 `zens-client`,16:SEP-1.7);其他模块要把「浏览器访问主程序的地址」
交给页面时经这里取,不直接读配置项。P1-03 建立,P1-06 可并入对接层的路径常量模块。
"""

from __future__ import annotations

from datafoundation.config import Settings


def zens_web_url(settings: Settings) -> str:
    return str(settings.zens_web_url or settings.zens_url)
