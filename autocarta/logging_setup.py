"""Log local rotativo de AutoCarta: ``<workspace>/logs/autocarta.log``.

Solo libreria estandar: ``RotatingFileHandler`` de 2 MB con 3 respaldos,
UTF-8. Idempotente: llamar ``setup_logging`` varias veces no duplica
handlers. El logger se llama ``autocarta`` (los submodulos heredan).
"""
from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler

__all__ = ["setup_logging", "LOG_FILENAME", "MAX_BYTES", "BACKUP_COUNT"]

LOG_FILENAME = "autocarta.log"
MAX_BYTES = 2 * 1024 * 1024
BACKUP_COUNT = 3


def setup_logging(workspace_dir, level: int = logging.INFO) -> logging.Logger:
    """Configura (una sola vez) el log rotativo del workspace y lo devuelve."""
    ws = os.path.abspath(str(workspace_dir))
    logs_dir = os.path.join(ws, "logs")
    os.makedirs(logs_dir, exist_ok=True)
    path = os.path.abspath(os.path.join(logs_dir, LOG_FILENAME))
    logger = logging.getLogger("autocarta")
    logger.setLevel(level)
    for handler in logger.handlers:
        if isinstance(handler, RotatingFileHandler) and \
                os.path.abspath(handler.baseFilename) == path:
            return logger
    handler = RotatingFileHandler(path, maxBytes=MAX_BYTES,
                                  backupCount=BACKUP_COUNT, encoding="utf-8")
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logger.addHandler(handler)
    logger.propagate = False
    return logger