"""Project package.

PyMySQL is used as a pure-Python drop-in for mysqlclient so the project installs
cleanly on every platform (including Python versions without mysqlclient wheels).
Celery is imported here so shared_task decorators bind to the project app.
"""

try:  # pragma: no cover - import side effect only
    import pymysql

    pymysql.version_info = (2, 2, 1, "final", 0)  # satisfy Django's mysqlclient version check
    pymysql.install_as_MySQLdb()
except ImportError:  # mysqlclient may be installed instead
    pass

from .celery import app as celery_app  # noqa: E402

__all__ = ("celery_app",)
