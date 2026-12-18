"""Ponto de entrada do Troço Rádios Py.

Uso: python3 main.py
Endereço/porta pelas variáveis HOST e PORT (padrão 0.0.0.0:8000).
O painel FastAPI mora em app/.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "app"))

import uvicorn

if __name__ == "__main__":
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run("main:app", host=host, port=port)
