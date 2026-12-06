"""Shared pytest setup.

Unit tests need nothing but Python. Integration tests (tests/test_integration_*.py)
need a MySQL/MariaDB server and are skipped unless LEVEL_SCALER_TEST_DB=1 is set.
They create and drop their OWN throwaway database (default name
`level_scaler_pytest`, override with LEVEL_SCALER_TEST_DB_NAME) using the
normal AC_DB_HOST/PORT/USER/PASSWORD credentials - they never touch acore_world.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
