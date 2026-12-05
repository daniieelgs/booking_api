"""Ayuda para tests de logs (#216): configura los logs estructurados en un directorio temporal y devuelve lo escrito, ya parseado."""
import contextlib
import glob
import json
import os
import shutil
import tempfile

from helpers import StructuredLog


class CapturedLogs:
    def __init__(self, directory):
        self.directory = directory

    def entries(self, prefix=None, event=None):
        """Líneas JSON escritas (de todos los ficheros o solo de `<prefix>-*.jsonl`), esperando a que se vacíe la cola."""
        StructuredLog.flush()
        pattern = f'{prefix or "*"}-*.jsonl'
        out = []
        for path in sorted(glob.glob(os.path.join(self.directory, pattern))):
            if prefix is None and os.path.basename(path).startswith('error-'):
                continue  # error.log repite lo de WARNING o superior que ya está en el fichero del servicio
            with open(path, encoding='utf-8') as f:
                out += [json.loads(line) for line in f if line.strip()]
        return [e for e in out if event is None or e['event'] == event]

    def raw(self, prefix=None):
        StructuredLog.flush()
        text = ''
        for path in sorted(glob.glob(os.path.join(self.directory, f'{prefix or "*"}-*.jsonl'))):
            with open(path, encoding='utf-8') as f:
                text += f.read()
        return text


@contextlib.contextmanager
def capture_logs(level='DEBUG', service='api', queue_size=10000):
    previous = StructuredLog.current_config()
    directory = tempfile.mkdtemp(prefix='booking-log-test-')
    StructuredLog.configure(service=service, server_name='test-server', level=StructuredLog._level_no(level), log_dir=directory,
                            fmt='json', queue_size=queue_size, to_stdout=False)
    isolated = StructuredLog._context.set(None)  # el contexto del flujo no se hereda de otros tests ni se filtra a ellos
    try:
        yield CapturedLogs(directory)
    finally:
        StructuredLog._context.reset(isolated)
        StructuredLog.flush()
        StructuredLog.shutdown()
        if previous:
            StructuredLog.configure(**previous)
        shutil.rmtree(directory, ignore_errors=True)
