import logging
from logging.handlers import RotatingFileHandler
import os
import ctypes

def hide_file_windows(path):
    if os.name == 'nt':
        try:
            ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x02)  # 0x02 = hidden
        except Exception as e:
            print(f"Could not hide log file: {e}")

def setup_logger(log_file="logs/.ffmpeg_log.txt", level=logging.INFO, hide=True, max_bytes=2*1024*1024, backup_count=10):
    logger = logging.getLogger("FFmpegApp")
    logger.setLevel(level)

    if logger.hasHandlers():
        return logger  # Prevent duplicate handlers

    os.makedirs(os.path.dirname(log_file), exist_ok=True)

    handler = RotatingFileHandler(
        log_file, maxBytes=max_bytes, backupCount=backup_count, encoding='utf-8'
    )

    # File handler only
    file_handler = logging.FileHandler(log_file, encoding='utf-8')
    file_handler.setLevel(level)
    formatter = logging.Formatter('[%(asctime)s] %(levelname)s - %(message)s', '%Y-%m-%d %H:%M:%S')
    file_handler.setFormatter(formatter)
    logger.addHandler(handler)

    # Hide log file (Windows only)
    if hide and os.name == 'nt':
        hide_file_windows(log_file)

    return logger
