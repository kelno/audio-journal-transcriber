import logging

import coloredlogs

# Below DEBUG: the only level that logs the journal's own text (transcripts, summaries, titles, commands), so that
# debug logs, which are kept and read while following the pipeline, hold none of it.
TRACE = 5
logging.addLevelName(TRACE, "TRACE")


def get_logger() -> logging.Logger:
    """Get the main logger instance."""
    return logging.getLogger("transcriber")


def configure_logger(level: int, log_file: str | None = None) -> None:
    """Initialize the logger with console and file handlers.

    Args:
        level: Lowest level logged, such as logging.INFO, logging.DEBUG or TRACE.
        log_file: Optional path to a file for logging output.

    """
    new_logger = get_logger()
    coloredlogs.install(
        level=level,
        logger=new_logger,
        fmt="%(asctime)s,%(levelname)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    if log_file is not None:
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(
            logging.Formatter(
                "%(asctime)s - %(levelname)s: %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            ),
        )
        new_logger.addHandler(file_handler)


logger = get_logger()
