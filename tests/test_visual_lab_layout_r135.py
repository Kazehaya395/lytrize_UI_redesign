"""Regression tests for Round 135 Visual Lab Layout Options fixes.

Verifies all 20 registered analysis builders build Generate, Layout, and
Typography tabs without raising, and confirms specific R135 fixes:
  - Scatter Plot imports QLabel and builds Layout Options cleanly
  - Categorical Bar inserts Line width without crashing on masked bar_mode
    and hides dead Bar opacity
  - Pivot Table & Data Table mask Colorbar position cleanly
  - Line & Area and Outlier mask Bar opacity cleanly
  - AnalysisConfigPanel renders fallback text on lazy-build errors and
    re-populates active secondary tabs on _rebuild()
"""
from __future__ import annotations

import ast
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _install_pyside6_stubs_if_missing() -> bool:
    """Install lightweight PySide6 stubs when running in a headless sandbox without PySide6."""
    try:
        import PySide6  # noqa: F401
        return False
    except ImportError:
        pass

    class _SignalInstance:
        def __init__(self):
            self._slots = []

        def connect(self, fn):
            self._slots.append(fn)

        def disconnect(self, fn=None):
            if fn is None:
                self._slots.clear()
            elif fn in self._slots:
                self._slots.remove(fn)

        def emit(self, *args, **kwargs):
            for fn in list(self._slots):
                try:
                    fn(*args, **kwargs)
                except TypeError:
                    fn()

    class _SignalDescriptor:
        def __init__(self, *args, **kwargs):
            self._name = None

        def __set_name__(self, owner, name):
            self._name = f"__sig_{name}"

        def __get__(self, obj, objtype=None):
            if obj is None:
                return self
            inst = obj.__dict__.get(self._name)
            if inst is None:
                inst = _SignalInstance()
                obj.__dict__[self._name] = inst
            return inst

    class _QObject:
        def __init__(self, parent=None):
            self._parent = None
            self._children = []
            self._props = {}
            self._obj_name = ""
            if parent is not None:
                self.setParent(parent)

        def setParent(self, parent):
            if self._parent is not None and self in self._parent._children:
                self._parent._children.remove(self)
            self._parent = parent
            if parent is not None and self not in parent._children:
                parent._children.append(self)

        def parentWidget(self):
            return self._parent if isinstance(self._parent, _QWidget) else None

        def parent(self):
            return self._parent

        def setProperty(self, k, v):
            self._props[k] = v

        def property(self, k):
            return self._props.get(k)

        def setObjectName(self, n):
            self._obj_name = str(n)

        def objectName(self):
            return self._obj_name

        def blockSignals(self, b):
            return False

        def deleteLater(self):
            self._deleted = True

        def findChildren(self, cls, *args, **kwargs):
            out = []
            visited = set()

            def _walk(node):
                for ch in list(getattr(node, "_children", [])):
                    if id(ch) in visited:
                        continue
                    visited.add(id(ch))
                    if isinstance(ch, cls):
                        out.append(ch)
                    _walk(ch)
                lay = getattr(node, "_layout", None)
                if lay is not None:
                    for item in list(getattr(lay, "_items", [])):
                        w = item.widget()
                        if w is not None and id(w) not in visited:
                            visited.add(id(w))
                            if isinstance(w, cls):
                                out.append(w)
                            _walk(w)

            _walk(self)
            return out

    class _LayoutItem:
        def __init__(self, widget=None, layout=None, spacer=False):
            self._w = widget
            self._l = layout
            self._s = spacer

        def widget(self):
            return self._w

        def layout(self):
            return self._l

        def spacerItem(self):
            return self if self._s else None

    class _QLayout(_QObject):
        def __init__(self, parent=None):
            super().__init__(parent)
            self._items = []
            if isinstance(parent, _QWidget):
                parent.setLayout(self)

        def setContentsMargins(self, *args):
            pass

        def setSpacing(self, *args):
            pass

        def setHorizontalSpacing(self, *args):
            pass

        def setVerticalSpacing(self, *args):
            pass

        def setColumnStretch(self, *args):
            pass

        def addWidget(self, w, *args, **kwargs):
            if isinstance(self._parent, _QWidget) and isinstance(w, _QWidget):
                w.setParent(self._parent)
            self._items.append(_LayoutItem(widget=w))

        def insertWidget(self, idx, w, *args, **kwargs):
            if isinstance(self._parent, _QWidget) and isinstance(w, _QWidget):
                w.setParent(self._parent)
            self._items.insert(max(0, min(len(self._items), int(idx))), _LayoutItem(widget=w))

        def addLayout(self, l, *args, **kwargs):
            self._items.append(_LayoutItem(layout=l))

        def addStretch(self, *args):
            self._items.append(_LayoutItem(spacer=True))

        def count(self):
            return len(self._items)

        def columnCount(self):
            return 2

        def itemAt(self, i):
            return self._items[i] if 0 <= i < len(self._items) else None

        def takeAt(self, i):
            return self._items.pop(i)

        def indexOf(self, w):
            for i, it in enumerate(self._items):
                if it.widget() is w:
                    return i
            return -1

        def removeWidget(self, w):
            for i, it in enumerate(self._items):
                if it.widget() is w:
                    self._items.pop(i)
                    return

    class _QWidget(_QObject):
        def __init__(self, parent=None):
            super().__init__(parent)
            self._layout = None
            self._visible = True
            self._enabled = True
            self._tooltip = ""
            self._style = ""

        def setLayout(self, lay):
            self._layout = lay
            lay._parent = self

        def layout(self):
            return self._layout

        def show(self):
            self._visible = True

        def hide(self):
            self._visible = False

        def setVisible(self, v):
            self._visible = bool(v)

        def isVisible(self):
            return self._visible

        def setEnabled(self, v):
            self._enabled = bool(v)

        def isEnabled(self):
            return self._enabled

        def setToolTip(self, t):
            self._tooltip = str(t)

        def toolTip(self):
            return self._tooltip

        def setStyleSheet(self, s):
            self._style = str(s)

        def setSizePolicy(self, *args):
            pass

        def setMinimumWidth(self, *args):
            pass

        def setMaximumWidth(self, *args):
            pass

        def setFixedWidth(self, *args):
            pass

        def setFixedHeight(self, *args):
            pass

        def setFixedSize(self, *args):
            pass

        def setMinimumHeight(self, *args):
            pass

        def setMaximumHeight(self, *args):
            pass

        def setContentsMargins(self, *args):
            pass

        def width(self):
            return 800

        def height(self):
            return 400

        def mapTo(self, *args):
            return _QPoint(0, 0)

        def mapToGlobal(self, *args):
            return _QPoint(0, 0)

        def move(self, *args):
            pass

        def fontMetrics(self):
            return types.SimpleNamespace(height=lambda: 16)

        def setFont(self, f):
            self._font = f

        def setCursor(self, *args):
            pass

        def setFocusPolicy(self, *args):
            pass

        def setWordWrap(self, *args):
            pass

        def setAlignment(self, *args):
            pass

        def setFrameShape(self, *args):
            pass

        def setWindowFlags(self, *args):
            pass

        def setAttribute(self, *args):
            pass

    class _QLabel(_QWidget):
        def __init__(self, text="", parent=None):
            super().__init__(parent)
            self._text = str(text)

        def text(self):
            return self._text

        def setText(self, t):
            self._text = str(t)

    class _QPushButton(_QWidget):
        clicked = _SignalDescriptor()
        toggled = _SignalDescriptor()

        def __init__(self, text="", parent=None):
            super().__init__(parent)
            self._text = str(text)

        def text(self):
            return self._text

        def setText(self, t):
            self._text = str(t)

        def setIcon(self, *args):
            pass

        def setIconSize(self, *args):
            pass

        def setCheckable(self, b):
            self._checkable = bool(b)

        def setChecked(self, b):
            self._checked = bool(b)

        def isChecked(self):
            return bool(getattr(self, '_checked', False))

        def setFlat(self, b):
            pass

    class _QCheckBox(_QWidget):
        toggled = _SignalDescriptor()
        stateChanged = _SignalDescriptor()

        def __init__(self, text="", parent=None):
            super().__init__(parent)
            self._text = str(text)
            self._checked = False

        def text(self):
            return self._text

        def setText(self, t):
            self._text = str(t)

        def isChecked(self):
            return self._checked

        def setChecked(self, v):
            self._checked = bool(v)

    class _QLineEdit(_QWidget):
        textChanged = _SignalDescriptor()
        editingFinished = _SignalDescriptor()

        def __init__(self, text="", parent=None):
            super().__init__(parent)
            self._text = str(text)

        def text(self):
            return self._text

        def setText(self, t):
            self._text = str(t)

        def setPlaceholderText(self, t):
            self._ph = str(t)

        def setClearButtonEnabled(self, b):
            pass

        def setReadOnly(self, b):
            pass

    class _QComboBox(_QWidget):
        NoInsert = 0
        currentTextChanged = _SignalDescriptor()
        currentIndexChanged = _SignalDescriptor()

        def __init__(self, parent=None):
            super().__init__(parent)
            self._items = []
            self._idx = -1

        def addItem(self, text, data=None):
            self._items.append(str(text))
            if self._idx < 0:
                self._idx = 0

        def addItems(self, items):
            for it in items:
                self.addItem(it)

        def clear(self):
            self._items.clear()
            self._idx = -1

        def count(self):
            return len(self._items)

        def columnCount(self):
            return 2

        def itemText(self, i):
            return self._items[i] if 0 <= i < len(self._items) else ""

        def findText(self, text):
            try:
                return self._items.index(str(text))
            except ValueError:
                return -1

        def currentIndex(self):
            return self._idx

        def setCurrentIndex(self, i):
            if 0 <= i < len(self._items):
                self._idx = i

        def currentText(self):
            return self._items[self._idx] if 0 <= self._idx < len(self._items) else ""

        def setCurrentText(self, text):
            idx = self.findText(text)
            if idx >= 0:
                self._idx = idx

        def setEditable(self, b):
            pass

        def setInsertPolicy(self, p):
            pass

        def setPlaceholderText(self, t):
            pass

        def setItemIcon(self, *args):
            pass

        def setIconSize(self, *args):
            pass

        def setCheckable(self, b):
            self._checkable = bool(b)

        def setChecked(self, b):
            self._checked = bool(b)

        def isChecked(self):
            return bool(getattr(self, '_checked', False))

        def setFlat(self, b):
            pass

        def showPopup(self):
            pass

        def hidePopup(self):
            pass

    class _QSpinBox(_QWidget):
        valueChanged = _SignalDescriptor()

        def __init__(self, parent=None):
            super().__init__(parent)
            self._val = 0

        def setRange(self, lo, hi):
            self._lo, self._hi = lo, hi

        def setMinimum(self, lo):
            self._lo = lo

        def setMaximum(self, hi):
            self._hi = hi

        def setSingleStep(self, s):
            self._step = s

        def setDecimals(self, d):
            self._dec = d

        def setPrefix(self, p):
            pass

        def setSuffix(self, s):
            pass

        def setSpecialValueText(self, t):
            pass

        def value(self):
            return self._val

        def setValue(self, v):
            self._val = v

    class _QDoubleSpinBox(_QSpinBox):
        def __init__(self, parent=None):
            super().__init__(parent)
            self._val = 0.0

    class _QSlider(_QSpinBox):
        def __init__(self, orient=None, parent=None):
            super().__init__(parent)

    class _QListWidgetItem:
        def __init__(self, text=""):
            self._text = str(text)
            self._data = {}

        def text(self):
            return self._text

        def data(self, role):
            return self._data.get(role)

        def setData(self, role, val):
            self._data[role] = val

    class _QListWidget(_QWidget):
        itemPressed = _SignalDescriptor()

        def __init__(self, parent=None):
            super().__init__(parent)
            self._rows = []

        def addItem(self, it):
            self._rows.append(it)

        def count(self):
            return len(self._rows)

        def item(self, i):
            return self._rows[i]

        def setItemDelegate(self, d):
            pass

    class _QPoint:
        def __init__(self, x=0, y=0):
            self._x, self._y = x, y

        def x(self):
            return self._x

        def y(self):
            return self._y

    class _QSize:
        def __init__(self, w=0, h=0):
            self._w, self._h = w, h

    class _QColor:
        def __init__(self, *args):
            self._s = str(args[0]) if args else "#000000"

        def isValid(self):
            return True

        def name(self):
            return self._s

    class _QFont:
        def __init__(self, *args):
            pass

        def setBold(self, b):
            pass

        def setItalic(self, b):
            pass

        def setUnderline(self, b):
            pass

    class _Qt:
        Horizontal = 1
        Vertical = 2
        UserRole = 256
        AlignLeft = 1
        AlignRight = 2
        AlignCenter = 4
        AlignTop = 32
        AlignVCenter = 128
        Popup = 8
        FramelessWindowHint = 2048
        ScrollBarAlwaysOff = 1
        PointingHandCursor = 13
        NoFocus = 0

    class _QSizePolicy:
        Expanding = 7
        Preferred = 5
        Minimum = 1
        Maximum = 4
        Fixed = 0

    class _QFrame(_QWidget):
        NoFrame = 0
        StyledPanel = 6

    class _QPalette:
        Text = 6

    qtcore = types.ModuleType("PySide6.QtCore")
    qtcore.Qt = _Qt
    qtcore.Signal = _SignalDescriptor
    qtcore.QObject = _QObject
    qtcore.QPoint = _QPoint
    qtcore.QRect = type('QRect', (), {'__init__': lambda self, *a: None})
    qtcore.QSize = _QSize
    qtcore.QTimer = type("QTimer", (), {"singleShot": staticmethod(lambda ms, fn: fn())})

    qtgui = types.ModuleType("PySide6.QtGui")
    qtgui.QColor = _QColor
    qtgui.QFont = _QFont
    qtgui.QPalette = _QPalette
    qtgui.QPixmap = type("QPixmap", (), {"__init__": lambda self, *a: None, "fill": lambda self, *a: None})
    qtgui.QIcon = type("QIcon", (), {"__init__": lambda self, *a: None})
    qtgui.QPainter = type("QPainter", (), {})
    qtgui.QStandardItem = type("QStandardItem", (), {"__init__": lambda self, *a: None})
    qtgui.QStandardItemModel = type("QStandardItemModel", (), {"__init__": lambda self, *a: None})

    qtwidgets = types.ModuleType("PySide6.QtWidgets")
    qtwidgets.QApplication = type("QApplication", (), {"palette": staticmethod(lambda: None)})
    qtwidgets.QWidget = _QWidget
    qtwidgets.QFrame = _QFrame
    qtwidgets.QVBoxLayout = _QLayout
    qtwidgets.QHBoxLayout = _QLayout
    qtwidgets.QGridLayout = _QLayout
    qtwidgets.QFormLayout = _QLayout
    qtwidgets.QLabel = _QLabel
    qtwidgets.QPushButton = _QPushButton
    qtwidgets.QToolButton = _QPushButton
    qtwidgets.QCheckBox = _QCheckBox
    qtwidgets.QRadioButton = _QCheckBox
    qtwidgets.QLineEdit = _QLineEdit
    qtwidgets.QComboBox = _QComboBox
    qtwidgets.QSpinBox = _QSpinBox
    qtwidgets.QDoubleSpinBox = _QDoubleSpinBox
    qtwidgets.QSlider = _QSlider
    qtwidgets.QListWidget = _QListWidget
    qtwidgets.QListWidgetItem = _QListWidgetItem
    qtwidgets.QStyledItemDelegate = type("QStyledItemDelegate", (), {})
    qtwidgets.QStyleOptionButton = type("QStyleOptionButton", (), {})
    qtwidgets.QStyleOptionViewItem = type("QStyleOptionViewItem", (), {})
    qtwidgets.QStyle = type("QStyle", (), {"PE_IndicatorCheckBox": 0, "State_On": 1, "State_Off": 2})
    qtwidgets.QSizePolicy = _QSizePolicy
    qtwidgets.QColorDialog = type("QColorDialog", (), {"getColor": staticmethod(lambda *a: _QColor())})
    qtwidgets.QFileDialog = type("QFileDialog", (), {})
    qtwidgets.QScrollArea = _QWidget
    qtwidgets.QStackedWidget = _QWidget
    qtwidgets.QTabBar = _QWidget
    qtwidgets.QButtonGroup = _QObject
    qtwidgets.QTableWidget = _QWidget

    qtwidgets.QDialog = type("QDialog", (_QWidget,), {"__init__": lambda self, *a, **kw: None})
    qtwidgets.QDialogButtonBox = type("QDialogButtonBox", (_QWidget,), {"__init__": lambda self, *a, **kw: None})
    qtwidgets.QTableWidgetItem = type("QTableWidgetItem", (_QWidget,), {"__init__": lambda self, *a, **kw: None})

    pyside6 = types.ModuleType("PySide6")
    pyside6.QtCore = qtcore
    pyside6.QtGui = qtgui
    pyside6.QtWidgets = qtwidgets

    sys.modules["PySide6"] = pyside6
    sys.modules["PySide6.QtCore"] = qtcore
    sys.modules["PySide6.QtGui"] = qtgui
    sys.modules["PySide6.QtWidgets"] = qtwidgets
    return True


