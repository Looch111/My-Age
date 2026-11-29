import logging
from logging.handlers import RotatingFileHandler
import os
from rich.console import Console
from rich.logging import RichHandler

console = Console()
_CONSOLE_HANDLER: logging.Handler | None = None


def _silence_third_party_loggers(level: int = logging.WARNING) -> None:
    for lib_name in ("telethon", "httpx", "httpcore", "urllib3", "pytoniq", "curl_cffi"):
        logging.getLogger(lib_name).setLevel(level)


def set_console_verbosity(verbose: bool = False) -> None:
    """Switches console output between clean high-signal INFO and full DEBUG."""
    if _CONSOLE_HANDLER is not None:
        _CONSOLE_HANDLER.setLevel(logging.DEBUG if verbose else logging.INFO)
        if isinstance(_CONSOLE_HANDLER, RichHandler):
            _CONSOLE_HANDLER.rich_tracebacks = verbose
    _silence_third_party_loggers(logging.INFO if verbose else logging.WARNING)


def setup_logger(log_file: str = "logs/myage.log") -> logging.Logger:
    """Configures clean Rich console logging (INFO) and rotating file logging (DEBUG)."""
    global _CONSOLE_HANDLER
    os.makedirs(os.path.dirname(log_file), exist_ok=True)

    logger = logging.getLogger("MyAge")
    logger.setLevel(logging.DEBUG)

    if logger.handlers:
        return logger

    env_level_name = os.getenv("CONSOLE_LOG_LEVEL", "INFO").strip().upper()
    console_level = getattr(logging, env_level_name, logging.INFO)
    is_debug = console_level <= logging.DEBUG

    rich_handler = RichHandler(
        console=console,
        show_time=True,
        omit_repeated_times=True,
        show_path=False,
        rich_tracebacks=is_debug,
        markup=True,
    )
    rich_handler.setLevel(console_level)
    _CONSOLE_HANDLER = rich_handler

    # Rotating file handler (5 MB x 3 backups) preserves detailed traces without terminal clutter
    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setLevel(logging.DEBUG)
    file_format = logging.Formatter(
        "[%(asctime)s] [%(levelname)s] [%(name)s]: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    file_handler.setFormatter(file_format)

    logger.addHandler(rich_handler)
    logger.addHandler(file_handler)
    _silence_third_party_loggers(logging.INFO if is_debug else logging.WARNING)
    return logger


log = setup_logger()
