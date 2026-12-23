class FileDownloadException(Exception):
    """No se pudo descargar o verificar un fichero de otro servidor (#319). `reason` es un código corto, sin datos sensibles."""

    def __init__(self, reason):
        super().__init__(f'The file could not be downloaded: {reason}')
        self.reason = reason
