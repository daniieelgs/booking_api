import os
import tempfile

# globals.py binds DEBUG at import time and is_*_test_mode() only honour REDIS/EMAIL_TEST_MODE when DEBUG is on,
# so the suite must not depend on a developer's local .env to get FLASK_DEBUG=1.
os.environ.setdefault('FLASK_DEBUG', '1')

# Los logs de la suite van a un directorio temporal y no a stdout: no se mezclan con los de verdad (private/logs) ni ensucian la salida.
os.environ.setdefault('LOG_DIR', tempfile.mkdtemp(prefix='booking-test-logs-'))
os.environ.setdefault('LOG_STDOUT', '0')
