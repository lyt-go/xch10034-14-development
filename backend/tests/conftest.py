"""pytest 公共夹具：把后端单例数据库隔离到临时目录。

conftest 在收集任何测试模块之前加载，因此在这里设置 ``WORKBENCH_DB``，
``app.store.store`` 与 ``app.ppe_workflow.ppe_workflow`` 两个进程级单例
都会落到同一个临时 sqlite 文件，避免污染 backend/runtime。
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

_TEST_DIR = Path(tempfile.mkdtemp(prefix="ppe-pytest-"))
os.environ.setdefault("WORKBENCH_DB", str(_TEST_DIR / "workbench.sqlite3"))
