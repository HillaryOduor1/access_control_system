# dialogs/first_launch_dialog.py
"""
First-launch network gate.

Runs as a frameless, full-window overlay that dims the background and
centers a high-contrast card. Probes the deployed backend in a background
thread (Render cold starts can take 30–60 s) and blocks the UI until done.
"""
import logging
from typing import Optional

from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QLabel, QProgressBar, QPushButton, QFrame,
    QGraphicsDropShadowEffect
)
from PySide6.QtCore import Qt, QThread, QObject, Signal, Slot, QTimer
from PySide6.QtGui import QColor

from core.theme_manager import ThemeManager

logger = logging.getLogger(__name__)


class _ProbeWorker(QObject):
    """Runs api.is_online(force_check=True) on a worker thread."""
    result = Signal(bool)
    finished = Signal()

    def __init__(self, api_client):
        super().__init__()
        self.api = api_client

    @Slot()
    def run(self):
        online = False
        try:
            # force_check=True triggers the full probe:
            #   - 60 s timeout on cold start
            #   - 5 s timeout on warm start
            online = self.api.is_online(force_check=True)
        except Exception as e:
            logger.warning(f"First-launch probe failed: {e}")
            online = False
        finally:
            self.result.emit(bool(online))
            self.finished.emit()


class FirstLaunchGate(QDialog):
    """
    Blocking modal that probes the backend and reports connectivity.
    Uses a frameless full-window overlay to dim the background.
    """

    def __init__(self, api_client, parent=None):
        super().__init__(parent)
        self.api = api_client
        self.online: Optional[bool] = None
        self._thread: Optional[QThread] = None
        self._worker: Optional[_ProbeWorker] = None

        # Configure as a frameless overlay
        self.setWindowFlags(
            Qt.WindowType.Dialog | 
            Qt.WindowType.FramelessWindowHint | 
            Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setModal(True)
        
        self.theme_manager = ThemeManager()
        
        self._init_ui()
        self._apply_theme()

    def _init_ui(self):
        # Main layout centers the card
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(20, 20, 20, 20)
        main_layout.addStretch()

        # The actual card
        self.card = QFrame()
        self.card.setObjectName("modalCard")
        self.card.setFixedSize(440, 240)

        card_layout = QVBoxLayout(self.card)
        card_layout.setContentsMargins(32, 32, 32, 32)
        card_layout.setSpacing(16)

        self.title = QLabel("Connecting to server")
        self.title.setObjectName("modalTitle")
        card_layout.addWidget(self.title)

        self.msg = QLabel(
            "Checking your internet connection…\n\n"
            "On first launch this can take up to a minute while the server "
            "wakes up. Please do not close this window."
        )
        self.msg.setObjectName("modalMsg")
        self.msg.setWordWrap(True)
        card_layout.addWidget(self.msg)

        self.progress = QProgressBar()
        self.progress.setRange(0, 0) # Indeterminate
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(6)
        self.progress.setObjectName("modalProgress")
        card_layout.addWidget(self.progress)

        card_layout.addStretch()

        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setObjectName("modalCancelBtn")
        self.cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_btn.clicked.connect(self._on_cancel)
        card_layout.addWidget(self.cancel_btn, alignment=Qt.AlignmentFlag.AlignRight)

        # Add drop shadow to make the card pop
        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(40)
        shadow.setXOffset(0)
        shadow.setYOffset(10)
        shadow.setColor(QColor(0, 0, 0, 120))
        self.card.setGraphicsEffect(shadow)

        main_layout.addWidget(self.card, alignment=Qt.AlignmentFlag.AlignCenter)
        main_layout.addStretch()

    def _apply_theme(self):
        tokens = self.theme_manager.get_tokens()
        is_dark = self.theme_manager.get_current_theme() == "dark"

        # Dim the background (covers the whole login page)
        self.setStyleSheet("QDialog { background-color: rgba(0, 0, 0, 160); }")

        # Extract colors with fallbacks
        surface = tokens.get("surface", "#1E293B" if is_dark else "#FFFFFF")
        border = tokens.get("border", "#334155" if is_dark else "#E2E8F0")
        text = tokens.get("foreground", "#F8FAFC" if is_dark else "#0F172A")
        muted = tokens.get("muted-foreground", "#94A3B8" if is_dark else "#64748B")
        primary = tokens.get("primary", "#10B981")

        self.card.setStyleSheet(f"""
            QFrame#modalCard {{
                background-color: {surface};
                border: 1px solid {border};
                border-radius: 12px;
            }}
            QLabel#modalTitle {{
                font-size: 18px;
                font-weight: 700;
                color: {text};
                background: transparent;
            }}
            QLabel#modalMsg {{
                font-size: 13px;
                color: {muted};
                background: transparent;
            }}
            QProgressBar#modalProgress {{
                border: none;
                background-color: {border};
                border-radius: 3px;
            }}
            QProgressBar#modalProgress::chunk {{
                background-color: {primary};
                border-radius: 3px;
            }}
            QPushButton#modalCancelBtn {{
                background-color: transparent;
                color: {muted};
                border: 1px solid {border};
                border-radius: 6px;
                padding: 8px 16px;
                font-weight: 500;
                font-size: 13px;
            }}
            QPushButton#modalCancelBtn:hover {{
                background-color: {border};
                color: {text};
            }}
        """)

    def showEvent(self, event):
        """Ensure the overlay covers the entire parent window."""
        if self.parent():
            self.resize(self.parent().size())
            self.move(self.parent().geometry().topLeft())
        else:
            # Fallback to primary screen if no parent
            screen = self.screen()
            if screen:
                self.resize(screen.availableGeometry().size())
                self.move(screen.availableGeometry().topLeft())
        super().showEvent(event)

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def exec_probe(self) -> bool:
        """Run the probe and return the result. Blocks until finished."""
        self._thread = QThread(self)
        self._worker = _ProbeWorker(self.api)
        self._worker.moveToThread(self._thread)

        self._thread.started.connect(self._worker.run)
        self._worker.result.connect(self._on_result)   # auto-queued
        self._worker.finished.connect(self._thread.quit)
        self._worker.finished.connect(self._worker.deleteLater)
        self._thread.finished.connect(self._thread.deleteLater)

        self._thread.start()
        self.exec()

        return bool(self.online)

    # ------------------------------------------------------------------
    # Slots
    # ------------------------------------------------------------------

    @Slot(bool)
    def _on_result(self, online: bool):
        self.online = online
        logger.info(f"First-launch probe result: online={online}")
        if self.isVisible():
            self.accept()

    def _on_cancel(self):
        if self._thread is not None and self._thread.isRunning():
            self._thread.requestInterruption()
            self._thread.quit()
            self._thread.wait(2000)
        self.online = False
        self.reject()