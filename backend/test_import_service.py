import builtins
from io import BytesIO
import os
import subprocess
import sys

import pytest

from services import import_service


def test_module_and_csv_do_not_import_openpyxl():
    subprocess.run([sys.executable, "-c", "import sys; from services import import_service; import_service._rows_from_csv(b'nombre\\nDemo'); assert 'openpyxl' not in sys.modules"],
                   cwd=os.path.dirname(__file__), check=True, capture_output=True, text=True)


def test_excel_missing_dependency_retains_message(monkeypatch):
    real_import = builtins.__import__
    def missing(name, *args, **kwargs):
        if name == "openpyxl":
            raise ImportError("missing")
        return real_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", missing)
    with pytest.raises(RuntimeError, match="^openpyxl no está instalado. Instálelo con: pip install openpyxl$"):
        import_service._rows_from_excel(b"test")


def test_excel_still_reads_rows():
    import openpyxl
    wb = openpyxl.Workbook()
    wb.active.append(["nombre", "precio_unitario"])
    wb.active.append(["Demo", 12])
    with BytesIO() as buf:
        wb.save(buf)
        wb.close()
        assert import_service._rows_from_excel(buf.getvalue()) == [{"nombre": "Demo", "precio_unitario": "12"}]
