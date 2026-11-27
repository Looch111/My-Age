import logging
from logging.handlers import RotatingFileHandler
import os
from rich.console import Console
from rich.logging import RichHandler

console = Console()


def setup_logger(log_file: str = "logs/myage.log") -> logging.Logger:
    """Configures Rich console logging (INFO) and rotating file logging (DEBUG)."""
    os.makedirs(os.path.dirname(log_file), exist_ok=True)

    logger = logging.getLogger("MyAge")
    logger.setLevel(logging.DEBUG)

    # Avoid duplicate handlers if called multiple times
    if logger.handlers:
        return logger

    # Console handler with Rich formatting
    rich_handler = RichHandler(
        console=console,
        show_time=True,
        show_path=False,
        rich_tracebacks=True,
        markup=True
    )
    rich_handler.setLevel(logging.INFO)

    # Rotating file handler (5 MB x 3 backups) so 24/7 daemon never fills disk
    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setLevel(logging.DEBUG)
    file_format = logging.Formatter(
        "[%(asctime)s] [%(levelname)s] [%(name)s]: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )
    file_handler.setFormatter(file_format)

    logger.addHandler(rich_handler)
    logger.addHandler(file_handler)
    return logger


log = setup_logger()

