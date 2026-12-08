import os
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from loguru import logger


type RecordIO = Callable[[str, bytes], None]


@contextmanager
def open_trace(directory: Path | None) -> Iterator[RecordIO | None]:
    if directory is None:
        yield None
        return

    stack = ExitStack()
    try:
        try:
            directory.mkdir(mode=0o700, parents=True)
            files = {}
            for stream in ("stdin", "stdout", "stderr"):
                file = open(directory / stream, "xb", opener=lambda name, flags: os.open(name, flags, 0o600))
                files[stream] = stack.enter_context(file)
        except OSError as exc:
            logger.warning("无法创建 App Server 原始记录 {} · {}", directory, exc)
            yield None
            return

        logger.info("App Server 原始记录 {}", directory)

        def record(stream: str, data: bytes) -> None:
            if (file := files.get(stream)) is None:
                return
            try:
                file.write(data)
                file.flush()
            except OSError as exc:
                del files[stream]
                logger.warning("App Server 原始记录写入失败 {} · {}", directory / stream, exc)

        yield record
    finally:
        try:
            stack.close()
        except OSError as exc:
            logger.warning("App Server 原始记录关闭失败 {} · {}", directory, exc)
