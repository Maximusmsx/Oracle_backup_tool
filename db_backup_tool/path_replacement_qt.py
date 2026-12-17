"""PyQt editor for machine-local path replacement rules."""
from PyQt6.QtWidgets import (QAbstractItemView, QDialog, QDialogButtonBox, QHBoxLayout,
                             QLabel, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem,
                             QVBoxLayout)

from path_replacements import REGISTRY_KEY, load_rules, save_rules


class PathReplacementDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("路径替换设置")
        self.resize(820, 380)
        layout = QVBoxLayout(self)
        hint = QLabel(
            "配置中的路径在实际运行时按下表替换；设置保存到当前 Windows 用户注册表，"
            "不会写入 config.json，也不会随云端同步。\n"
            f"注册表位置：HKEY_CURRENT_USER\\{REGISTRY_KEY}\n"
            "示例：C:\\Users\\admin\\我的云端硬盘\\  =>  G:\\我的云端硬盘\\"
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["原路径", "替换为"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        layout.addWidget(self.table, 1)
        for rule in load_rules():
            self._append_row(rule["from"], rule["to"])
        if not self.table.rowCount():
            self._append_row()
        buttons_row = QHBoxLayout()
        add_button = QPushButton("添加一行")
        delete_button = QPushButton("删除选中行")
        add_button.clicked.connect(lambda: self._append_row())
        delete_button.clicked.connect(self._delete_selected)
        buttons_row.addWidget(add_button)
        buttons_row.addWidget(delete_button)
        buttons_row.addStretch()
        layout.addLayout(buttons_row)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _append_row(self, source="", target=""):
        row = self.table.rowCount()
        self.table.insertRow(row)
        self.table.setItem(row, 0, QTableWidgetItem(source))
        self.table.setItem(row, 1, QTableWidgetItem(target))

    def _delete_selected(self):
        rows = sorted({index.row() for index in self.table.selectedIndexes()}, reverse=True)
        for row in rows:
            self.table.removeRow(row)

    def _collect(self):
        rules = []
        seen = set()
        for row in range(self.table.rowCount()):
            source_item = self.table.item(row, 0)
            target_item = self.table.item(row, 1)
            source = source_item.text().strip() if source_item else ""
            target = target_item.text().strip() if target_item else ""
            if not source and not target:
                continue
            if not source or not target:
                QMessageBox.warning(self, "路径替换设置不完整", f"第 {row + 1} 行的原路径和替换路径都不能为空。")
                return None
            key = source.lower()
            if key in seen:
                QMessageBox.warning(self, "原路径重复", f"第 {row + 1} 行的原路径重复：{source}")
                return None
            seen.add(key)
            rules.append({"from": source, "to": target})
        return rules

    def accept(self):
        rules = self._collect()
        if rules is None:
            return
        try:
            self.rules = save_rules(rules)
        except Exception as exc:
            QMessageBox.warning(self, "无法保存路径替换设置", str(exc))
            return
        super().accept()
