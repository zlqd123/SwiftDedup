# -*- coding: utf-8 -*-

"""桌面通知 — 扫码登录提醒（plyer）

**公共 API**：platform/ 下的平台插件通过 `from notification import
notify_login_needed` 调用，签名视为稳定契约（qr_path 可选，app_name 可选）。
框架根目录的这个模块是插件唯一允许直接依赖的非 monitor 模块。
"""

from loguru import logger

__all__ = ['notify_login_needed']


def _notify(title: str, message: str, app_name: str = "SwiftDedup"):
    try:
        from plyer import notification
        notification.notify(
            title=title,
            message=message,
            app_name=app_name,
            timeout=10,
        )
        logger.info(f"📢 桌面通知已发送: {title}")
    except Exception as e:
        logger.warning(f"桌面通知发送失败: {e}")


def notify_login_needed(qr_path: str = "", app_name: str = "SwiftDedup"):
    """平台登录需要扫码时弹出通知。

    qr_path 传本平台二维码的落盘路径（如 data/<平台>/qrcode.png）；
    留空则只提示扫码，不显示具体文件。
    """
    where = f"\n二维码图片: {qr_path}" if qr_path else ""
    _notify(
        title="SwiftDedup — 需要登录",
        message=f"请在终端或控制台扫码登录{where}",
        app_name=app_name,
    )
