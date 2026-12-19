"""Локальный Parquet-кэш SQL-агрегатов отчёта."""

import json
import logging
from collections.abc import Callable
from contextlib import suppress
from datetime import date
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

import pandas as pd

log = logging.getLogger(__name__)
DEFAULT_CACHE_DIR = Path("data/analytics_global_v1")


class CacheRefreshError(RuntimeError):
    """Запрошенное обновление Parquet-кэша не удалось."""


class AggregateCache:
    def __init__(
        self, directory: Path = DEFAULT_CACHE_DIR, *, refresh: bool = False, deferred: bool = False,
    ):
        self.directory = directory
        self.refresh = refresh
        self._refresh_id = uuid4().hex if refresh else ""
        self._deferred = deferred
        self._updates = {}
        self._snapshot = None

    def _versions(self) -> dict:
        try:
            versions = json.loads((self.directory / "versions.json").read_text(encoding="ascii"))
        except FileNotFoundError:
            return {}
        if not isinstance(versions, dict) or not all(isinstance(v, str) and v for v in versions.values()):
            raise ValueError("Повреждён список версий кэша")
        return versions

    def snapshot(self):
        """Все запросы одного отчёта должны видеть одну и ту же версию данных."""
        if self.refresh:
            return self
        cache = AggregateCache(self.directory)
        try:
            cache._snapshot = self._versions()
        except (OSError, ValueError):
            log.warning("Не удалось прочитать версии кэша, загружаем отчёт из БД")
            return None
        return cache

    def publish(self) -> None:
        """Переключить все обновлённые агрегаты одной заменой файла."""
        if not self._updates:
            return
        temporary = self.directory / f"{self._refresh_id}.tmp"
        try:
            versions = self._versions()
            versions.update(self._updates)
            temporary.write_text(json.dumps(versions, sort_keys=True), encoding="ascii")
            temporary.replace(self.directory / "versions.json")
            self._updates.clear()
        except ValueError as error:
            raise CacheRefreshError(
                f"Повреждён файл {self.directory / 'versions.json'}. "
                "Переместите папку кэша и повторите backfill."
            ) from error
        except OSError as error:
            raise CacheRefreshError("Не удалось обновить версии Parquet-кэша") from error
        finally:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)

    def read(self, name: str, params: dict, fetch: Callable[[], pd.DataFrame]) -> pd.DataFrame:
        # Изменение движения в июне может изменить начальный остаток в июле.
        # Поэтому диапазоны одного агрегата используют общую версию.
        version = self._refresh_id
        if not self.refresh:
            try:
                versions = self._snapshot if self._snapshot is not None else self._versions()
                if name in versions:
                    version = versions[name]
                else:
                    # Старый кэш с отдельным файлом версии на каждый агрегат.
                    version = (self.directory / f"{name}.version").read_text(encoding="ascii")
                    if not version:
                        raise ValueError("Пустая версия кэша")
            except FileNotFoundError:
                version = ""
            except (OSError, ValueError):
                log.warning("Не удалось прочитать версию кэша %s, загружаем из БД", name)
                return fetch()

        key = version + json.dumps(params, sort_keys=True, default=date.isoformat)
        digest = sha256(key.encode("utf-8")).hexdigest()
        path = self.directory / f"{name}_{digest}.parquet"

        if not self.refresh:
            try:
                frame = pd.read_parquet(path)
            except FileNotFoundError:
                pass
            except (OSError, ValueError):
                log.warning("Не удалось прочитать кэш %s, загружаем из БД", path.name)
            else:
                log.info("Кэш: %s", path.name)
                return frame

        frame = fetch()
        temporary = None
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=self.directory, suffix=".tmp", delete=False) as file:
                temporary = Path(file.name)
            frame.to_parquet(temporary, index=False)
            temporary.replace(path)
            if self.refresh:
                self._updates[name] = version
                if not self._deferred:
                    self.publish()
        except (OSError, ValueError) as error:
            if self.refresh:
                raise CacheRefreshError(
                    f"Не удалось обновить Parquet-кэш: {path}. "
                    "Если файл открыт, закройте его и повторите backfill."
                ) from error
            log.warning("Не удалось записать кэш %s", path.name)
        finally:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)
        return frame
