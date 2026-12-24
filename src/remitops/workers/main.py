"""The worker process's application, for the Celery command line:

    celery --app=remitops.workers.main worker --queues=urgent,normal

Settings come from the environment, as for the API; the broker is Redis core.
"""

from remitops.core.logging import configure_logging
from remitops.core.settings import get_settings
from remitops.workers.app import create_celery
from remitops.workers.tasks import register

_settings = get_settings()
configure_logging(_settings.log_level)

app = create_celery(_settings.redis.core_url.get_secret_value(), _settings.workers)
register(app)
