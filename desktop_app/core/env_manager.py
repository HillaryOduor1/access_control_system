# core/env_manager.py
"""
API endpoint selection.

Settings are stored under the SAME QSettings identity that
APIClient, ThemeManager, and MainApp use — ("ICTAuthority",
"AccessControl"). Before this fix, EnvironmentManager used
("ICTA", "AccessControlApp"), so environment changes made from
the Settings UI never reached the API client.

The default environment is now "deployed". A fresh install will
talk to the Render backend out of the box, not localhost.
"""
from PySide6.QtCore import QObject, Signal, QSettings
import logging

logger = logging.getLogger(__name__)


class EnvironmentManager(QObject):
    env_changed = Signal(str)

    ENVIRONMENTS = {
        "deployed": "https://icta-access-control-system.onrender.com",
        "local":    "http://localhost:8000",
        "custom":   None,   # user-supplied URL
    }
    DEFAULT_ENV = "deployed"

    def __init__(self):
        super().__init__()
        # Unified settings identity — matches APIClient / ThemeManager.
        self.settings = QSettings("ICTAuthority", "AccessControl")
        self.current_env = self._load_current_env()

    # ------------------------------------------------------------------

    def _load_current_env(self) -> str:
        env = self.settings.value("api_environment", self.DEFAULT_ENV)
        if env not in self.ENVIRONMENTS:
            env = self.DEFAULT_ENV
        return env

    def get_base_url(self) -> str:
        if self.current_env == "custom":
            custom = self.settings.value("custom_api_url")
            if custom:
                return str(custom)
            return self.ENVIRONMENTS[self.DEFAULT_ENV]
        return self.ENVIRONMENTS.get(
            self.current_env, self.ENVIRONMENTS[self.DEFAULT_ENV]
        )

    def set_environment(self, env_name: str, custom_url: str = None):
        if env_name not in self.ENVIRONMENTS:
            logger.warning(f"Unknown environment '{env_name}', ignoring")
            return

        if env_name == "custom":
            if not custom_url:
                logger.warning("custom environment requires a URL")
                return
            self.settings.setValue("custom_api_url", custom_url)

        self.current_env = env_name
        self.settings.setValue("api_environment", env_name)
        # Keep the key APIClient reads in sync so a restart picks it up.
        self.settings.setValue("api_base_url", self.get_base_url())
        self.settings.sync()

        url = self.get_base_url()
        logger.info(f"Environment set to '{env_name}': {url}")
        self.env_changed.emit(url)

    def get_available_environments(self):
        return list(self.ENVIRONMENTS.keys())

'''# core/env_manager.py
from PySide6.QtCore import QObject, Signal, QSettings
import json

class EnvironmentManager(QObject):
    env_changed = Signal(str)
    
    ENVIRONMENTS = {
        "local": "http://localhost:8000",
        "deployed": "https://icta-access-control-system.onrender.com",
        "custom": None  # Will be set by user
    }
    
    def __init__(self):
        super().__init__()
        self.settings = QSettings("ICTA", "AccessControlApp")
        self.current_env = self._load_current_env()
        
    def _load_current_env(self):
        env = self.settings.value("api_environment", "local")
        if env not in self.ENVIRONMENTS:
            env = "local"
        return env
    
    def get_base_url(self):
        if self.current_env == "custom":
            custom_url = self.settings.value("custom_api_url")
            if custom_url:
                return custom_url
        return self.ENVIRONMENTS.get(self.current_env, "http://localhost:8000")
    
    def set_environment(self, env_name, custom_url=None):
        if env_name == "custom" and custom_url:
            self.settings.setValue("custom_api_url", custom_url)
        self.current_env = env_name
        self.settings.setValue("api_environment", env_name)
        self.env_changed.emit(self.get_base_url())
        
    def get_available_environments(self):
        return list(self.ENVIRONMENTS.keys())'''