import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtWidgets import QApplication
import main
import sql_directory


CONFIG = {"user": "new", "password": "x", "conn_str": "target"}


class SqlDirectoryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.db = MagicMock()
        self.db.connect.return_value = True, "ok"
        self.cursor = self.db.conn.cursor.return_value.__enter__.return_value
        self.cursor.fetchone.return_value = ("NEW", "NEW")
        self.cursor.warning = None
        self.manager = self.enterContext(patch.object(sql_directory, "DatabaseManager", return_value=self.db))

    def write_sql(self, name, text):
        path = self.directory / name
        path.write_text(text, encoding="utf-8-sig")
        return path

    def test_files_run_in_name_order_and_dependencies_are_checked_after_batch(self):
        last = self.write_sql("02_package.sql", "CREATE OR REPLACE PACKAGE P AS C CONSTANT NUMBER := 1; END;\n/")
        first = self.write_sql("01_function.SQL", "CREATE OR REPLACE FUNCTION F RETURN NUMBER AS BEGIN RETURN P.C; END;\n/")
        self.write_sql("README.txt", "ignored")
        (self.directory / "nested").mkdir()
        self.write_sql("nested/ignored.sql", "DROP TABLE T;")
        self.write_sql("03_update.sql", "CREATE TABLE T (TYPE NUMBER); INSERT INTO T VALUES (1);")

        compiled = set()
        def execute(sql, bindings=None):
            if sql.startswith("CREATE OR REPLACE FUNCTION"):
                raise RuntimeError("ORA-24344: success with compilation error")
            if sql.startswith("ALTER FUNCTION"):
                compiled.add("F")
            if sql.startswith("SELECT status"):
                status = "INVALID" if bindings[1] == "F" and "F" not in compiled else "VALID"
                self.cursor.fetchone.return_value = (status,)

        self.cursor.execute.side_effect = execute
        files = sql_directory.list_sql_files(self.directory)
        self.assertEqual(files[:2], [first, last])
        progress = Mock()
        self.assertIn("3 个 SQL 文件", sql_directory.execute_sql_files(CONFIG, files, progress, Mock()))
        commands = [call.args[0] for call in self.cursor.execute.call_args_list]
        self.assertTrue(commands[1].endswith("END;"))
        self.assertTrue(commands[2].startswith("CREATE OR REPLACE PACKAGE"))
        self.assertEqual(commands[3:5], ["CREATE TABLE T (TYPE NUMBER)", "INSERT INTO T VALUES (1)"])
        self.assertIn('ALTER FUNCTION "F" COMPILE', commands[5:])
        self.db.conn.commit.assert_called_once()
        self.db.close.assert_called_once()
        self.assertEqual(progress.call_args.args, (100,))

    def test_parse_failure_prevents_connection_and_database_error_stops_batch(self):
        first = self.write_sql("01.sql", "INSERT INTO T VALUES (1);")
        broken = self.write_sql("02.sql", "INSERT INTO T VALUES ('unfinished);")
        with self.assertRaisesRegex(ValueError, "02.sql"):
            sql_directory.execute_sql_files(CONFIG, [first, broken], Mock(), Mock())
        self.manager.assert_not_called()

        broken = self.write_sql("02.sql", "UPDATE T SET X = 2; DELETE FROM T;")
        third = self.write_sql("03.sql", "DROP TABLE T;")
        def execute(sql):
            if sql.startswith("UPDATE"):
                raise RuntimeError("ORA-00904")
        self.cursor.execute.side_effect = execute
        with self.assertRaisesRegex(RuntimeError, "02.sql 第 1 条.*ORA-00904"):
            sql_directory.execute_sql_files(CONFIG, [first, broken, third], Mock(), Mock())
        commands = [call.args[0] for call in self.cursor.execute.call_args_list]
        self.assertEqual(len(commands), 3)
        self.db.conn.commit.assert_not_called()
        self.db.close.assert_called_once()

    def test_button_confirms_target_and_starts_only_after_yes(self):
        app = QApplication.instance() or QApplication([])
        path = self.write_sql("01.sql", "SELECT 1 FROM DUAL;")
        self.enterContext(patch.object(main, "CONFIG_FILE", str(self.directory / "config.json")))
        window = main.MainWindow()
        window.u_name.setText(CONFIG["user"])
        window.u_pwd.setText(CONFIG["password"])
        window.conn_str.setText(CONFIG["conn_str"])
        with patch.object(main.QFileDialog, "getExistingDirectory", return_value=str(self.directory)) as picker, \
                patch.object(main.QMessageBox, "exec", return_value=main.QMessageBox.StandardButton.No) as confirm, \
                patch.object(window, "_start_script_worker") as start:
            window.btn_execute_sql.click()
            start.assert_not_called()
            saved = json.loads((self.directory / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["last_sql_dir"], str(self.directory))
            confirm.return_value = main.QMessageBox.StandardButton.Yes
            window.btn_execute_sql.click()
            self.assertEqual(picker.call_args_list[1].args[2], str(self.directory))
            worker, action = start.call_args.args
            self.assertEqual(worker.task_args, (CONFIG, [path]))
            self.assertEqual(action, "SQL 执行")
        window.close()


if __name__ == "__main__":
    unittest.main()
