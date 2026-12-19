"""Write private artifacts without inheriting old public file permissions."""
from contextlib import contextmanager
import os


@contextmanager
def private_descriptor(path, truncate=False):
    flags=os.O_WRONLY|os.O_CREAT|getattr(os,'O_NOFOLLOW',0)
    if truncate:
        flags|=os.O_TRUNC
    descriptor=os.open(path,flags,0o600)
    try:
        # O_CREAT's mode applies only to new files. Tighten existing files
        # before writing any new patient data, using the opened descriptor.
        os.fchmod(descriptor,0o600)
        yield descriptor
    finally:
        os.close(descriptor)


def write_private_text(path, text):
    with private_descriptor(path,truncate=True) as descriptor:
        with os.fdopen(descriptor,'w',encoding='utf-8',closefd=False) as stream:
            stream.write(text)
