import psutil
import os
import logging
from datetime import datetime

logger = logging.getLogger(__name__)


class MemoryMonitor:
    def __init__(self, warning_mb=300, critical_mb=500):
        self.warning_mb = warning_mb
        self.critical_mb = critical_mb
        self.process = psutil.Process(os.getpid())
        self.start_time = datetime.now()

    def get_memory_mb(self) -> float:
        """Return current memory usage in MB."""
        return self.process.memory_info().rss / 1024 / 1024

    def get_uptime_hours(self) -> float:
        """Return process uptime in hours."""
        delta = datetime.now() - self.start_time
        return delta.total_seconds() / 3600

    def check(self) -> str:
        """
        Check memory usage.
        Returns: 'ok', 'warning', or 'critical'
        """
        memory_mb = self.get_memory_mb()
        uptime = self.get_uptime_hours()

        logger.info(f"Memory: {memory_mb:.1f} MB | Uptime: {uptime:.1f} hours")

        if memory_mb > self.critical_mb:
            logger.error(f"CRITICAL memory: {memory_mb:.1f} MB!")
            return 'critical'
        elif memory_mb > self.warning_mb:
            logger.warning(f"HIGH memory: {memory_mb:.1f} MB")
            return 'warning'

        return 'ok'

    def get_status_dict(self) -> dict:
        """Return a status dictionary."""
        return {
            'memory_mb': round(self.get_memory_mb(), 1),
            'uptime_hours': round(self.get_uptime_hours(), 2),
            'cpu_percent': self.process.cpu_percent(),
        }