def _collect_visible_labels(root) -> list[str]:
    from PySide6.QtWidgets import QLabel, QCheckBox

    texts = []
    for lbl in root.findChildren(QLabel):
        t = (lbl.text() or "").strip()
        if t and lbl.isVisible():
            texts.append(t)
    for ck in root.findChildren(QCheckBox):
        t = (ck.text() or "").strip()
        if t and ck.isVisible():
            texts.append(t)
    return texts


class TestVisualLabLayoutOptionsR135(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._pre_modules = set(sys.modules.keys())
        cls._using_stubs = _install_pyside6_stubs_if_missing()
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        if str(ROOT / "backend") not in sys.path:
            sys.path.insert(0, str(ROOT / "backend"))

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "_using_stubs", False):
            for mod in list(sys.modules.keys()):
                if mod not in cls._pre_modules and (
                    mod == "PySide6"
                    or mod.startswith("PySide6.")
                    or mod.startswith("desktop.widgets.analysis_settings")
                ):
                    sys.modules.pop(mod, None)

    def _sample_ctx(self) -> dict:
        return {
            "num_cols": ["sales", "profit", "qty", "lat", "lon"],
            "cat_cols": ["region", "category", "city", "country"],
            "dt_cols": ["order_date"],
            "all_cols": ["order_date", "region", "category", "city", "country", "sales", "profit", "qty", "lat", "lon"],
            "group_cols": ["region", "category", "city"],
            "palette_names": ["Default", "Ocean", "Sunset"],
        }

    def test_all_20_builders_build_generate_layout_and_typography(self):
        from desktop.widgets.analysis_settings import get_builder, registered

        aids = registered()
        self.assertGreaterEqual(len(aids), 20)
        ctx = self._sample_ctx()

        for aid in aids:
            with self.subTest(analysis=aid):
                b = get_builder(aid, None, **ctx)
                self.assertIsNotNone(b, f"Builder missing for {aid}")

                gen_w = b.build_generate()
                self.assertIsNotNone(gen_w)

                lay_w = b.build_layout()
                self.assertIsNotNone(lay_w)
                labels = _collect_visible_labels(lay_w)
                self.assertGreater(len(labels), 0, f"{aid} rendered an empty Layout Options tab")

                typo_w = b.build_typography()
                self.assertIsNotNone(typo_w)

                collected_layout = b.collect_layout()
                self.assertIsInstance(collected_layout, dict)
                b.prefill_layout(collected_layout)

                collected_typo = b.collect_typography()
                self.assertIsInstance(collected_typo, dict)
                b.prefill_typography(collected_typo)

    def test_scatter_plot_layout_options_fixed(self):
        from desktop.widgets.analysis_settings import get_builder

        b = get_builder("scatter_plot", None, **self._sample_ctx())
        b.build_generate()
        lay_w = b.build_layout()
        labels = _collect_visible_labels(lay_w)

        self.assertIn("Y-axis", labels)
        self.assertNotIn("Y-axis (left)", labels)
        self.assertNotIn("Y-axis (right)", labels)
        self.assertIn("Marker size", labels)
        self.assertIn("Marker opacity", labels)
        self.assertIn("Render mode", labels)
        self.assertNotIn("Bar opacity", labels)

    def test_categorical_layout_options_fixed(self):
        from desktop.widgets.analysis_settings import get_builder

        b = get_builder("categorical", None, **self._sample_ctx())
        b.build_generate()
        lay_w = b.build_layout()
        labels = _collect_visible_labels(lay_w)

        self.assertIn("Line width", labels)
        self.assertIn("Bar gap", labels)
        self.assertIn("Y-axis (left)", labels)
        self.assertIn("Y-axis (right)", labels)
        self.assertNotIn("Bar mode", labels)
        self.assertNotIn("Bar opacity", labels)
        self.assertIsNotNone(getattr(b, "_lw_spin", None))

    def test_tables_hide_colorbar_position(self):
        from desktop.widgets.analysis_settings import get_builder

        for aid in ("matrix_table", "data_table"):
            with self.subTest(analysis=aid):
                b = get_builder(aid, None, **self._sample_ctx())
                b.build_generate()
                lay_w = b.build_layout()
                labels = _collect_visible_labels(lay_w)
                self.assertNotIn("Colorbar position", labels)
                self.assertNotIn("Colorbar pos", labels)

    def test_line_area_and_outlier_hide_bar_opacity(self):
        from desktop.widgets.analysis_settings import get_builder

        for aid in ("line_area", "outlier"):
            with self.subTest(analysis=aid):
                b = get_builder(aid, None, **self._sample_ctx())
                b.build_generate()
                lay_w = b.build_layout()
                labels = _collect_visible_labels(lay_w)
                self.assertNotIn("Bar opacity", labels)
                self.assertNotIn("Bar mode", labels)
                self.assertNotIn("Bar gap", labels)

    def test_analysis_config_panel_has_error_fallback_and_active_tab_rebuild(self):
        src = (ROOT / "desktop" / "widgets" / "analysis_config_panel.py").read_text(encoding="utf-8")
        self.assertIn("Layout options could not be loaded for this analysis.", src)
        self.assertIn("Typography options could not be loaded for this analysis.", src)
        # Verify _rebuild() checks cur_tab and calls _ensure_layout_built / _ensure_typo_built
        tree = ast.parse(src)
        rebuild_fn = None
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "_rebuild":
                rebuild_fn = node
                break
        self.assertIsNotNone(rebuild_fn)
        called = {
            n.func.attr
            for n in ast.walk(rebuild_fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        }
        self.assertIn("_ensure_layout_built", called)
        self.assertIn("_ensure_typo_built", called)


if __name__ == "__main__":
    unittest.main()
